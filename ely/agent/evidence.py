"""Ce que le contrôleur d'objectif doit savoir, et les preuves que le serveur vérifie lui-même.

Même principe que le contrôle des actions (ely/trust.py) : un modèle interprète, mais il doit citer, et le serveur
contrôle la citation. Le contrôleur nomme l'outil qui prouve chaque action annoncée dans la réponse ; un outil jamais
appelé avec succès ne prouve rien, quoi que dise le verdict.
"""
from __future__ import annotations

import json
import re

from ..db import db, now
from ..llm.base import message_text
from ..tools import TOOLS, hide
from ..vault import passwords

BEFORE_WINDOW = 24 * 3600
BEFORE_ROWS = 60
BEFORE_CHARS = 5000
ONLY_FINAL = ("telegram", "schedule")  # canaux où la personne ne reçoit que la dernière réponse

# Sous-actions qui ne font que lire, pour les outils qui font les deux (browser : ce que _check_browser contrôle)
READ_ACTIONS = {"list", "get", "read", "search", "status"}
BROWSER_ACTS = {"click", "type", "press", "upload", "eval"}

# Action annoncée comme faite. Filet sans modèle, seulement quand rien n'a agi (unproven_claim). Rejoué sur 357 tâches
# réelles le 30/12/2026 : une seule alerte, justifiée. « ce que j'ai fait », « des mails qui ont été classés » n'en sont pas.
_DONE = (r"(?:envoy|cr[ée]{2}|ajout|supprim|effac|publi|r[ée]serv|planifi|programm|modifi|enregistr|m[ée]moris|archiv|"
         r"command|pay|[ée]crit|mis(?:e|es)? [àa] jour|install|class|d[ée]plac|t[ée]l[ée]charg|annul|corrig|g[ée]n[ée]r)")
_END = r"(?:[ée]e?s?|i(?:e|es|s)?|ite?s?)?\b"
CLAIM = re.compile(
    rf"\bc['’]est (?:bien |maintenant |d[ée]sormais )?(?:fait\b|{_DONE}{_END})"
    rf"|\bj['’](?:ai|y ai) (?:bien |aussi |donc |[ée]galement )?(?:tout )?{_DONE}{_END}"
    rf"|\bje (?:l['’]|les |lui |vous |t['’]|te )?(?:l['’])?ai (?:bien )?(?:fait\b(?= *[.!,:✅]| *$)|{_DONE}{_END})"
    rf"|(?<!qui )\b(?:a|ont) (?:bien )?[ée]t[ée] (?:bien )?{_DONE}{_END}"
    r"|\b(?:it['’]s|it is|all) done\b|\bI(?:['’]ve| have) (?:just |now )?(?:sent|created|added|deleted|published|booked|"
    r"scheduled|updated|saved|archived|ordered|paid|written|installed|moved|cancelled|canceled)\b"
    r"|\b(?:has|have) been (?:sent|created|added|deleted|published|booked|scheduled|updated|saved|archived|ordered|paid)\b", re.I)

NOTHING_DONE = ("La réponse annonce une action faite, alors qu'aucun outil qui agit n'a réussi : fais-la réellement avec tes "
                "outils. Si elle n'est pas à faire, ou l'était déjà, corrige la réponse pour dire exactement ce qui est vrai.")
UNPROVEN = ("La réponse annonce comme fait, sans qu'aucun résultat d'outil le prouve : {what}. Fais-le réellement, ou "
            "corrige la réponse pour dire exactement ce qui a été fait.")


def acts(name: str, args: dict | None) -> bool:
    """L'appel peut-il changer quelque chose (envoi, écriture, clic…), ou ne fait-il que lire ?"""
    t = TOOLS.get(name)
    if t is None or not t.effects:
        return False
    action = str((args or {}).get("action") or "").lower()
    return action in BROWSER_ACTS if name == "browser" else action not in READ_ACTIONS


def successes(history: list[dict]) -> list[tuple[str, dict]]:
    """Appels d'outils réussis (nom, arguments)."""
    ok = {m["tool_call_id"] for m in history if m["role"] == "tool" and not m.get("is_error")}
    return [(tc["name"], tc.get("arguments") or {}) for m in history if m["role"] == "assistant"
            for tc in m.get("tool_calls") or [] if tc["id"] in ok]


def anything_done(*histories: list[dict]) -> bool:
    return any(acts(n, a) for h in histories for n, a in successes(h))


def noted(history: list[dict], start: str) -> bool:
    """Cette remarque a-t-elle déjà relancé la tâche ?"""
    return any(m.get("kind") == "control" and start in str(m.get("content")) for m in history)


def unproven_claim(answer: str, history: list[dict], before: list[dict]) -> bool:
    """« C'est fait » alors que rien n'a agi, ni dans la tâche ni dans les échanges récents (« oui, je l'ai envoyé »)."""
    return bool(CLAIM.search(answer or "")) and not anything_done(history, before)


def unproven_actions(raw: str, history: list[dict], before: list[dict]) -> list[str]:
    """Actions que le contrôleur relève dans la réponse sans outil réussi pour les prouver. Champ absent ou illisible
    (petit modèle) : rien, le verdict et unproven_claim restent."""
    from ..llm import parse_json_loose

    try:
        v = parse_json_loose(raw)
    except ValueError:
        return []
    actions = v.get("actions") if isinstance(v, dict) else None
    if not isinstance(actions, list):
        return []
    used = {n for h in (history, before) for n, _ in successes(h)}
    out = []
    for a in actions:
        if not isinstance(a, dict) or not str(a.get("annonce") or "").strip():
            continue
        cited = re.findall(r"[A-Za-z][\w-]*", str(a.get("outil") or ""))
        if not any(c in used for c in cited):
            out.append(" ".join(str(a["annonce"]).split())[:160])
    return out


def shown_before_answer(history: list[dict]) -> str:
    """Textes déjà affichés pendant la tâche, avant la réponse finale : Ely donne parfois sa réponse dans le message
    qui appelle un dernier outil (tâche 598 : « L'autre titre est… » + remember, puis « C'est fait »)."""
    texts = [message_text(m).strip() for m in history if m["role"] == "assistant" and not m.get("kind") and m.get("tool_calls")]
    return "\n---\n".join(t for t in texts if t)[-4000:]


def load_before(conversation_id: int, run_id: int) -> list[dict]:
    """Messages des tâches précédentes de la conversation (24 h) : une demande y répond souvent (« oui, ajoute-le »),
    et ce qui y a été fait n'est pas à refaire (tâche 600 : préférence déjà mémorisée une minute plus tôt)."""
    rows = db.all("SELECT data FROM messages WHERE conversation_id = ? AND run_id < ? AND created_at > ? ORDER BY id DESC LIMIT ?",
                  (conversation_id, run_id, now() - BEFORE_WINDOW, BEFORE_ROWS))
    return [json.loads(r["data"]) for r in reversed(rows)]


def context_block(before: list[dict], user_id: int) -> str:
    """Échanges précédents pour le contrôleur : paroles, et actions réussies avec le début de leur résultat. Les pages
    et e-mails lus n'y figurent pas : longs, et écrits par des tiers."""
    results = {m["tool_call_id"]: m for m in before if m["role"] == "tool"}
    lines = []
    for m in before:
        text = " ".join(message_text(m).split())
        if m["role"] == "user" and (m.get("kind") or "") in ("", "scheduled") and text:
            lines.append(f"Personne : {text[:600]}")
        elif m["role"] == "assistant" and not m.get("kind"):
            if text:
                lines.append(f"Ely : {text[:600]}")
            for tc in m.get("tool_calls") or []:
                r = results.get(tc["id"])
                if r and not r.get("is_error") and acts(tc["name"], tc.get("arguments")) and not TOOLS[tc["name"]].untrusted:
                    lines.append(f"- fait : {tc['name']} → {' '.join(str(r.get('content') or '').split())[:300]}")
    return hide("\n".join(lines)[-BEFORE_CHARS:], passwords(user_id))
