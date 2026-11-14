"""Ménage de la mémoire quand Ely n'est pas sollicitée : doublons fusionnés, informations périmées retirées, profil
remis au propre, compétences qui décrivent la même procédure réunies. Rien ne se perd : ce qui sort de la mémoire reste
30 jours dans la corbeille (Réglages → Mémoire).

Le 14/11/2026, la mémoire de Franck comptait 210 souvenirs, dont 190 à retirer : comptes rendus de routines, huit
fois « le bulletin de septembre est déjà traité », douze fois son médecin ou Doctolib.
"""
from __future__ import annotations

import datetime as dt
import logging
import re

from ..db import db, now
from ..llm import parse_json_loose, registry
from . import store
from .learner import _profile_lock
from .seed import SKILLS

log = logging.getLogger("ely.memory")
TRASH_DAYS = 30


def _prompt(user: dict, profile: str, rows: list[dict]) -> str:
    listing = "\n".join(f"[{m['id']}] {m['source']} · {' '.join(m['content'].split())}" for m in rows)
    return f"""Tu fais le ménage dans la mémoire d'Ely, l'assistante personnelle de {user['name']}. Elle sert pendant des mois :
ne garde que ce qui restera utile. Date du jour : {dt.date.today():%d/%m/%Y}.

PROFIL (toujours sous les yeux d'Ely) :
{profile or '(vide)'}

SOUVENIRS ([numéro] source · texte) :
{listing or '(aucun)'}

Réponds uniquement en JSON : {{"merge": [{{"ids": [...], "content": "..."}}], "delete": [{{"id": ..., "reason": "..."}}], "profile": ...}}
- "merge" : souvenirs qui disent la même chose ou se complètent, réunis en un seul, autonome, qui garde tout le précis
  (noms, numéros, adresses, liens, dates).
- "delete" : comptes rendus de tâches (« la routine a tourné », « aucune facture trouvée »), informations périmées
  (rendez-vous passé, offre expirée), ce que le profil dit déjà, faits vagues ou contredits par un plus récent.
  Raison en quelques mots.
- "profile" : le profil corrigé (fautes, répétitions, contradictions), mêmes sections, 350 mots au plus ; null s'il est
  déjà propre.
- Les souvenirs de source « utilisateur » ou « agent » ont été enregistrés exprès : fusionne-les au besoin, ne les
  supprime jamais.
- Dans le doute, garde."""


async def tidy(user: dict) -> dict | None:
    """Un passage sur la mémoire d'une personne, seulement si elle a changé depuis le précédent."""
    uid = user["id"]
    key = f"memory_tidied_{uid}"
    changed = max(db.val("SELECT MAX(updated_at) FROM memories WHERE user_id = ?", (uid,)) or 0,
                  db.val("SELECT updated_at FROM profiles WHERE user_id = ?", (uid,)) or 0)
    if changed <= db.get_setting(key, 0):
        return None
    async with _profile_lock(uid):  # une tâche qui finit pendant le passage n'écrase pas le profil, et inversement
        profile = store.get_profile(uid)
        rows = db.all("SELECT id, content, category, source, uses FROM memories WHERE user_id = ? ORDER BY id", (uid,))
        raw = await registry.complete(_prompt(user, profile, rows), role="strong", max_tokens=8000, user_id=uid,
                                      purpose="memory")
        data = parse_json_loose(raw)
        by_id = {m["id"]: m for m in rows}
        groups: dict[int, tuple[str, list[int]]] = {}  # souvenir gardé -> (texte fusionné, souvenirs qu'il absorbe)
        gone: dict[int, str] = {}
        for g in data.get("merge") or []:
            ids = [i for i in (g.get("ids") or []) if i in by_id and i not in groups and i not in gone] if isinstance(g, dict) else []
            text = g["content"].strip() if ids and isinstance(g.get("content"), str) else ""
            if len(ids) < 2 or len(text) < 10:
                continue
            groups[ids[0]] = (text, ids[1:])
            gone.update({i: f"fusionné avec « {text[:80]} »" for i in ids[1:]})
        for d in data.get("delete") or []:
            i = d.get("id") if isinstance(d, dict) else None
            if i in by_id and i not in groups and i not in gone and by_id[i]["source"] == "auto":
                gone[i] = str(d.get("reason") or "")[:200]
        if len(rows) > 10 and len(gone) > len(rows) // 2:  # un modèle qui déraille ne vide pas une mémoire d'un coup
            log.warning("ménage de la mémoire de %s refusé : %d souvenirs sur %d à retirer", user["name"], len(gone), len(rows))
            return None
        for i, (text, others) in groups.items():
            store.trash_memory(uid, i, "remplacé par une fusion", replace_with=text)
            kept = next((by_id[j]["source"] for j in others if by_id[j]["source"] != "auto"), None)
            if kept and by_id[i]["source"] == "auto":  # un souvenir enregistré exprès le reste une fois fusionné
                db.update("memories", "id = ?", (i,), source=kept)
        for i, why in gone.items():
            store.trash_memory(uid, i, why)
        new = data.get("profile")
        if isinstance(new, str) and len(new.strip()) > 20 and new.strip() != profile.strip():
            store.trash_profile(uid, "réécrit lors du ménage")
            store.set_profile(uid, new[:5000])
        db.set_setting(key, now())
    log.info("ménage de la mémoire de %s : %d fusion(s), %d souvenir(s) retiré(s)", user["name"], len(groups), len(gone))
    return {"merged": len(groups), "removed": len(gone)}


SEEDED = {name.lower() for name, _, _ in SKILLS}
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")


def _skills_prompt(user: dict, rows: list[dict], shared: bool) -> str:
    listing = "\n\n".join(
        f"=== [{s['id']}] {'partagée' if s['user_id'] is None else 'personnelle'} · {dt.date.fromtimestamp(s['updated_at']):%d/%m/%Y}"
        f" · {s['name']}\n{s['description']}\n{s['content'].strip()}" for s in rows)
    family = f"""
- Une fusion qui contient une compétence partagée donne une compétence partagée, que toute la famille utilise : elle ne
  garde rien qui ne vaille que pour {user['name']} (adresse e-mail, identifiant, mot de passe, adresse, code postal,
  nom), qu'Ely retrouve avec recall et credentials ; tout le reste se garde.""" if shared else ""
    return f"""Tu fais le ménage dans les compétences d'Ely, l'assistante personnelle de {user['name']} : des procédures mises au
point en réussissant des tâches, qu'elle relit avant une tâche qui s'y rapporte. Elle n'en relit que deux à la fois :
quand plusieurs décrivent la même procédure, elle tombe sur une version partielle et perd ce que les autres savaient.

COMPÉTENCES (=== [numéro] portée · mise à jour · nom, puis description et texte) :
{listing}

Réponds uniquement en JSON : {{"merge": [{{"ids": [...], "name": "...", "description": "...", "content": "..."}}]}}
- Regroupe les compétences qui décrivent la même procédure (même but, mêmes sites ou outils) et écris-en une seule :
  "name" court, "description" d'une phrase qui dit quand s'en servir, "content" en markdown.
- Rien de concret ne se perd : URL, sélecteurs, code, commandes, étapes, pièges et leurs solutions, limites connues.
  Les généralités sans substance se fondent dans les étapes précises ; quand deux versions se contredisent, la plus
  récente l'emporte.{family}
- Des procédures qui se ressemblent ou se suivent sans avoir le même but restent séparées.
- Une compétence sans double n'apparaît pas dans la réponse ; {{"merge": []}} s'il n'y a rien à fusionner. Dans le
  doute, ne fusionne pas."""


async def tidy_skills(user: dict) -> dict | None:
    """Les compétences qui décrivent la même procédure n'en font plus qu'une (cinq pour le seul résumé matinal de Franck).
    Celles de la personne, plus les partagées dans le passage de l'administrateur : elles servent à toute la famille, et
    lui seul peut les supprimer."""
    uid = user["id"]
    key = f"skills_tidied_{uid}"
    shared = user["role"] == "admin"
    scope = "(user_id = ? OR user_id IS NULL)" if shared else "user_id = ?"
    if (db.val(f"SELECT MAX(updated_at) FROM skills WHERE {scope}", (uid,)) or 0) <= db.get_setting(key, 0):
        return None
    rows = db.all(f"SELECT * FROM skills WHERE {scope} ORDER BY id", (uid,))
    raw = await registry.complete(_skills_prompt(user, rows, shared), role="strong", max_tokens=16000, user_id=uid,
                                  purpose="memory")
    by_id = {s["id"]: s for s in rows}
    groups: list[tuple[list[int], dict]] = []  # [compétence gardée, celles qu'elle absorbe], nouvelle version
    taken: set[int] = set()
    for g in parse_json_loose(raw).get("merge") or []:
        ids = list(dict.fromkeys(i for i in g.get("ids") or [] if i in by_id and i not in taken)) if isinstance(g, dict) else []
        name, desc, text = (str(g.get(k) or "").strip() for k in ("name", "description", "content")) if ids else ("", "", "")
        if len(ids) < 2 or not name or len(text) < 50:
            continue
        owner = None if any(by_id[i]["user_id"] is None for i in ids) else uid
        family = {e for i in ids if by_id[i]["user_id"] is None for e in EMAIL.findall(by_id[i]["content"])}
        if owner is None and set(EMAIL.findall(text)) - family:
            # un identifiant de connexion personnel (Doctolib de Franck) ne passe pas dans une compétence que toute la
            # famille lit : la fusion attendra le prochain passage
            log.info("fusion de compétences écartée : une adresse e-mail personnelle passerait dans une compétence partagée")
            continue
        # une compétence de départ garde sa ligne et son nom : sinon seed_skills la recréerait au prochain démarrage
        seeded = next((i for i in ids if by_id[i]["user_id"] is None and by_id[i]["name"].lower() in SEEDED), None)
        keep = seeded or ids[0]
        groups.append(([keep, *(i for i in ids if i != keep)], {
            "user_id": owner,
            "name": by_id[keep]["name"] if seeded else name[:80], "description": desc[:300], "content": text,
            "uses": sum(by_id[i]["uses"] or 0 for i in ids)}))
        taken.update(ids)
    removed = sum(len(ids) - 1 for ids, _ in groups)
    if len(rows) > 10 and removed > len(rows) // 2:  # un modèle qui déraille ne réduit pas tout à une poignée de fourre-tout
        log.warning("ménage des compétences de %s refusé : %d compétences sur %d à retirer", user["name"], removed, len(rows))
        return None
    for (keep, *others), new in groups:
        store.trash_skill(keep, f"version d'avant la fusion dans « {new['name']} »", replace_with=new)
        for i in others:
            store.trash_skill(i, f"fusionnée dans « {new['name']} »")
    db.set_setting(key, now())
    log.info("ménage des compétences de %s : %d fusion(s), %d compétence(s) retirée(s)", user["name"], len(groups), removed)
    return {"merged": len(groups), "removed": removed}


async def tidy_all() -> None:
    for table in ("memories_trash", "skills_trash"):
        db.run(f"DELETE FROM {table} WHERE deleted_at < ?", (now() - TRASH_DAYS * 86400,))
    for u in db.all("SELECT id, name, role FROM users"):
        for step in (tidy, tidy_skills):  # un échec sur la mémoire n'empêche pas le ménage des compétences, et inversement
            try:
                await step(u)
            except Exception as e:
                log.info("ménage de la mémoire de %s : %s", u["name"], e)
