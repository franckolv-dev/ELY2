"""Planification, questions à l'utilisateur, notifications, identifiants."""
from __future__ import annotations

import datetime as dt
import time
from zoneinfo import ZoneInfo

from croniter import croniter

from .. import vault
from ..db import db, now
from ..notify import notify as send_notification
from . import ToolContext, ToolResult, tool
from .pim import parse_local, user_tz


def next_cron(expr: str, tz: str, after: float | None = None) -> float:
    base = dt.datetime.fromtimestamp(after or time.time(), ZoneInfo(tz))
    return croniter(expr, base).get_next(dt.datetime).timestamp()


def _when_text(ts: float, tz: str) -> str:
    return dt.datetime.fromtimestamp(ts, ZoneInfo(tz)).strftime("%d/%m/%Y à %H:%M")


def _next_run(cron: str, when: str, tz: str) -> float:
    """Prochaine exécution ; ValueError avec un message lisible si l'horaire ne convient pas."""
    if cron:
        if not croniter.is_valid(cron):
            raise ValueError(f"Expression cron invalide : {cron}")
        return next_cron(cron, tz)
    nxt = parse_local(when, tz).timestamp()
    if nxt < time.time() - 60:
        raise ValueError("Cette date est déjà passée.")
    return nxt


async def _check_schedule(ctx: ToolContext, args: dict) -> str | None:
    action = args.get("action")
    if action == "list":
        return None
    when = args.get("when") or args.get("cron") or ""
    if action == "create":
        return f"planifier : « {args.get('instruction') or ''} » {when}".strip()
    row = db.one("SELECT instruction FROM schedules WHERE id = ? AND user_id = ?", (args.get("id"), ctx.user_id))
    current = f" (« {row['instruction'][:160]} »)" if row else ""
    if action == "update":
        new = f" : « {args['instruction']} »" if args.get("instruction") else ""
        return f"modifier la tâche planifiée #{args.get('id')}{current}{new}" + (f" {when}" if when else "")
    return f"supprimer la tâche planifiée #{args.get('id')}{current}"


async def _check_credentials(ctx: ToolContext, args: dict) -> str | None:
    if args.get("action") != "save":
        return None
    return f"enregistrer l'identifiant {args.get('service')}" + (f" pour {args['url']}" if args.get("url") else "")


@tool("schedule", """Planifie une tâche que tu exécuteras seul plus tard : rappel, veille, rapport récurrent, publication programmée…
action=create : instruction (ce que tu devras faire, formulé de façon autonome) + when (date/heure locale ISO, une fois)
ou cron (récurrent, 5 champs, heure locale, ex. « 0 8 * * 1-5 » = jours ouvrés à 8 h).
action=update(id, instruction?, when?, cron?) : pour préciser ou corriger une tâche existante, jamais une deuxième tâche.
action=list (début de chaque tâche) · list(id) : instruction entière, à lire avant un update · action=cancel(id).""",
      {"action": {"type": "string", "enum": ["create", "update", "list", "cancel"]}, "instruction": {"type": "string"},
       "when": {"type": "string"}, "cron": {"type": "string"}, "id": {"type": "integer"},
       "distinct": {"type": "boolean", "description": "create : autre tâche que celle déjà prévue au même horaire"}},
      ["action"], label="Planification", icon="⏰", timeout=20, check=_check_schedule)
async def schedule(ctx: ToolContext, action: str, instruction: str = "", when: str = "", cron: str = "", id: int | None = None,
                   distinct: bool = False) -> ToolResult:
    tz = user_tz(ctx.user)
    cron = " ".join((cron or "").split())
    if action == "list" and id is not None:  # texte entier : indispensable pour corriger une routine sans en perdre
        row = db.one("SELECT * FROM schedules WHERE id = ? AND user_id = ? AND enabled = 1", (id, ctx.user_id))
        if not row:
            return ToolResult(f"Tâche #{id} introuvable (action=list pour les voir).", is_error=True)
        return ToolResult(f"#{id} {'(' + row['cron'] + ') ' if row['cron'] else ''}prochaine : "
                          f"{_when_text(row['next_run'], tz)}\n{row['instruction']}")
    if action == "list":
        rows = db.all("SELECT * FROM schedules WHERE user_id = ? AND enabled = 1 ORDER BY next_run", (ctx.user_id,))
        if not rows:
            return ToolResult("Aucune tâche planifiée.")
        return ToolResult("\n".join(
            f"#{r['id']} {'(' + r['cron'] + ') ' if r['cron'] else ''}prochaine : "
            f"{dt.datetime.fromtimestamp(r['next_run'], ZoneInfo(tz)):%d/%m/%Y %H:%M} — {r['instruction'][:150]}"
            + (f" (dernière exécution : {r['last_status']})" if r["last_status"] else "") for r in rows))
    if action == "cancel":
        n = db.run("UPDATE schedules SET enabled = 0 WHERE id = ? AND user_id = ?", (id, ctx.user_id))
        return ToolResult(f"Tâche #{id} annulée." if n else f"Tâche #{id} introuvable.", is_error=not n)
    if action == "update":
        row = db.one("SELECT * FROM schedules WHERE id = ? AND user_id = ? AND enabled = 1", (id, ctx.user_id))
        if not row:
            return ToolResult(f"Tâche #{id} introuvable (action=list pour les voir).", is_error=True)
        fields = {"instruction": instruction} if instruction else {}
        if cron or when:
            try:
                fields.update(cron="" if when and not cron else cron, next_run=_next_run(cron, when, tz))
            except ValueError as e:
                return ToolResult(str(e), is_error=True)
        if not fields:
            return ToolResult("Rien à modifier : donne instruction, when ou cron.", is_error=True)
        db.update("schedules", "id = ?", (id,), **fields)
        row = db.one("SELECT * FROM schedules WHERE id = ?", (id,))
        return ToolResult(f"Tâche #{id} mise à jour, prochaine exécution le {_when_text(row['next_run'], tz)}.")
    if not instruction or not (when or cron):
        return ToolResult("Il faut instruction et when (ou cron).", is_error=True)
    try:
        nxt = _next_run(cron, when, tz)
    except ValueError as e:
        return ToolResult(str(e), is_error=True)
    # même horaire qu'une tâche existante : presque toujours la même demande, reformulée ou complétée
    same = None if distinct else db.one(
        "SELECT * FROM schedules WHERE user_id = ? AND enabled = 1 AND (cron = ? AND cron != '' OR cron = '' AND ? = '' "
        "AND abs(next_run - ?) < 60)", (ctx.user_id, cron, cron, nxt))
    if same:
        return ToolResult(
            f"Rien de créé : la tâche #{same['id']} est déjà prévue à cet horaire (« {same['instruction'][:300]} »). "
            f"Même demande, précisée ou reformulée → action=update id={same['id']}. "
            "Tâche vraiment différente → refais create avec distinct=true.", is_error=True)
    sid = db.insert("schedules", user_id=ctx.user_id, conversation_id=ctx.conversation_id, instruction=instruction,
                    cron=cron, next_run=nxt, enabled=1, created_at=now())
    return ToolResult(f"Tâche #{sid} planifiée{' (récurrente : ' + cron + ')' if cron else ''}, "
                      f"prochaine exécution le {_when_text(nxt, tz)}.")


@tool("ask_user", """Pose une question à l'utilisateur et attend sa réponse (il est notifié sur son téléphone).
UNIQUEMENT si c'est indispensable : code reçu par SMS, mot de passe inconnu, choix vraiment personnel sans défaut raisonnable.
Sinon décide toi-même en t'appuyant sur ses préférences connues. Propose des options quand c'est possible.""",
      {"question": {"type": "string"}, "options": {"type": "array", "items": {"type": "string"}}},
      ["question"], label="Question", icon="❓", timeout=7 * 86400, subagent=False, check=False)
async def ask_user(ctx: ToolContext, question: str, options: list[str] | None = None) -> ToolResult:
    if not ctx.ask:
        return ToolResult("Personne ne peut répondre maintenant : choisis l'option la plus raisonnable et continue.", is_error=True)
    answer = await ctx.ask(question, options)
    return ToolResult(f"Réponse de l'utilisateur : {answer}")


@tool("notify", "Envoie une notification à l'utilisateur : téléphone, ordinateur et Telegram s'il l'a relié "
      "(c'est ainsi qu'on lui écrit sur Telegram). Utile pour les tâches planifiées ou longues.",
      {"title": {"type": "string"}, "message": {"type": "string"}}, ["message"], label="Notification", icon="🔔", timeout=30,
      check=False)
async def notify(ctx: ToolContext, message: str, title: str = "Ely") -> ToolResult:
    receipt: dict = {}
    n = await send_notification(ctx.user_id, title, message, url=f"/?c={ctx.conversation_id}", receipt=receipt)
    lines = [f"Push : {receipt['push_accepted']}/{receipt['push_total']} abonnement(s) accepté(s) par le service."]
    status = receipt["telegram_status"]
    ids, total = receipt["telegram_ids"], receipt["telegram_total"]
    if status == "not_linked":
        lines.append("Telegram : non relié ; aucun envoi Telegram effectué.")
    else:
        lines.append(f"Telegram : {len(ids)}/{total} partie(s) confirmée(s) par l'API ; message_id : "
                     + (", ".join(map(str, ids)) or "aucun") + ".")
        if status != "accepted":
            lines.append("Envoi Telegram incomplet ou non confirmé : " + receipt.get("telegram_error", "accusé absent")
                         + ". Ne pas renvoyer automatiquement le message entier : risque de doublon, "
                         "y compris pour une partie dont la réponse réseau a été perdue.")
        else:
            lines.append("Acceptation Telegram vérifiée ; lecture par le destinataire inconnue. "
                         "Pas de contrôle supplémentaire dans Telegram Web nécessaire.")
    if not n:
        lines.append("Aucune destination entièrement confirmée ; ne pas annoncer un envoi complet.")
    return ToolResult("\n".join(lines), is_error=not n or status in ("partial", "unconfirmed"))


@tool("credentials", """Coffre des identifiants de l'utilisateur pour se connecter aux sites (Doctolib, LinkedIn, impots.gouv…).
action=get(service) · list · save(service, username, password, url?, notes?) — enregistre-les dès que l'utilisateur les donne.
get ne donne jamais le mot de passe : il renvoie le jeton [coffre:service]. Tape ce jeton tel quel avec browser type dans
le champ de mot de passe du site enregistré : le navigateur le remplace lui-même, et seulement sur ce site.""",
      {"action": {"type": "string", "enum": ["get", "list", "save"]}, "service": {"type": "string"},
       "username": {"type": "string"}, "password": {"type": "string"}, "url": {"type": "string"}, "notes": {"type": "string"}},
      ["action"], label="Identifiants", icon="🔑", timeout=20, check=_check_credentials)
async def credentials(ctx: ToolContext, action: str, service: str = "", username: str = "", password: str = "",
                      url: str = "", notes: str = "") -> ToolResult:
    if action == "list":
        rows = db.all("SELECT service, url, username FROM credentials WHERE user_id = ? ORDER BY service", (ctx.user_id,))
        return ToolResult("\n".join(f"- {r['service']} ({r['url'] or '—'}) : {r['username']}" for r in rows) or "Coffre vide.")
    if not service:
        return ToolResult("service manquant", is_error=True)
    if action == "save":
        row = db.one("SELECT id FROM credentials WHERE user_id = ? AND lower(service) = lower(?)", (ctx.user_id, service))
        fields = {k: v for k, v in {"username": username, "password": vault.seal(password), "url": url, "notes": notes}.items() if v}
        if row:
            db.update("credentials", "id = ?", (row["id"],), **fields, updated_at=now())
        else:
            db.insert("credentials", user_id=ctx.user_id, service=service, **fields, created_at=now(), updated_at=now())
        return ToolResult(f"Identifiants « {service} » enregistrés.")
    q = f"%{service.lower()}%"
    rows = db.all("SELECT * FROM credentials WHERE user_id = ? AND (lower(service) LIKE ? OR lower(url) LIKE ?)", (ctx.user_id, q, q))
    if not rows:
        return ToolResult(f"Aucun identifiant pour « {service} ». Demande-les avec ask_user puis enregistre-les (action=save).", is_error=True)
    return ToolResult("\n".join(f"{r['service']} — url : {r['url'] or '?'} — identifiant : {r['username']} — mot de passe : "
                                + (vault.placeholder(r["service"]) if r["password"] else "aucun")
                                + (f" — notes : {r['notes']}" if r["notes"] else "") for r in rows)
                      + "\nLe jeton se tape tel quel avec browser type, dans le champ de mot de passe du site enregistré.")
