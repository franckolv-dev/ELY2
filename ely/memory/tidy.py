"""Ménage de la mémoire quand Ely n'est pas sollicitée : doublons fusionnés, informations périmées retirées, profil
remis au propre. Rien ne se perd : ce qui sort de la mémoire reste 30 jours dans la corbeille (Réglages → Mémoire).

Le 14/11/2026, la mémoire de Franck comptait 210 souvenirs, dont 190 à retirer : comptes rendus de routines, huit
fois « le bulletin de septembre est déjà traité », douze fois son médecin ou Doctolib.
"""
from __future__ import annotations

import datetime as dt
import logging

from ..db import db, now
from ..llm import parse_json_loose, registry
from . import store
from .learner import _profile_lock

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


async def tidy_all() -> None:
    db.run("DELETE FROM memories_trash WHERE deleted_at < ?", (now() - TRASH_DAYS * 86400,))
    for u in db.all("SELECT id, name FROM users"):
        try:
            await tidy(u)
        except Exception as e:
            log.info("ménage de la mémoire de %s : %s", u["name"], e)
