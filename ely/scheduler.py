"""Planificateur : tâches programmées, rappels d'agenda, apprentissage de nuit et revue hebdomadaire."""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import time
from zoneinfo import ZoneInfo

from .auth import get_user
from .config import settings
from .db import db, now

log = logging.getLogger("ely.scheduler")
IMAGE_RETENTION = 30 * 86400  # captures d'écran et photos gardées 30 jours dans la base, puis allégées
# La routine Gmail de Gert butait chaque matin sur invalid_grant depuis plus de deux semaines (tâches 316 à 406) : même
# rapport « bloqué », escalade payée, personne prévenue (aucune destination de notification). Après trois exécutions
# bloquées de suite, elle attend la reconnexion du compte, qui la relance d'elle-même au prochain horaire.
GOOGLE_BLOCKED_RUNS = 3
WAITING_GOOGLE = "en attente : reconnexion Google nécessaire (Réglages → Connexions)"


def _waiting_google(s: dict) -> bool:
    from .integrations import get

    if not (get(s["user_id"], "google") or {}).get("reconnect_required"):
        return False
    runs = db.all("SELECT id FROM runs WHERE user_id = ? AND json_extract(state, '$.schedule_id') = ? ORDER BY id DESC LIMIT ?",
                  (s["user_id"], s["id"], GOOGLE_BLOCKED_RUNS))
    if len(runs) != GOOGLE_BLOCKED_RUNS:
        return False
    if not all(db.val(
        "SELECT 1 FROM messages WHERE run_id = ? AND role = 'tool' AND json_extract(data, '$.is_error') "
        "AND data LIKE '%invalid_grant%' LIMIT 1", (r["id"],)) for r in runs):
        return False
    # Un jeton API révoqué n'empêche pas une session Gmail/Agenda Web utilisable. Ne pas suspendre
    # le résumé matinal si ses dernières exécutions ont réellement ouvert ces pages dans le navigateur.
    return not any(db.val(
        "SELECT 1 FROM messages WHERE run_id = ? AND role = 'tool' "
        "AND json_extract(data, '$.name') = 'browser' "
        "AND COALESCE(json_extract(data, '$.is_error'), 0) = 0 "
        "AND ((data LIKE '%mail.google.com/mail/u/%' AND data LIKE '%Gmail%') "
        "OR (data LIKE '%calendar.google.com/calendar/u/%' AND data LIKE '%Calendrier%')) LIMIT 1",
        (r["id"],)) for r in runs)


async def run_due_schedules() -> None:
    for s in db.all("SELECT * FROM schedules WHERE enabled = 1 AND next_run <= ?", (time.time(),)):
        try:
            await _launch(s)
        except Exception as e:  # une ligne fautive (horaire illisible…) est écartée sans retenir les routines suivantes
            log.exception("tâche planifiée %s", s["id"])
            db.update("schedules", "id = ?", (s["id"],), enabled=0, last_status=f"erreur, désactivée : {e}"[:200])


async def _launch(s: dict) -> None:
    from .agent.runner import runner
    from .tools.pim import user_tz
    from .tools.planning import next_cron

    user = get_user(s["user_id"])
    if not user:
        return
    if s["cron"]:
        db.update("schedules", "id = ?", (s["id"],), next_run=next_cron(s["cron"], user_tz(user)), last_run=now())
    else:
        db.update("schedules", "id = ?", (s["id"],), enabled=0, last_run=now())
    if s["cron"] and _waiting_google(s):
        db.update("schedules", "id = ?", (s["id"],), last_status=WAITING_GOOGLE)
        return
    cid = s["conversation_id"]
    # la conversation d'origine peut avoir été supprimée, et son numéro repris par la conversation d'un autre compte
    if not cid or not db.one("SELECT id FROM conversations WHERE id = ? AND user_id = ?", (cid, user["id"])):
        cid = db.insert("conversations", user_id=user["id"], title="⏰ Tâches planifiées", channel="schedule",
                        created_at=now(), updated_at=now())
        db.update("schedules", "id = ?", (s["id"],), conversation_id=cid)
    busy = runner.states.get(cid)
    if busy and busy.task and not busy.task.done():  # une autre tâche y tourne : celle-ci démarre à part, sans s'y mêler
        cid = db.insert("conversations", user_id=user["id"], title=f"⏰ Tâche planifiée #{s['id']}", channel="schedule",
                        created_at=now(), updated_at=now())
    try:
        await runner.submit(user, cid, f"[Tâche planifiée #{s['id']}] {s['instruction']}", channel="schedule",
                            kind="scheduled", state={"schedule_id": s["id"]})
        db.update("schedules", "id = ?", (s["id"],), last_status="lancée")
    except Exception as e:
        db.update("schedules", "id = ?", (s["id"],), last_status=f"erreur : {e}"[:200])


async def calendar_reminders() -> None:
    from .notify import notify
    from .tools.pim import parse_local, user_tz

    nowdt = dt.datetime.now(dt.timezone.utc)
    horizon = (dt.datetime.now() + dt.timedelta(days=2)).strftime("%Y-%m-%dT%H:%M")
    for e in db.all("SELECT * FROM events WHERE reminded = 0 AND reminder_minutes > 0 AND start <= ?", (horizon,)):
        user = get_user(e["user_id"])
        if not user:
            continue
        try:
            start = parse_local(e["start"], user_tz(user))
        except ValueError:  # date illisible : pas de rappel possible, les suivants partent quand même
            db.update("events", "id = ?", (e["id"],), reminded=1)
            continue
        if start - dt.timedelta(minutes=e["reminder_minutes"]) <= nowdt < start:
            db.update("events", "id = ?", (e["id"],), reminded=1)
            where = f" · {e['location']}" if e["location"] else ""
            await notify(user["id"], f"⏰ {e['title']}", f"À {start.astimezone(ZoneInfo(user_tz(user))):%H:%M}{where}", tag=f"event-{e['id']}")
        elif start < nowdt:
            db.update("events", "id = ?", (e["id"],), reminded=1)


WEEKLY = """Revue hebdomadaire : cherche ce qui, dans le programme d'Ely, fait échouer plusieurs tâches, et corrige la cause.

1. Lis ely_metrics (days=28) : causes relevées chaque nuit, méthodes apprises, résultats du banc, effet des modifications
   passées. Lis aussi, avec ely_journal, trois tâches réussies prises au hasard : une réussite annoncée peut être fausse.
2. Le code est réservé aux défauts de structure : une même cause (familles code, contexte ou outil) relevée dans au moins
   3 tâches, sur 2 jours différents. Une faute de méthode se règle par les méthodes apprises la nuit, pas par le code ; une
   faute isolée du modèle ne se corrige pas.
3. Cherche la cause commune avant d'écrire : quelle information manquait, où s'est-elle perdue ? N'ajoute ni règle pour un
   seul cas, ni expression régulière sur les mots d'une réponse ; préfère retirer ou remplacer une règle existante.
4. Deux propositions au plus. Pour chacune : ely_bench avant et après sur un cas concerné s'il en existe un, ely_test, puis
   ely_deploy avec « cause » (intitulé exact du rapport). Une modification passée sans effet : propose de la retirer.
5. Ne modifie pas les leçons (ely_guidelines) pour un cas isolé : elles pèsent sur toutes les tâches.
« Rien à changer cette semaine » est un résultat complet et satisfaisant : dis-le, avec les chiffres qui le montrent.
Termine par un compte rendu court : ce qui progresse, ce qui recule, ce qui est proposé et le chiffre attendu."""

learning: asyncio.Task | None = None


async def self_improvement() -> None:
    """Chaque nuit, Ely apprend de ses échecs sans toucher à son code ; une fois par semaine, elle revoit l'ensemble et
    peut proposer une correction de structure (ely/selfdev/journal.py). À côté du planificateur : aucune routine n'attend."""
    global learning
    if not db.get_setting("selfdev_auto", False):  # éteinte tant que l'administrateur ne l'allume pas
        return
    local = dt.datetime.now(ZoneInfo(settings.timezone))
    today = local.strftime("%Y-%m-%d")
    if local.hour != int(db.get_setting("selfdev_hour", 4)) or db.get_setting("selfdev_last_day", "") == today:
        return
    if learning and not learning.done():
        return
    db.set_setting("selfdev_last_day", today)
    weekly = local.weekday() == int(db.get_setting("selfdev_weekday", 6))
    learning = asyncio.get_running_loop().create_task(_learn(weekly))


async def _learn(weekly: bool) -> None:
    from .selfdev import journal

    try:
        await journal.night()
        if not weekly or not db.val("SELECT COUNT(*) FROM runs WHERE created_at > ? AND status != 'running'", (time.time() - 7 * 86400,)):
            return
        await journal.score_bench()
        admin = db.one("SELECT id FROM users WHERE role = 'admin' ORDER BY id LIMIT 1")
        if admin:
            from .selfdev.tools import start_session

            start_session(get_user(admin["id"]), WEEKLY)
    except Exception:
        log.exception("apprentissage de la nuit")


async def prune_improvement_branches() -> None:
    """Une fois par jour : les copies locales des améliorations d'Ely déjà fusionnées sur GitHub sont supprimées."""
    today = dt.date.today().isoformat()
    if db.get_setting("branches_pruned_day", "") == today:
        return
    db.set_setting("branches_pruned_day", today)
    await asyncio.to_thread(prune_elided)
    from .selfdev.github import prune_merged_backups

    if gone := await prune_merged_backups():
        log.info("%d copie(s) locale(s) d'amélioration fusionnée(s) supprimée(s)", len(gone))


IDLE = 30 * 60  # aucune tâche depuis 30 minutes : Ely n'est pas sollicitée
tidying: asyncio.Task | None = None


async def memory_tidy() -> None:
    """Une fois par jour, quand Ely n'est pas sollicitée : ménage de la mémoire de chacun, à côté du planificateur
    pour ne retarder aucune routine."""
    global tidying
    from .agent.runner import runner

    today = dt.date.today().isoformat()
    if db.get_setting("memory_tidy_day", "") == today or runner.working():
        return
    if (db.val("SELECT MAX(updated_at) FROM runs") or 0) > time.time() - IDLE:
        return
    db.set_setting("memory_tidy_day", today)
    from .memory.tidy import tidy_all

    tidying = asyncio.get_running_loop().create_task(tidy_all())


async def daily_backup() -> None:
    from .backup import daily

    await daily()


def prune_elided(days: int = 14) -> int:
    """Résultats retirés du contexte et rangés pour relecture : inutiles une fois la tâche loin derrière."""
    from .agent.loop import ELIDED

    old = [p for p in (settings.data_dir / "users").glob(f"*/files/.sorties/{ELIDED}*.txt") if p.stat().st_mtime < time.time() - days * 86400]
    for p in old:
        p.unlink(missing_ok=True)
    return len(old)


def _without_image_data(m: dict) -> bool:
    """Retire le contenu des images d'un message ; une photo jointe garde son lien vers Fichiers (vignette du fil)."""
    changed = bool(m.pop("images", None))
    if isinstance(m.get("content"), list):
        parts = []
        for p in m["content"]:
            if p.get("type") == "image" and "data" in p:
                changed = True
                if p.get("src"):
                    parts.append({k: v for k, v in p.items() if k != "data"})
                continue
            parts.append(p)
        m["content"] = parts or [{"type": "text", "text": "[image omise]"}]
    return changed


async def prune_old_images() -> int:
    """Les captures d'écran (en base64) faisaient grossir la base sans fin et ralentissaient tout le serveur : passé
    IMAGE_RETENTION, elles sont retirées des messages, par lots, en reprenant là où la dernière purge s'est arrêtée."""
    limit = time.time() - IMAGE_RETENTION
    upto = int(db.get_setting("images_pruned_upto", 0) or 0)
    pruned = 0
    while True:
        rows = db.all("SELECT id, data, created_at FROM messages WHERE id > ? ORDER BY id LIMIT 200", (upto,))
        old = [r for r in rows if r["created_at"] < limit]
        for r in old:
            if '"image' in r["data"]:
                m = json.loads(r["data"])
                if _without_image_data(m):
                    db.run("UPDATE messages SET data = ? WHERE id = ?", (json.dumps(m, ensure_ascii=False), r["id"]))
                    pruned += 1
        if old:
            upto = old[-1]["id"]
            db.set_setting("images_pruned_upto", upto)
        if not old or len(old) < len(rows):
            return pruned
        await asyncio.sleep(0)  # laisse passer les requêtes entre deux lots


async def scheduler_loop() -> None:
    tick = 0
    while True:
        for job in (run_due_schedules, calendar_reminders, self_improvement, daily_backup, prune_improvement_branches,
                    memory_tidy):
            try:
                await job()
            except Exception:
                log.exception("planificateur : %s", job.__name__)
        tick += 1
        if tick % 90 == 0:
            try:
                from .memory.store import backfill_embeddings

                await backfill_embeddings()
            except Exception:
                pass
            try:
                await prune_old_images()
            except Exception:
                log.exception("purge des images")
        await asyncio.sleep(20)
