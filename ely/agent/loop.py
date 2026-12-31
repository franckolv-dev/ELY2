"""La boucle d'agent : réfléchir → agir → vérifier → recommencer jusqu'à l'objectif.

Garanties :
- l'agent ne s'arrête que lorsque le contrôleur confirme que l'objectif est atteint
  (ou qu'il n'y a plus aucun progrès possible), pas quand le modèle « pense » avoir fini ;
- les pannes de modèle basculent sur le suivant, puis réessaient avec patience ;
- l'agent piétine → on passe au modèle le plus fort (si configuré) ;
- l'auto-amélioration peut être confiée entière à Claude (Agent SDK) : voir run_with_claude ;
- le contexte est élagué/résumé pour les longues tâches ;
- chaque étape est persistée : un redémarrage reprend là où on en était.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import time
import unicodedata
from dataclasses import replace
from pathlib import Path
from urllib.parse import unquote

from .. import trust
from ..auth import tv
from ..config import settings
from ..db import db, now
from ..llm import LLMError, claude_agent, parse_json_loose, registry
from ..llm.base import LLMResponse, estimate_tokens, message_text
from ..llm.registry import LOCAL, STALL_PENALTY
from ..tools import EXTERNAL_END, EXTERNAL_START, SECRET_ARGS, TOOLS, UNCERTAIN, ToolContext, ToolResult, execute, tools_for
from . import checker, evidence
from .prompts import STABLE, dynamic_block, today_text
from .runner import ConvState, Runner, public_message, save_message

log = logging.getLogger("ely.agent")

# Politesse seule. « Ok, envoie-le » ou « parfait, publie » commencent pareil mais demandent une action : ils étaient
# pris pour des banalités et leur réponse n'était jamais contrôlée
TRIVIAL = re.compile(r"^(?:\W*\b(?:salut|bonjour|bonsoir|coucou|hello|hi|hey|merci|thanks|thank you|ok|okay|d['’]accord|dac|super|"
                     r"parfait|top|génial|cool|bravo|bonne (?:nuit|soirée|journée)|à (?:plus|demain|bientôt)|beaucoup|bien|très|"
                     r"c['’]est|ely|tout|pour|et|à toi)\b)+\W*$", re.I)
LOST = "[Résultat perdu (Ely a redémarré pendant l'action) : vérifie si elle a eu lieu avant de la refaire.]"
RETRY_DELAYS = [20, 60, 120, 300, 600]
# Un petit modèle local qui réfléchit jusqu'à sa limite de jetons tenait la tâche « en cours » plus de 3 minutes
VERIFY_DEADLINE = 60
# Lecture seule (effects=False) refaite à l'identique : au-delà de REPEAT_LIMIT fois en moins de REPEAT_WINDOW s, refusée
REPEAT_LIMIT = 2
REPEAT_WINDOW = 600

# Modèle demandé dans le message : « prends / utilise le modèle fort » (rôle d'escalade), « utilise Opus / Fable »
# (Claude). Un verbe d'ordre est exigé : « le modèle fort ne répond pas ? » ne demande rien.
_VERB = r"\b(?:prends|prenez|utilise|utilisez|passe|passez|bascule|basculez|use|switch to|with|avec)\b(?:\s+(?:sur|au|vers|a|to))?"
ASKED_MODEL = [
    ("opus", re.compile(_VERB + r"\s+(?:claude\s+)?opus\b")),
    ("fable", re.compile(_VERB + r"\s+(?:claude\s+)?fable\b")),
    ("strong", re.compile(_VERB + r"\s+(?:le|un|ton|votre|the|a|your)?\s*(?:modele|model)\s+(?:le\s+plus\s+)?"
                          r"(?:fort|puissant)\b|" + _VERB + r"\s+(?:the|a|your)?\s*(?:strong(?:est)?|powerful)\s+model\b")),
]
CLAUDE_NAMES = {"opus": "Opus", "fable": "Fable"}
# Outils natifs de Claude affichés pendant une mission (les outils d'Ely gardent leur libellé)
CLAUDE_LABELS = {"Read": ("Lecture du code", "📖"), "Glob": ("Recherche de fichiers", "🔎"),
                 "Grep": ("Recherche dans le code", "🔎"), "Edit": ("Modification du code", "✏️"),
                 "Write": ("Écriture de fichier", "✏️")}


def asked_model(text: str) -> str | None:
    """« strong », « opus » ou « fable » si le message demande ce modèle, sinon None."""
    plain = "".join(c for c in unicodedata.normalize("NFKD", text or "") if not unicodedata.combining(c)).lower()
    return next((name for name, pat in ASKED_MODEL if pat.search(plain)), None)


# ---------------------------------------------------------------------- historique
def load_history(conversation_id: int, pending_ids: set[str] = frozenset()) -> list[dict]:
    conv = db.one("SELECT summary, summary_upto FROM conversations WHERE id = ?", (conversation_id,))
    rows = db.all("SELECT id, data FROM messages WHERE conversation_id = ? AND id > ? ORDER BY id",
                  (conversation_id, conv["summary_upto"] or 0))
    msgs = []
    if conv["summary"]:
        msgs.append({"role": "user", "content": f"[Résumé de la conversation jusqu'ici]\n{conv['summary']}", "_id": conv["summary_upto"]})
    for r in rows:
        m = json.loads(r["data"])
        if m.get("kind") == "note":
            continue
        m["_id"] = r["id"]
        msgs.append(m)
    for i, m in enumerate(msgs):  # les images anciennes coûtent cher : on ne garde que les récentes
        drop_images(m, recent=i >= len(msgs) - 6)
    return normalize(msgs, pending_ids)


def drop_images(m: dict, recent: bool = False) -> bool:
    """Retire les images d'un message, renvoyées par un outil ou jointes par l'utilisateur (photo, capture…) :
    chacune est réencodée à chaque appel du modèle. Une mention les remplace. Message récent : seules partent les
    images dont le contenu a été purgé de la base (vignette sans données)."""
    n = 0 if recent else len(m.pop("images", None) or [])
    if isinstance(m.get("content"), list):
        parts = [p for p in m["content"] if p.get("type") != "image" or (recent and p.get("data"))]
        n += len(m["content"]) - len(parts)
        m["content"] = parts + ([{"type": "text", "text": "[image omise]"}] if n else [])
    elif n:
        m["content"] = f"{m.get('content') or ''} [image omise]".strip()
    return bool(n)


def normalize(msgs: list[dict], pending_ids: set[str] = frozenset()) -> list[dict]:
    """Chaque appel d'outil est suivi de son résultat (résultats manquants synthétisés, orphelins retirés)."""
    results = {m["tool_call_id"]: m for m in msgs if m["role"] == "tool"}
    out: list[dict] = []
    for m in msgs:
        if m["role"] == "tool":
            continue
        out.append(m)
        if m["role"] == "assistant":
            for tc in m.get("tool_calls") or []:
                if tc["id"] in results:
                    out.append(results.pop(tc["id"]))
                elif tc["id"] not in pending_ids:
                    out.append({"role": "tool", "tool_call_id": tc["id"], "name": tc["name"], "content": LOST, "is_error": True})
    return out


REPLAY = ("Action non relancée : la même action, avec les mêmes paramètres, a déjà eu un résultat incertain dans cette "
          "tâche. Vérifie d'abord si elle a eu lieu (boîte d'envoi, agenda, page…). Pour la refaire malgré tout, demande "
          "d'abord l'accord de l'utilisateur avec ask_user.")


def signature(name: str, args: dict) -> str:
    return name + json.dumps(args or {}, sort_keys=True, ensure_ascii=False)


def uncertain_calls(history: list[dict]) -> set[str]:
    """Actions au résultat incertain (coupure, délai, redémarrage) depuis la dernière parole de l'utilisateur : jamais
    rejouées à l'identique sans son accord (un e-mail ne part pas deux fois)."""
    calls: dict[str, str] = {}
    out: set[str] = set()
    for m in history:
        if m["role"] == "user" and not m.get("kind"):
            out.clear()
        elif m["role"] == "assistant":
            for tc in m.get("tool_calls") or []:
                calls[tc["id"]] = signature(tc["name"], tc.get("arguments"))
        elif m["role"] == "tool":
            t = TOOLS.get(m.get("name"))
            content = m.get("content") if isinstance(m.get("content"), str) else ""
            if m.get("name") == "ask_user" and not m.get("is_error"):
                out.clear()
            elif t and t.effects and not t.untrusted and content.startswith((UNCERTAIN, LOST)) and m["tool_call_id"] in calls:
                out.add(calls[m["tool_call_id"]])
    return out


def _excerpt(text: str, limit: int) -> str:
    """Début d'un résultat, coupure signalée : sans elle, le contrôleur prenait l'absence d'une information pour une erreur."""
    if len(text) <= limit:
        return text
    # la fin compte autant que le début : un script affiche ses totaux en dernier
    tail = limit * 2 // 5
    return f"{text[:limit - tail]} [… coupé, {len(text) - limit} car. non montrés] {text[-tail:]}"


CODE_TOOLS = ("run_python", "run_shell")  # leur sortie est la seule preuve d'un calcul ou d'un rangement


def _shown(name: str, untrusted: bool, effects: bool) -> int:
    """Longueur de l'extrait montré au contrôleur."""
    return 3000 if name in CODE_TOOLS else 1000 if untrusted or not effects else 600


def action_log(history: list[dict], limit_chars: int = 16000) -> str:
    """Journal pour le contrôleur. L'en-tête externe et la ligne d'autorisation sont retirés : le corps d'un e-mail, d'une
    page ou la sortie d'un script reste visible (tâche 441 : un mail Digiposte était coupé juste avant « Periode 202610 »,
    trois refus en boucle ; banc du 31/12 : trois scripts dont le contrôleur ne voyait pas un caractère de résultat).
    Les autres lectures (agenda, souvenirs…) ont droit au même extrait que les pages : la réponse s'appuie dessus
    (tâche 584 : agenda coupé à 350 car. juste avant le rendez-vous annoncé, bonne réponse refusée).
    Tâche longue : les résultats les plus anciens sont abrégés d'abord, un par un, jusqu'à tenir dans la limite."""
    lines: list[list[str]] = []  # versions de plus en plus courtes de chaque action
    results = {m["tool_call_id"]: m for m in history if m["role"] == "tool"}
    for m in history:
        if m["role"] == "assistant":
            for tc in m.get("tool_calls") or []:
                r = results.get(tc["id"], {})
                args = json.dumps(tc.get("arguments", {}), ensure_ascii=False)
                status = "ÉCHEC" if r.get("is_error") else "ok"
                content = trust.without_note(r.get("content") if isinstance(r.get("content"), str) else "")
                t = TOOLS.get(tc["name"])
                untrusted = bool(t and t.untrusted)
                if untrusted:
                    content = content.replace(EXTERNAL_START.format(name=tc["name"]), "").replace(EXTERNAL_END, "").strip()
                size = _shown(tc["name"], untrusted, not t or t.effects)
                # Gmail Web eval place parfois l'URL et l'heure après les lignes visibles :
                # 1000 caractères coupaient cette preuve avant le contrôleur (routine #5, 13/12).
                if tc["name"] == "browser" and (tc.get("arguments") or {}).get("action") == "eval":
                    size = 2400
                head = f"- {tc['name']}({args[:600 if tc['name'] in CODE_TOOLS else 200]}) → {status} : "
                versions = [head + _excerpt(content, size)]
                if size > 1000:
                    versions.append(f"- {tc['name']}({args[:200]}) → {status} : {_excerpt(content, 1000)}")
                versions.append(f"- {tc['name']}({args[:200]}) → {status} : {_excerpt(content, 350)}")
                versions.append(f"- {tc['name']}({args[:120]}) → {status} : " + (
                    " ".join(content.split())[:100] if untrusted else _excerpt(content, 100)))
                lines.append(versions)
        elif m["role"] == "user" and m.get("kind") == "control":
            lines.append([f"- [contrôle] {message_text(m)[:200]}"])
    size = sum(len(v[0]) + 1 for v in lines)
    for keep in (2, 0):  # les deux dernières actions, celles qui prouvent le résultat, ne sont abrégées qu'en dernier
        for level in range(4):
            for v in lines[:len(lines) - keep]:
                if size <= limit_chars:
                    break
                if len(v) > 1 and (level or len(v[0]) > 1200):  # d'abord les plus longues, puis toutes
                    size -= len(v[0]) - len(v[1])
                    v.pop(0)
    text = "\n".join(v[0] for v in lines)
    # Les captures Gmail commencent par un long bandeau de navigation. Dans une tâche de tri
    # (run 486 : 88 appels), l'abrègement à 100 caractères effaçait le compteur et la dernière
    # page des premières recherches : le contrôleur ne voyait plus les preuves pourtant recueillies.
    # Garder un index borné des PREMIERS et DERNIERS états de chaque recherche, sans inventer
    # d'exhaustivité si le navigateur n'a pas montré la pagination.
    gmail: dict[str, list[str]] = {}
    for m in history:
        if m.get("role") != "tool" or m.get("name") != "browser" or m.get("is_error"):
            continue
        content = m.get("content") or ""
        url_match = re.search(r"(?m)^URL : (https://mail\.google\.com/[^\s]+)", content)
        if not url_match:
            continue
        url = url_match.group(1)
        key = url.split("/#", 1)[-1][:130]
        count = re.search(r"(?m)^\s*(\d+)\s*\n\s*sur\s*\n\s*(\d+|un grand nombre)\s*$", content)
        empty = "Aucun message ne correspond à votre recherche" in content or "OK, aucun spam" in content
        if not count and not empty and not (key.startswith("search/") or key == "spam"):
            continue
        page = "dernière page confirmée" if re.search(
            r"(?i)Résultats suivants[^\n]{0,100}(?:désactivé|disabled)|(?:désactivé|disabled)[^\n]{0,100}Résultats suivants", content
        ) else "pagination non confirmée"
        state = f"{count.group(1)}/{count.group(2)}" if count else ("aucun résultat affiché" if empty else "compteur non affiché")
        entry = f"{key} : {state} ; {page}"
        items = gmail.setdefault(key, [])
        if not items or items[-1] != entry:
            items.append(entry)
    if gmail:
        evidence = "\nPreuves Gmail (premier/dernier état observé ; pas un inventaire des messages) :\n" + "\n".join(
            f"- {item}" for items in gmail.values() for item in (items[:1] + items[-1:] if len(items) > 1 else items)
        )
        evidence = evidence[:3000]
        text = text[-max(0, limit_chars - len(evidence)):] + evidence
    return text[-limit_chars:] if len(text) > limit_chars else (text or "(aucune action)")


def memories_section(dynamic_prompt: str) -> str:
    """Extrait la section « # Souvenirs pertinents » déjà construite pour l'agent (tâche 441 : le contrôleur ignorait
    qu'un mail Digiposte était déjà marqué traité en mémoire et exigeait une revérification Drive interdite)."""
    marker = "# Souvenirs pertinents\n"
    if marker not in (dynamic_prompt or ""):
        return ""
    return dynamic_prompt.split(marker, 1)[1].split("\n\n# ", 1)[0].strip()[:2500]


# Question hypothétique sur les capacités d'Ely (« si je te confie la gestion d'une entreprise… penses-tu pouvoir y
# arriver ? ») : qwen3.5-9b prenait les souvenirs (veille IA, cohérence FB+/BAT+) et les offres de la réponse pour des
# demandes, quatre refus et des e-mails lus pour rien (tâche 571). Les souvenirs n'y servent pas au contrôleur.
HYPOTHETICAL = re.compile(r"\bsi (?:je|on|nous) (?:te|vous) (?:confi|donn|laiss|demand)\w*\b[^?]*"
                          r"\b(?:penses?|pensez|crois|croyez|serais|seriez|saurais|sauriez|pourrais|pourriez|peux|pouvez|es|[êe]tes)"
                          r"[ -](?:tu|vous)\b[^?]*\?\s*$", re.I)


# Valeurs laissées en blanc dans une réponse (« [Lien de la fiche produit] », « [Nom du vendeur] ») : rien n'a été constaté
PLACEHOLDER = re.compile(r"\[(?:lien|url|nom|ins[ée]rer|[àa] compl[ée]ter|placeholder)\b[^\]\n]{0,80}\](?!\()", re.I)
# Tâche planifiée qui demande une notification (outil notify, « via Telegram »)
NOTIFY_WANTED = re.compile(r"\bnotify\b|\b(?:via|sur|par)\s+telegram\b", re.I)
NO_ACTION = "Aucun outil n'a été utilisé : exécute réellement la tâche planifiée avec tes outils, sans rien annoncer que tu n'as pas fait."
NO_NOTIFY = ("Aucune notification n'a été envoyée alors que la tâche le demande : envoie le compte rendu avec l'outil "
             "notify (ce qui a été constaté, sans rien inventer), puis réponds.")
FICTIVE = ("La réponse contient des valeurs fictives entre crochets ([Lien…], [Nom…]) : remplace-les par ce qui a "
           "réellement été constaté avec les outils, ou retire ces éléments.")
# Demande de changer une routine existante (« inutile de m'envoyer la veille chaque jour si… ») : un petit modèle
# répondait « c'est noté » sans toucher à la tâche planifiée, et le contrôleur laissait passer
ROUTINE_WORDS = re.compile(r"\b(?:veille|routine|t[âa]che planifi[ée]e|chaque (?:jour|matin|soir|semaine|lundi|mardi|mercredi|jeudi|"
                           r"vendredi|samedi|dimanche)|tous les (?:jours|matins|soirs)|quotidien(?:ne)?s?|hebdomadaires?|r[ée]current(?:e)?s?)\b", re.I)
CHANGE_WORDS = re.compile(r"\b(?:uniquement|seulement|inutile|plus (?:besoin|la peine)|d[ée]sormais|dor[ée]navant|[àa] partir de "
                          r"(?:maintenant|demain|lundi)|modifie|change|d[ée]cale|arr[êe]te|annule|supprime|ajoute|retire|"
                          r"ne (?:m'|me )?(?:envoie|pr[ée]viens|notifie)s? (?:plus|pas|que))\b", re.I)
ROUTINE_CHANGE = ("La personne demande de modifier une routine existante (veille, rapport récurrent, tâche planifiée) et aucun "
                  "outil n'a été utilisé : applique le changement avec schedule (action=list, puis action=update id=… avec "
                  "l'instruction complétée) et confirme ce qui a été modifié ; « c'est noté » ne change rien.")
# Lien vers l'espace de fichiers dans la réponse : gemma-4-12b annonçait « [Analyse…](/files/Analyse.md) » sans avoir
# appelé file_write, le contrôleur acceptait et la personne cliquait sur un fichier introuvable
FILE_LINK = re.compile(r"\]\(/files/([^)\s]+)\)")
MISSING_FILE = ("La réponse donne un lien vers {names}, qui n'existe pas dans l'espace de fichiers : crée réellement le "
                "fichier avec file_write (contenu complet), puis donne le lien exact du fichier écrit.")
# Action annoncée sans aucun outil appelé : gemma-4-12b répondait « je vais lancer un nettoyage approfondi maintenant…
# Je commence immédiatement » à Franck (tâche 339), le contrôleur acceptait et rien n'était fait
PROMISE = re.compile(r"(?<!que )(?<!si )\bje (?:commence|lance|m['’]en occupe|m['’]y mets|vais (?:maintenant |imm[ée]diatement |"
                     r"donc |tout de suite |d[èe]s maintenant )?(?:lancer|commencer|proc[ée]der|ex[ée]cuter|effectuer|nettoyer|"
                     r"supprimer|archiver|trier|envoyer|cr[ée]er|rechercher|chercher|v[ée]rifier|m['’](?:en )?occuper|r[ée]server|"
                     r"ajouter|programmer|planifier|t[ée]l[ée]charger|classer|ranger))\b", re.I)
PROMISED = ("La réponse annonce une action (« je commence… », « je vais lancer… ») alors qu'aucun outil n'a été utilisé : "
            "fais-la réellement maintenant avec tes outils, puis rends compte de ce qui a été fait, sans rien annoncer d'autre.")
# Recherche approfondie demandée, faite en une requête : lfm3-omni-2b rendait une « analyse de marché » de la traduction
# IDML après un seul web_search, prix tirés des extraits sans ouvrir une page (tâche 371), et le contrôleur acceptait
DEEP_RESEARCH = re.compile(r"\brecherches?\s+(?:approfondies?|compl[èe]tes?|exhaustives?|d[ée]taill[ée]es?|pouss[ée]es?)\b"
                           r"|\b(?:analyse|[ée]tude)\s+(?:du\s+|de\s+)?march[ée]\b|\ble\s+maximum\s+de\s+(?:sites?|sources?)\b", re.I)
WEB_TOOLS = ("web_search", "web_fetch", "browser")
SHALLOW = ("Une recherche approfondie est demandée, mais le web n'a été consulté que une ou deux fois : multiplie les "
           "requêtes (angles, concurrents, langues), ouvre les pages sources avec web_fetch pour relever les informations "
           "(prix, offres) avec leurs liens, et n'avance rien que ces pages ne montrent ; delegate peut paralléliser.")
ALREADY_NOTIFIED = ("\nLe compte rendu a déjà été envoyé par notify : n'en renvoie pas pour répéter ou prouver ; si une action "
                    "manquait vraiment, fais-la puis envoie un seul court complément.")


def obvious_gap(objective: str, history: list[dict], answer: str, before: list[dict] = ()) -> str:
    """Manque flagrant, constaté sans modèle : le petit modèle du contrôleur laissait passer un rapport de tâche planifiée
    aux liens fictifs, jamais envoyé par notify. Chaque remarque n'est faite qu'une fois (sauf l'absence totale d'action)."""
    noted = [m.get("content") for m in history if m.get("kind") == "control"]
    scheduled = objective.startswith("[Tâche planifiée")
    no_action = action_log(history) == "(aucune action)"
    if scheduled and no_action:
        return NO_ACTION
    if not scheduled and no_action and ROUTINE_WORDS.search(objective) and CHANGE_WORDS.search(objective) \
            and not any(ROUTINE_CHANGE in str(n) for n in noted):
        return ROUTINE_CHANGE
    if not scheduled and no_action and PROMISE.search(answer or "") and not (answer or "").rstrip().endswith("?") \
            and not any(PROMISED in str(n) for n in noted):
        return PROMISED
    calls = [tc["name"] for m in history if m["role"] == "assistant" for tc in m.get("tool_calls") or []]
    if DEEP_RESEARCH.search(objective) and "delegate" not in calls and sum(n in WEB_TOOLS for n in calls) < 3 \
            and not any(SHALLOW in str(n) for n in noted):
        return SHALLOW
    if evidence.unproven_claim(answer, history, before) and not evidence.noted(history, evidence.NOTHING_DONE):
        return evidence.NOTHING_DONE
    if PLACEHOLDER.search(answer or "") and not any(FICTIVE in str(n) for n in noted):
        return FICTIVE
    if scheduled and NOTIFY_WANTED.search(objective) and not ("compte rendu interne" in objective.lower() and NO_NOTIFY_DIRECTIVE.search(objective)) \
            and not has_notified(history) and not any(NO_NOTIFY in str(n) for n in noted):
        return NO_NOTIFY
    return ""


def missing_files(answer: str, user_id: int) -> str:
    root = (settings.user_dir(user_id) / "files").resolve()
    missing = []
    for link in FILE_LINK.findall(answer or ""):
        path = unquote(re.split(r"[?#]", link)[0])
        p = (root / path).resolve()
        if p.is_relative_to(root) and not p.is_file():
            missing.append(path)
    return MISSING_FILE.format(names=", ".join(missing)) if missing else ""


# Refus qui ne réclame que la reconnexion Google, déjà signalée : le petit contrôleur refusait deux fois la routine de
# nettoyage Gmail de Gert pour un jeton expiré, malgré sa règle, et la tâche planifiée finissait bloquée sur ask_user
RECONNECT_ONLY = re.compile(r"reconne|jeton|token|invalid_grant", re.I)


def reconnect_only(history: list[dict], answer: str, missing: str) -> bool:
    blocked = any(m["role"] == "tool" and m.get("is_error") and "invalid_grant" in str(m.get("content")) for m in history)
    return blocked and "Connexions" in (answer or "") and bool(RECONNECT_ONLY.search(missing))


# Refus qui ne laisse qu'une action à la personne (« l'utilisateur doit transmettre la capture ») : relancer l'agent n'y
# peut rien ; le petit contrôleur refusait cinq fois un conseil sur les modèles locaux (tâche 330), poussant l'agent à
# charger un modèle de 27B non demandé et à finir sur « je n'ai pas pu confirmer »
USER_TODO = re.compile(r"\b(?:l['’]utilisateur|la personne)\s+(?:doit|devra|devrait)\s+(?!recevoir|[êe]tre\b)"
                       r"|\bil faut que (?:l['’]utilisateur|la personne)\b", re.I)
AGENT_TODO = re.compile(r"\bl['’]agent\s+(?:doit|devra|devrait)\b|\bil (?:faut|reste [àa])\s+(?!que (?:l['’]utilisateur|la personne)\b)", re.I)


def user_only(missing: str) -> bool:
    return bool(USER_TODO.search(missing)) and not AGENT_TODO.search(missing)


# Refus qui ne réclame rien : lfm3-omni-2b refusait « quel modèle es-tu ? » parce que « la demande ne contient pas
# d'action » (tâche 361), la routine Gmail #2 pour « La demande ne requiert pas d'action » / « n'exige pas d'action »
# (tâche 541, 5 refus), et une surveillance Digiposte pour « aucun nouveau mail pertinent n'a été trouvé », alors que
# la routine disait de terminer dans ce cas (tâche 365).
NO_ACTION_ASKED = re.compile(
    r"\b(?:demande|question)\s+(?:ne\s+(?:contient|comporte|demande|r[ée]clame|requiert|n[ée]cessite|exige)"
    r"|n['’]exige)\s+(?:pas|aucune)\s+(?:d['’])?action"
    r"|\baucune action n['’](?:est|[ée]tait|a [ée]t[ée]) (?:demand[ée]e|requise|n[ée]cessaire|exig[ée]e)",
    re.I,
)
NOTHING_NEW = re.compile(r"^\W*(?:pas de |aucun(?:e)?s? )(?:[\w'’-]+ ){0,3}?nouve(?:au|l|lle|aux|lles)\b", re.I)


def nothing_asked(objective: str, missing: str) -> bool:
    if AGENT_TODO.search(missing):
        return False
    return bool(NO_ACTION_ASKED.search(missing)) or (objective.startswith("[Tâche planifiée") and bool(NOTHING_NEW.search(missing)))


# Certaines routines demandent explicitement un bilan interne sans envoi. Le contrôleur a pourtant réclamé notify
# après deux bilans de nettoyage Gmail (tâches 519 et 522), alors que cela aurait envoyé un message non sollicité.
NOTIFY_ONLY_REFUSAL = re.compile(
    r"^(?:aucune notification n['’]a [ée]t[ée] envoy[ée]e|(?:le )?compte rendu n['’]a pas [ée]t[ée] envoy[ée]"
    r"|il faut envoyer (?:le )?(?:bilan|compte rendu))[^.!?\n]*\b(?:notify|notification|telegram)\b[.!?]?\s*$",
    re.I | re.S,
)
NO_NOTIFY_DIRECTIVE = re.compile(r"\bne\s+pas\s+(?:appeler|utiliser|envoyer)\s+(?:de\s+)?(?:notify|notification)\b"
                                  r"|\bsans\s+(?:notify|notification)\b", re.I)
NO_URGENCY = re.compile(r"\b(?:aucune|pas d['’])\s+urgence\b", re.I)


def forbidden_notification_only(objective: str, answer: str, missing: str) -> bool:
    """Écarte uniquement un refus exigeant l'envoi que la demande interdit explicitement.

    Une exception d'urgence ne peut être ignorée que si l'agent a dit qu'il n'y en avait pas.
    Les autres manques (preuve d'inventaire, facture non classée…) restent des refus.
    """
    if not ("compte rendu interne" in objective.lower() and NO_NOTIFY_DIRECTIVE.search(objective)
            and NOTIFY_ONLY_REFUSAL.search(missing.strip())):
        return False
    # Un refus composé ne se neutralise jamais : il peut signaler une véritable action manquante.
    if re.search(r"\b(?:et|mais|également|aussi|de plus|par ailleurs|facture|drive|pdf|inventaire|"
                 r"relev[ée]|cat[ée]gorie|spam|corbeille|archivage|tri|traitement|pagination|libell[ée])\b", missing, re.I):
        return False
    return "urgence" not in objective.lower() or bool(NO_URGENCY.search(answer))


def has_notified(history: list[dict]) -> bool:
    return any(m["role"] == "tool" and m.get("name") == "notify" and not m.get("is_error") for m in history)


def relaunched_since_notify(history: list[dict]) -> bool:
    """Bilan envoyé par notify puis déjà une relance du contrôleur : le petit contrôleur refusait encore le résumé matinal
    de Franck (tâche 341) pour des sections « manquantes » pourtant écrites et un rapport « en cours » déjà livré."""
    notified = False
    for m in history:
        if m["role"] == "tool" and m.get("name") == "notify" and not m.get("is_error"):
            notified = True
        elif notified and m.get("kind") == "control" and str(m.get("content", "")).startswith("[Contrôle automatique]"):
            return True
    return False


def rejection_note(missing: str, history: list[dict]) -> str:
    """Relance après un refus du contrôleur. Routine dont le bilan est déjà parti : le contrôleur réclamait des preuves
    déjà apportées et chaque relance renvoyait un nouveau message Telegram à la personne (quatre pour un seul nettoyage)."""
    text = (f"[Contrôle automatique] L'objectif n'est pas encore atteint : {missing}\n"
            "Continue sans t'arrêter : agis avec tes outils, change de stratégie si besoin.")
    if has_notified(history):
        text += ALREADY_NOTIFIED
    return text


# Verdict au JSON abîmé (guillemets non échappés dans « missing », accolade finale absente, texte entre crochets avant) :
# lfm3-omni-2b rendait deux verdicts illisibles sur un conseil de fine-tuning (tâche 379), finie « sans confirmation »
DONE_FIELD = re.compile(r'"?done"?\s*:\s*"?(true|false)\b', re.I)
MISSING_FIELD = re.compile(r'"missing"\s*:\s*"(.*)', re.S)


def read_verdict(raw: str) -> tuple[bool, str]:
    try:
        v = parse_json_loose(raw)
    except ValueError:
        v = None
    if isinstance(v, dict):
        done = v.get("done")
        if isinstance(done, str):  # « "false" » écrit en texte reste un refus
            done = {"true": True, "false": False}.get(done.strip().lower())
        if isinstance(done, bool):
            return done, str(v.get("missing", ""))
    raw = re.sub(r"<think>.*?</think>", "", raw or "", flags=re.S)
    if m := DONE_FIELD.search(raw):
        rest = MISSING_FIELD.search(raw)
        missing = re.sub(r'"?\s*\}?\s*(?:```)?\s*$', "", rest.group(1)).strip() if rest else ""
        return m.group(1).lower() == "true", missing
    raise ValueError(f"verdict illisible : {raw[:200]}")


def remaining_for(raw: str) -> str:
    """Champ « reste_a » du verdict : agent, personne ou rien ; vide si le contrôleur ne le donne pas (les règles sur la
    phrase, réglées sur de petits modèles, prennent alors le relais)."""
    try:
        v = parse_json_loose(raw)
    except ValueError:
        return ""
    who = str(v.get("reste_a") or "").strip().lower() if isinstance(v, dict) else ""
    return who if who in ("agent", "personne", "rien") else ""


async def verify(objective: str, history: list[dict], answer: str, user_id: int, today: str = "",
                 memories: str = "", relay_on_refusal: bool = False,
                 on_delta=None, before: list[dict] = (), shown: bool = False, checks=None, on_check=None) -> tuple[bool | None, str]:
    """`before` : tâches précédentes de la conversation ; `shown` : la personne voit aussi les messages intermédiaires ;
    `checks` : outils de lecture seule du contrôleur (ely/agent/checker.py).
    (None, "") : pas de verdict, ou une annonce restée sans preuve après une relance ; la tâche reste « non confirmée »."""
    if gap := missing_files(answer, user_id) or obvious_gap(objective, history, answer, before):
        return False, gap
    done, missing, raw = await _verdict(objective, history, answer, user_id, today, memories, relay_on_refusal, on_delta,
                                        before, shown, checks, on_check)
    if not done:
        return done, missing
    if claims := evidence.unproven_actions(raw, history, before):
        if evidence.noted(history, evidence.UNPROVEN[:50]):
            return None, ""
        return False, evidence.UNPROVEN.format(what=" ; ".join(claims)[:400])
    if evidence.unproven_claim(answer, history, before):  # déjà relancée pour cela (obvious_gap), et toujours rien de fait
        return None, ""
    return True, ""


async def _verdict(objective: str, history: list[dict], answer: str, user_id: int, today: str, memories: str,
                   relay_on_refusal: bool, on_delta, before: list[dict], shown: bool, checks=None,
                   on_check=None) -> tuple[bool | None, str, str]:
    """Avis du modèle : (satisfaite, manque, réponse brute)."""
    when = f"\nNous sommes {today} : juge les dates par rapport à ce jour, pas d'après tes connaissances.\n" if today else ""
    scheduled = objective.startswith("[Tâche planifiée")
    hypothetical = not scheduled and bool(HYPOTHETICAL.search(objective))
    mem_block = (f"\nSOUVENIRS CONNUS DE L'AGENT (déjà vérifiés lors de tâches précédentes ; contexte, PAS des demandes) :\n"
                 f"{memories[:2500]}\n" if memories and not hypothetical else "")
    hypothetical_rule = (
        "- La DEMANDE contient une question hypothétique sur les capacités de l'agent (« si je te confie… ») : pour cette\n"
        "  question, une réponse argumentée suffit ; n'exige ni démonstration, ni accès aux comptes, ni début d'exécution.\n"
        if hypothetical else "")
    schedule_rule = (
        "- Cette demande est l'EXÉCUTION ponctuelle d'une tâche déjà planifiée ([Tâche planifiée …]) : ne JAMAIS exiger "
        "d'appeler l'outil schedule (ni pour la créer, la vérifier ou la mettre à jour) ; juge uniquement l'exécution demandée."
        if scheduled else
        "- Modifier une routine, une veille ou une tâche planifiée (fréquence, conditions d'envoi, contenu) est une action :\n"
        "  satisfaite seulement par un appel schedule (update) réussi, jamais par « c'est noté »."
    )
    context = evidence.context_block(before, user_id) if before and not scheduled else ""
    context_part = (f"\nÉCHANGES PRÉCÉDENTS (pour comprendre la demande et savoir ce qui est déjà fait ; ne les rejuge pas) :\n"
                    f"{context}\n" if context else "")
    said = evidence.shown_before_answer(history) if shown else ""
    said_part = f"\nMESSAGES DÉJÀ AFFICHÉS À LA PERSONNE PENDANT LA TÂCHE (ils font partie de la réponse) :\n{said}\n" if said else ""
    prompt = f"""Tu es le contrôleur qualité d'un agent autonome. Détermine si la DEMANDE de l'utilisateur est entièrement satisfaite.
{when}
DEMANDE (et ajouts éventuels) :
{objective[:4000]}
{context_part}{mem_block}
ACTIONS EFFECTUÉES PAR L'AGENT (outils et résultats) :
{action_log(history)}
{said_part}
RÉPONSE FINALE DE L'AGENT :
{answer[:4000]}

Règles :
- Question, conseil ou conversation : satisfaite si la réponse y répond correctement et complètement, sans exiger
  d'action, d'installation ou d'essai que la demande ne réclame pas.
- Action demandée (envoyer, publier, réserver, créer, ajouter, acheter, planifier, rédiger un fichier…) : satisfaite
  uniquement si les résultats d'outils prouvent qu'elle a réellement été effectuée avec succès. Une intention
  (« je vais… »), une simple description ou un brouillon non demandé ne suffit pas.
- Si l'agent pose une question à l'utilisateur : satisfaite seulement si l'information est réellement impossible à obtenir
  autrement (code reçu par SMS, mot de passe inconnu, choix strictement personnel sans défaut raisonnable).
- Si l'agent déclare un blocage : non satisfaite s'il reste des alternatives raisonnables (autre site, navigateur,
  autre méthode, recherche).
- Blocage que seul l'utilisateur peut lever (compte à reconnecter, ex. invalid_grant ; connexion ou autorisation
  exigée sur un site tiers sans identifiants enregistrés) : satisfaite dès que les résultats d'outils le prouvent,
  que l'agent a tenté les accès disponibles, n'annonce rien de faux et signale clairement le blocage (ce qui n'a pas
  pu être fait et pourquoi). Ne pas relancer pour reformuler ni exiger ask_user, en particulier sur une tâche planifiée.
- Si le seul manque est une action de l'utilisateur (fournir un fichier ou une information qu'il est seul à avoir,
  faire un essai de son côté) que l'agent lui a demandée : satisfaite.
- Ne jamais exiger plus que la demande : ni achat, panier, parcours de commande, création de compte sur un site, saisie
  de données personnelles ou paiement que l'utilisateur n'a pas demandés expressément. Une recherche ou comparaison de
  prix est satisfaite par des prix constatés sur les pages marchandes avec leurs sources, sans passer par le panier.
- Une consigne explicite « compte rendu interne uniquement ; ne pas appeler notify/Telegram » prime sur toute habitude
  de notifier les tâches planifiées : ne réclame jamais notify pour ce bilan sans preuve d'une urgence visée par la demande.
- Compte rendu déjà envoyé (résultat notify confirmé) : ne pas exiger un nouvel envoi, et ne pas refuser pour un détail de
  forme (titre, signature, intitulé d'une section) : seul un manque de fond justifie alors une relance. Ne pas redemander une preuve
  que les résultats d'outils contiennent déjà ; un document déjà présent là où il doit être n'a pas à être ajouté.
- Les souvenirs connus de l'agent listés ci-dessus (si présents) font foi pour savoir qu'un identifiant, un document ou
  une période a déjà été traité lors d'une tâche précédente : ne demande pas de le revérifier si la demande ne l'exige pas
  ou l'interdit.
- Un résultat marqué « [… coupé » n'est montré qu'en partie, alors que l'agent l'a lu en entier : ne pas y trouver
  une information ne prouve pas que la réponse est fausse. Ne refuse pas pour ce seul motif.
- Seule la DEMANDE fixe ce qui est attendu : un sujet présent uniquement dans les souvenirs, ou une action que l'agent
  propose en option dans sa réponse, n'est pas un manque.
- Ce qui a été fait dans les échanges précédents reste acquis : ne demande pas de le refaire ni de le reprouver.
{hypothetical_rule}{schedule_rule}
{checker.RULES if checks else ""}
Dans « actions », relève chaque action que la réponse présente comme faite et qui change quelque chose (envoyé, créé,
modifié, supprimé, mémorisé, publié, réservé…), avec le nom exact de l'outil dont le résultat ci-dessus la prouve, ou ""
si aucun ne la prouve. Lire, chercher, calculer ou rédiger dans la réponse n'en est pas une. Aucune action : liste vide.

Si « done » est false, « reste_a » dit qui peut faire ce qui manque : "agent" (il a encore un moyen d'agir), "personne"
(seule la personne le peut, et l'agent le lui a dit) ou "rien" (rien ne manque vraiment).

Réponds uniquement en JSON : {{"done": true ou false, "missing": "TOUT ce qui manque, en une seule fois, et comment y arriver (bref)", "reste_a": "agent", "personne" ou "rien", "actions": [{{"annonce": "ce qui est annoncé comme fait", "outil": "nom de l'outil"}}]}}"""
    allowed = VERIFY_DEADLINE * 3 if checks else VERIFY_DEADLINE  # recompter prend plusieurs allers-retours

    def ask(model: str | None):
        return checker.ask(prompt, checks, role="fast", user_id=user_id, purpose="verify", model=model, on_delta=on_delta,
                           on_check=on_check)

    deadline = asyncio.get_running_loop().time() + allowed
    relay = None
    for attempt in range(2):
        try:
            left = deadline - asyncio.get_running_loop().time()
            raw = await asyncio.wait_for(ask(relay), max(left, 0.01))
            done, missing = read_verdict(raw)
            missing = missing[:1200]
            left_to = remaining_for(raw)
            if not done and relaunched_since_notify(history):
                # bilan déjà livré, puis déjà complété : trois manques signalés un par un faisaient trois messages Telegram de
                # plus (résumé du 31/12). L'écart reste noté comme un refus, pour l'analyse de la nuit.
                log.info("contrôleur : bilan livré et complété, pas de nouvelle relance : %s", missing[:300])
                return True, "", ""
            if not done and left_to in ("personne", "rien"):
                log.info("contrôleur : refus sans suite pour l'agent (%s) : %s", left_to, missing[:200])
                return True, "", ""
            if not done and left_to != "agent" and (reconnect_only(history, answer, missing) or user_only(missing)
                             or nothing_asked(objective, missing) or forbidden_notification_only(objective, answer, missing)):
                return True, "", ""
            if not done and relay_on_refusal and relay is None:
                # tâche 544 : le petit contrôleur local refusait en boucle une demande déjà satisfaite (en exigeant un
                # déploiement jamais demandé) ; à partir du second refus, le relais distant tranche une fois
                chain = registry.chain("fast")
                now_t = time.time()
                first = next((r for r in chain if registry.stalled.get(r, 0) <= now_t), "")
                if first.partition(":")[0] in LOCAL and (confirm := registry.remote_relay("fast")):
                    try:
                        confirm_raw = await asyncio.wait_for(ask(confirm), allowed)
                        cdone, cmissing = read_verdict(confirm_raw)
                        cmissing = cmissing[:1200]
                        if (cdone or reconnect_only(history, answer, cmissing) or user_only(cmissing)
                                or nothing_asked(objective, cmissing)):
                            return True, "", confirm_raw if cdone else ""
                        return False, cmissing, confirm_raw
                    except Exception as e:
                        log.info("vérification de confirmation impossible (%s) : %s", confirm, e)
            return done, missing, raw
        except TimeoutError:
            # qwen3.5-9b local (rôle fast) réfléchissait au-delà du délai à chaque vérification : aucun verdict en trois
            # jours, 15 tâches sur 20 « sans confirmation » (tâches 400 à 403). Le modèle local trop lent passe en fin
            # de chaîne et le relais rend le verdict, avec son propre délai.
            chain = registry.chain("fast")
            now_t = time.time()
            slow = next((r for r in chain if registry.stalled.get(r, 0) <= now_t), "")
            if attempt or slow.partition(":")[0] not in LOCAL:
                log.info("vérification abandonnée : pas de réponse en %d s", allowed)
                break
            registry.stalled[slow] = now_t + STALL_PENALTY
            # Si model_fallbacks est réglé sur un modèle local, chain("fast") n'a aucun modèle distant : on relaie alors
            # vers le modèle distant déjà choisi (strong/main), sinon vers un autre modèle non pénalisé.
            relay = registry.remote_relay("fast")
            if not relay:
                relay = next((r for r in chain if r != slow and registry.stalled.get(r, 0) <= now_t), None)
            if not relay:
                log.info("vérification abandonnée : aucun autre modèle disponible après %s", slow)
                break
            log.info("vérification : %s sans réponse en %d s, relais vers %s", slow, allowed, relay)
            deadline = asyncio.get_running_loop().time() + allowed
        except Exception as e:  # réponse tronquée ou illisible : un nouvel essai, puis on ne bloque jamais l'utilisateur
            log.info("vérification impossible (essai %d) : %s", attempt + 1, e)
    return None, "", ""  # pas de verdict : la réponse est rendue, la tâche reste « non confirmée »


def run_messages(run_id: int) -> list[dict]:
    """Messages complets d'une tâche, depuis la base (indépendant de la compaction du contexte)."""
    return [json.loads(r["data"]) for r in db.all("SELECT data FROM messages WHERE run_id = ? ORDER BY id", (run_id,))]


# ---------------------------------------------------------------------- compaction
ELIDED = "elague-"


def keep_elided(root: Path):
    """Range le texte retiré du contexte dans .sorties et rend son chemin : l'agent peut le relire avec file_read."""
    def keep(content: str) -> str:
        path = root / ".sorties" / f"{ELIDED}{hashlib.sha256(content.encode()).hexdigest()[:12]}.txt"
        try:
            if not path.exists():
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")
            return f".sorties/{path.name}"
        except OSError as e:
            log.info("résultat élagué non conservé : %s", e)
            return ""
    return keep


def elide(history: list[dict], keep_last: int = 8, keep=None) -> bool:
    changed = False
    for m in history[:-keep_last]:
        if m["role"] == "tool":
            c = m.get("content") or ""
            if len(c) > 1500:
                path = keep(c) if keep else ""
                m["content"] = c[:700] + "\n[… résultat élagué pour économiser le contexte" + (
                    f" ; texte complet : file_read path=\"{path}\"]" if path else "]")
                changed = True
        changed = drop_images(m) or changed
    return changed


async def summarize(msgs: list[dict], user_id: int, on_delta=None) -> str:
    text = []
    for m in msgs:
        if m["role"] == "tool":
            text.append(f"[résultat {m.get('name')}] {(m.get('content') or '')[:400]}")
        elif m["role"] == "assistant":
            calls = ", ".join(f"{tc['name']}({json.dumps(tc.get('arguments', {}), ensure_ascii=False)[:120]})" for tc in m.get("tool_calls") or [])
            text.append(f"[Ely] {message_text(m)[:1500]}" + (f" → outils : {calls}" if calls else ""))
        else:
            text.append(f"[Utilisateur] {message_text(m)[:2000]}")
    body = "\n".join(text)[-60000:]
    prompt = ("Résume cet échange entre un utilisateur et son agent Ely pour que l'agent puisse continuer sans rien perdre : "
              "demandes, décisions, informations obtenues (noms, dates, adresses, identifiants de rendez-vous, liens, fichiers), "
              "actions réussies, actions échouées et pourquoi, ce qui reste à faire. Sois factuel et dense (max 400 mots).\n\n" + body)
    return await registry.complete(prompt, role="fast", max_tokens=1500, user_id=user_id, purpose="compaction", on_delta=on_delta)


LOCAL_TRIES = 2  # échecs de suite avant de confier une routine au modèle d'escalade
LOCAL_RETRY = 7 * 86400  # puis nouvel essai du modèle local, au cas où la routine ou ses compétences auraient changé


def too_hard_for(schedule_id: int | None, ref: str) -> bool:
    """Cette routine a-t-elle dépassé ce modèle local à ses derniers essais ? (escalade nécessaire, ou objectif manqué)"""
    if not schedule_id:
        return False
    last = db.all("SELECT status, state, created_at FROM runs WHERE json_extract(state, '$.schedule_id') = ? AND json_extract(state, '$.local_start') = ? "
                  "AND status IN ('done', 'unverified', 'error') ORDER BY id DESC LIMIT ?", (schedule_id, ref, LOCAL_TRIES))
    return (len(last) == LOCAL_TRIES and last[0]["created_at"] > now() - LOCAL_RETRY
            and all(r["status"] != "done" or json.loads(r["state"]).get("escalated") for r in last))


# ---------------------------------------------------------------------- boucle
class AgentLoop:
    def __init__(self, runner: Runner, st: ConvState, run_id: int, user: dict) -> None:
        self.runner = runner
        self.st = st
        self.run_id = run_id
        self.user = user
        self.conv_id = st.conversation_id
        run = db.one("SELECT * FROM runs WHERE id = ?", (run_id,))
        self.run_row = run
        self.state = json.loads(run["state"] or "{}")
        self.conv = db.one("SELECT * FROM conversations WHERE id = ?", (self.conv_id,))
        self.escalated = bool(self.state.get("escalated"))
        # session d'auto-amélioration : son propre modèle (Réglages → Modèles → Auto-amélioration)
        self.selfdev = self.conv.get("channel") == "selfdev" and user.get("role") == "admin"
        self.ask_lock = asyncio.Lock()
        self.repeats: dict[str, tuple[int, float]] = {}  # signature d'appel → (nombre, dernier appel)
        self.tool_ctx: ToolContext | None = None
        self.compact_retry_after: float = 0.0

    async def emit(self, type_: str, data: dict | None = None) -> None:
        await self.runner.emit(self.st, type_, data)

    def save_state(self, **kw) -> None:
        self.state.update(kw)
        fields = {"state": json.dumps(self.state), "updated_at": now()}
        if "steps" in kw:
            fields["steps"] = kw["steps"]
        db.update("runs", "id = ?", (self.run_id,), **fields)

    def persist(self, msg: dict) -> int:
        clean = {k: v for k, v in msg.items() if not k.startswith("_")}
        mid = save_message(self.conv_id, self.run_id, clean, self.user["id"])
        msg["_id"] = mid
        return mid

    async def publish_message(self, mid: int) -> None:
        await self.emit("message", {"message": public_message(db.one("SELECT * FROM messages WHERE id = ?", (mid,)))})

    # ---------------------------------------------------------------- questions à l'utilisateur
    async def ask(self, question: str, options: list[str] | None, tool_call_id: str) -> str:
        async with self.ask_lock:  # deux ask_user dans le même tour : l'un après l'autre
            return await self._ask(question, options, tool_call_id)

    async def _ask(self, question: str, options: list[str] | None, tool_call_id: str) -> str:
        from ..notify import notify

        self.st.status = "waiting_user"
        self.runner.keep_awake()
        self.st.ask = {"question": question, "options": options or [], "tool_call_id": tool_call_id}
        self.st.ask_future = asyncio.get_running_loop().create_future()
        db.run("UPDATE runs SET status = 'waiting_user', updated_at = ? WHERE id = ?", (now(), self.run_id))
        self.save_state(pending_ask=self.st.ask)
        await self.emit("ask_user", self.st.ask)
        asyncio.create_task(notify(self.user["id"], tv(self.user, "Ely a besoin de vous", "Ely a besoin de toi"), question, url=f"/?c={self.conv_id}", tag=f"ask-{self.conv_id}"))
        try:
            return await self.st.ask_future
        finally:
            if not self.runner.shutting_down:  # redémarrage : la question reste en attente et sera reposée
                await self._ask_done()

    async def _ask_done(self) -> None:
        self.st.status = "running"
        self.runner.keep_awake()
        self.st.ask = None
        self.st.ask_future = None
        db.run("UPDATE runs SET status = 'running', updated_at = ? WHERE id = ?", (now(), self.run_id))
        self.state.pop("pending_ask", None)
        self.save_state()
        await self.emit("status", {"status": "running"})

    # ---------------------------------------------------------------- outils
    async def keep_start(self, calls: list[dict]) -> None:
        """Avant le premier outil qui touche aux fichiers : copie de l'état de départ, pour pouvoir rejouer la tâche si
        elle échoue (ely/selfdev/journal.py)."""
        if self.selfdev or self.state.get("kept") or settings.replay or not {c["name"] for c in calls} & {"run_python", "run_shell", "file_write"}:
            return
        from ..selfdev import journal

        self.save_state(kept=True)  # une seule copie, même si elle échoue
        try:
            await asyncio.to_thread(journal.keep_start, self.run_id, settings.user_dir(self.user["id"]) / "files")
        except Exception as e:
            log.info("état de départ non gardé : %s", e)

    async def run_tool(self, ctx: ToolContext, tc: dict, fail_counts: dict, blocked: set[str] = frozenset()) -> dict:
        t = TOOLS.get(tc["name"])
        label = t.label if t else tc["name"]
        icon = t.icon if t else "⚙️"
        await self.emit("tool_start", {"id": tc["id"], "name": tc["name"], "label": label, "icon": icon,
                                       "args": _preview_args(tc.get("arguments", {}))})
        call_ctx = replace(ctx, extra={**ctx.extra, "tool_call_id": tc["id"]})
        call_ctx.ask = lambda q, o, _id=tc["id"]: self.ask(q, o, _id)
        sig = signature(tc["name"], tc.get("arguments"))
        count, last = self.repeats.get(sig, (0, 0.0))
        self.repeats[sig] = (count + 1, time.monotonic())
        if sig in blocked:
            res = ToolResult(REPLAY, is_error=True)
        elif t and not t.effects and count >= REPEAT_LIMIT and time.monotonic() - last < REPEAT_WINDOW:
            # un petit modèle refaisait la même recherche web toutes les 9 s pendant 40 min
            res = ToolResult(f"Appel identique déjà fait {count} fois à l'instant : le résultat, inchangé, est plus haut. "
                             "Ne le refais pas : passe à l'étape suivante (autre requête, autre outil) ou rédige ta réponse.",
                             is_error=True)
            await self.escalate("l'agent répète la même action, escalade vers le modèle le plus fort")
        else:
            res = await execute(call_ctx, tc["name"], tc.get("arguments") or {})
        content = res.content
        if res.is_error:
            fail_counts[sig] = fail_counts.get(sig, 0) + 1
            if fail_counts[sig] >= 3:
                content += "\n⚠️ Cette même action a déjà échoué plusieurs fois : change d'approche (autre outil, autre méthode)."
        msg = {"role": "tool", "tool_call_id": tc["id"], "name": tc["name"], "content": content, "is_error": res.is_error}
        if res.images:
            msg["images"] = res.images
        if res.files:
            msg["files"] = res.files
        mid = self.persist(msg)
        await self.publish_message(mid)
        await self.emit("tool_end", {"id": tc["id"], "name": tc["name"], "ok": not res.is_error, "message_id": mid,
                                     "preview": content[:300], "files": res.files})
        return msg

    # ---------------------------------------------------------------- choix du modèle
    async def escalate(self, reason: str) -> None:
        """Passe au modèle d'escalade jusqu'à la fin de la tâche, en le disant."""
        strong = registry.resolve("strong")
        if self.escalated or self.selfdev:
            return
        if not strong:
            await self.emit("model", {"model": registry.resolve("main"),
                                      "reason": "aucun modèle d'escalade n'est choisi (Réglages → Modèles) : je continue avec le modèle principal"})
            return
        self.escalated = True
        self.save_state(escalated=True)
        if self.tool_ctx:  # les sous-agents délégués suivent le modèle de la tâche
            self.tool_ctx.extra["role"] = "strong"
        await self.emit("model", {"model": strong, "reason": f"{reason} : bascule sur {strong}"})

    async def honor_request(self, text: str) -> None:
        """« Prends le modèle fort », « utilise Opus »… dans un message de l'utilisateur."""
        asked = asked_model(text)
        if asked == "strong":
            await self.escalate("modèle fort demandé")
        elif asked in CLAUDE_NAMES:  # Claude par l'Agent SDK n'est pas encore relié : le modèle fort le remplace
            await self.escalate(f"Claude {CLAUDE_NAMES[asked]} n'est pas encore relié à Ely, modèle fort à la place")

    # ---------------------------------------------------------------- appel modèle
    async def on_progress(self, kind: str, data) -> None:
        """Avancement d'un modèle local ; seul relayé pour un contrôle ou un résumé, dont le texte ne s'affiche pas."""
        if kind == "progress":
            await self.emit("progress", data)

    async def call_model(self, system: list[str], history: list[dict], schemas: list[dict] | None, model: str | None):
        async def on_delta(kind: str, text: str) -> None:
            if kind == "progress":
                return await self.on_progress(kind, text)
            await self.emit("delta", {"kind": kind, "text": text})

        async def on_switch(ref: str, reason: str) -> None:
            await self.emit("stream_reset", {})
            await self.emit("model", {"model": ref, "reason": reason})

        if self.selfdev and claude_agent.is_claude(registry.resolve("selfdev")):
            role = "strong" if registry.resolve("strong") else "main"  # Claude a passé la main (panne, reprise)
        elif self.selfdev:
            role = "selfdev"
        elif self.escalated and registry.resolve("strong"):
            role = "strong"
        else:
            role = "main"
        for attempt in range(len(RETRY_DELAYS) + 1):
            try:
                self.st.partial = ""
                self.st.thinking = ""
                resp = await registry.chat(role=role, model=model if role == "main" else None, system=system,
                                           messages=[{k: v for k, v in m.items() if not k.startswith("_")} for m in history],
                                           tools=schemas, on_delta=on_delta, user_id=self.user["id"], purpose="agent",
                                           on_switch=on_switch)
                await self.emit("model", {"model": resp.model})
                return resp
            except LLMError as e:
                if e.kind == "context" and attempt < 3:
                    await self.compact(history, force=True, model=e.model or None)
                    continue
                if attempt >= len(RETRY_DELAYS) or not e.retryable:  # clé refusée, aucun modèle… : inutile d'attendre
                    raise
                delay = RETRY_DELAYS[attempt]
                await self.emit("status", {"status": "retrying", "detail": f"Modèles indisponibles, nouvel essai dans {delay} s : {str(e)[:200]}"})
                await asyncio.sleep(delay)
        raise LLMError("Le modèle n'a pas pu répondre malgré plusieurs essais.")

    async def compact(self, history: list[dict], force: bool = False, model: str | None = None) -> None:
        """Condense l'historique ; `model` : celui dont le contexte a débordé (sinon le modèle de la conversation)."""
        try:
            ref = [model] if model else registry.chain("main", self.conv.get("model") or None)[:1]
            ctx_len = registry.info(ref[0]).context if ref else 128_000
        except Exception:
            ctx_len = 128_000
        limit = min(settings.context_soft_limit, int(ctx_len * 0.6))
        if not force and estimate_tokens(history) < limit:
            return
        elide(history, keep=keep_elided(settings.user_dir(self.user["id"]) / "files"))
        if not force and estimate_tokens(history) < limit * 0.8:
            return
        if not force and time.monotonic() < self.compact_retry_after:
            return
        # couper à une frontière propre (jamais sur un résultat d'outil)
        target = int(limit * 0.35)
        cut, acc = len(history), 0
        for i in range(len(history) - 1, 0, -1):
            acc += estimate_tokens([history[i]])
            if acc > target and history[i]["role"] != "tool":
                cut = i
                break
        cut = min(cut, len(history) - 2)
        while cut > 1 and history[cut]["role"] == "tool":
            cut -= 1
        if cut <= 1:
            return
        await self.emit("status", {"status": "running", "detail": "Résumé du contexte…"})
        try:
            summary = await summarize(history[:cut], self.user["id"], self.on_progress)
            if not isinstance(summary, str) or not summary.strip():
                # Un fournisseur peut répondre sans texte : ce n'est pas un
                # résumé et ne doit jamais faire avancer summary_upto.
                raise ValueError("résumé vide : historique conservé")
        except Exception as e:
            log.warning("résumé impossible : %s", e)
            self.compact_retry_after = time.monotonic() + STALL_PENALTY
            return
        self.compact_retry_after = 0.0
        upto = max((m.get("_id") or 0) for m in history[:cut])
        db.update("conversations", "id = ?", (self.conv_id,), summary=summary, summary_upto=upto)
        history[:cut] = [{"role": "user", "content": f"[Résumé de la conversation jusqu'ici]\n{summary}", "_id": upto}]

    # ---------------------------------------------------------------- exécution
    async def run(self, resume: bool = False) -> None:
        if self.selfdev and await self.delegate_to_claude(resume):
            asyncio.create_task(self.after_run())
            return
        user = self.user
        objective = self.run_row["objective"]
        pending = self.state.get("pending_ask") if resume else None
        history = load_history(self.conv_id, {pending["tool_call_id"]} if pending else set())

        selfdev = self.selfdev
        # Les sous-agents (delegate) tournaient toujours sur le modèle principal, même quand la tâche avait été escaladée :
        # sur un petit modèle local, ils rendaient des gabarits vides (« [Nom du Modèle A] », « [JJ/MM/AAAA] »).
        role = "strong" if self.escalated and registry.resolve("strong") else "main"
        ctx = ToolContext(user=user, conversation_id=self.conv_id, run_id=self.run_id, emit=self.emit,
                          extra={"selfdev": selfdev, "role": role})
        self.tool_ctx = ctx
        tools = tools_for(ctx)
        schemas = [t.schema() for t in tools]
        stable = STABLE
        if selfdev:
            from ..selfdev.tools import SELFDEV_GUIDE
            stable = f"{STABLE}\n\n{SELFDEV_GUIDE}"
        system = [stable, await dynamic_block(user, objective, self.state.get("channel", self.conv.get("channel") or "web"))]
        model = self.conv.get("model") or None
        await self.emit("status", {"status": "running"})
        await self.honor_request(objective)
        # Routine : le modèle local commence, l'escalade prend le relais si le contrôleur refuse. Un petit modèle répondait
        # « c'est noté, je l'exécuterai demain » à chaque fois : une routine qui le dépasse part sur le modèle d'escalade.
        ref = model or registry.resolve("main") or ""
        if objective.startswith("[Tâche planifiée") and ref.partition(":")[0] in LOCAL and "local_start" not in self.state \
                and registry.resolve("strong"):
            if too_hard_for(self.state.get("schedule_id"), ref):
                self.save_state(local_start="")
                await self.escalate("routine que le modèle local n'a pas su mener seul les dernières fois")
            else:
                self.save_state(local_start=ref)

        steps = int(self.run_row["steps"] or 0)
        rejections = int(self.state.get("rejections", 0))
        no_progress = int(self.state.get("no_progress", 0))
        successes = 0
        empty = 0
        fail_counts: dict[str, int] = {}
        # reprise juste après la réponse finale (redémarrage pendant la vérification) : on vérifie directement,
        # sans rappeler le modèle sur un historique qui se termine par sa propre réponse
        final_pending = (resume and not pending and history and history[-1]["role"] == "assistant"
                         and not history[-1].get("tool_calls") and history[-1].get("content"))

        if pending:  # reprise après redémarrage pendant une question à l'utilisateur
            answer = await self.ask(pending["question"], pending.get("options"), pending["tool_call_id"])
            # question du contrôle des actions : l'accord attend l'appel identique, refait par le modèle
            name, content = trust.answered(self.run_id, pending["tool_call_id"], answer) or \
                ("ask_user", f"Réponse de l'utilisateur : {answer}")
            msg = {"role": "tool", "tool_call_id": pending["tool_call_id"], "name": name, "content": content}
            self.persist(msg)
            history = load_history(self.conv_id)

        while True:
            if self.st.queue:  # messages ajoutés pendant la tâche
                for q in self.st.queue:
                    history.append({k: v for k, v in q.items()})
                    if q.get("role") == "user" and isinstance(q.get("content"), str):
                        await self.honor_request(q["content"])
                self.st.queue.clear()
                objective = db.val("SELECT objective FROM runs WHERE id = ?", (self.run_id,)) or objective

            if final_pending and not self.st.queue:
                msg = history[-1]
                final_pending = False
            else:
                final_pending = False
                if settings.max_steps and steps >= settings.max_steps:
                    history.append({"role": "user", "kind": "control", "content": "[Limite d'étapes atteinte] N'appelle plus d'outil. "
                                    "Fais le point : ce qui est fait, ce qui reste, et la meilleure suite possible."})
                    resp = await self.call_model(system, history, schemas, model)  # outils déclarés : l'historique en contient
                    msg = resp.to_message()
                    msg.pop("tool_calls", None)
                    msg["content"] = msg["content"] or "J'ai atteint la limite d'étapes pour cette tâche."
                    await self.publish_message(self.persist(msg))
                    db.run("UPDATE runs SET status = 'stopped', updated_at = ? WHERE id = ?", (now(), self.run_id))
                    break

                await self.compact(history)
                resp = await self.call_model(system, history, schemas, model)
                msg = resp.to_message()
                if not msg["content"] and not msg.get("tool_calls"):
                    empty += 1
                    # gemma-4-12b (LM Studio) rendait trois réponses vides de suite, 33 minutes perdues avant l'erreur :
                    # dès la première, la suite passe au modèle d'escalade
                    await self.escalate("réponse vide du modèle")
                    if empty >= 3:
                        raise LLMError("Le modèle renvoie des réponses vides : essaie un autre modèle (menu en haut).")
                    history.append({"role": "user", "kind": "control", "content": "[Contrôle] Ta réponse était vide. Continue la tâche ou donne ta réponse finale."})
                    continue
                empty = 0
                history.append(msg)
                await self.publish_message(self.persist(msg))
                self.st.partial = ""

                if msg.get("tool_calls"):
                    steps += 1
                    blocked = uncertain_calls(history)
                    await self.keep_start(msg["tool_calls"])
                    results = await asyncio.gather(*(self.run_tool(ctx, tc, fail_counts, blocked) for tc in msg["tool_calls"]))
                    history.extend(results)
                    successes += sum(1 for r in results if not r.get("is_error"))
                    self.save_state(steps=steps)
                    continue

            if self.st.queue:
                continue

            answer = msg["content"]
            final = "done"
            if not TRIVIAL.match(objective.strip()) or evidence.CLAIM.search(answer or "") or PROMISE.search(answer or ""):
                await self.emit("status", {"status": "running", "detail": "Vérification de l'objectif…"})
                messages = run_messages(self.run_id)
                checks = checker.for_task(user, messages)

                async def on_check(name: str) -> None:
                    await self.emit("status", {"status": "running", "detail": "Vérification sur pièces…"})

                done, missing = await verify(
                    objective, messages, answer, user["id"], today_text(user), memories_section(system[1]),
                    relay_on_refusal=rejections >= 1, on_delta=self.on_progress,
                    before=evidence.load_before(self.conv_id, self.run_id),
                    shown=(self.state.get("channel") or self.conv.get("channel") or "web") not in evidence.ONLY_FINAL,
                    checks=checks, on_check=on_check)
                if checks and checks.used:
                    self.save_state(checked=(self.state.get("checked") or [])[-20:] + checks.used)
                await self.emit("verify", {"done": done, "missing": missing})
                if done is None:
                    final = "unverified"
                elif not done:
                    rejections += 1
                    no_progress = no_progress + 1 if successes == 0 else 1
                    successes = 0
                    self.save_state(rejections=rejections, no_progress=no_progress)
                    if rejections < settings.max_verify_retries and no_progress < 3:
                        if registry.resolve("strong"):  # dès le premier échec, sans attendre de piétiner
                            await self.escalate("objectif pas encore atteint, escalade vers le modèle le plus fort")
                        note = {"role": "user", "kind": "control", "content": rejection_note(missing, history)}
                        history.append(note)
                        await self.publish_message(self.persist(note))
                        continue
                    # relances épuisées : la réponse est rendue, sans la présenter comme une réussite
                    final = "unverified"
                    note = {"role": "assistant", "kind": "note", "unverified": True, "content": tv(
                        user, f"⚠️ Je n'ai pas pu confirmer que votre demande est entièrement satisfaite. Reste à faire : {missing}",
                        f"⚠️ Je n'ai pas pu confirmer que ta demande est entièrement satisfaite. Reste à faire : {missing}")}
                    await self.publish_message(self.persist(note))
            db.run("UPDATE runs SET status = ?, updated_at = ? WHERE id = ?", (final, now(), self.run_id))
            break

        asyncio.create_task(self.after_run())

    # ---------------------------------------------------------------- auto-amélioration confiée à Claude
    async def delegate_to_claude(self, resume: bool) -> bool:
        """True si la tâche a été traitée ici : mission Claude menée, ou interrompue par un redémarrage."""
        if resume and self.state.get("claude"):
            # Claude travaillait quand Ely s'est arrêtée : on ne sait pas où il en était, on ne relance pas (LOST)
            note = {"role": "assistant", "kind": "note", "content": (
                "⚠️ La mission confiée à Claude a été interrompue par un redémarrage d'Ely. Elle n'est pas relancée "
                "automatiquement : ses modifications non déployées restent dans la copie de travail. Relancez "
                "l'auto-amélioration pour la reprendre.")}
            await self.publish_message(self.persist(note))
            db.run("UPDATE runs SET status = 'stopped', updated_at = ? WHERE id = ?", (now(), self.run_id))
            return True
        ref = registry.resolve("selfdev")
        if resume or self.state.get("without_claude") or not claude_agent.is_claude(ref):
            return False
        return await self.run_with_claude(ref, self.run_row["objective"])

    async def run_with_claude(self, ref: str, objective: str) -> bool:
        """Mission entière menée par Claude dans la copie de travail. Redémarrage éventuel à la fin seulement.
        False : Claude n'a rien pu faire, la boucle habituelle prend le relais sur l'escalade ou le principal."""
        from ..selfdev import pipeline
        from ..selfdev.tools import claude_session

        ctx = ToolContext(user=self.user, conversation_id=self.conv_id, run_id=self.run_id, emit=self.emit,
                          extra={"selfdev": True, "defer_restart": True})
        acted = False
        result: dict = {}
        actions: list[dict] = []  # pour le compte rendu si la mission doit être relancée sans Claude
        texts: list[str] = []
        await self.emit("status", {"status": "running"})
        await self.emit("model", {"model": ref})
        self.save_state(claude=ref)
        try:
            await pipeline.ensure_session()
            async for ev in claude_agent.run(claude_session(ctx, objective, ref)):
                if ev["type"] == "text":
                    texts.append(ev["text"])
                    await self.emit("stream_reset", {})
                    await self.emit("delta", {"kind": "text", "text": ev["text"]})
                elif ev["type"] == "tool_start":
                    acted = True
                    name, label, icon = _claude_tool(ev["name"])
                    args = {k: v.replace(f"{pipeline.WORKTREE}/", "") if isinstance(v, str) else v
                            for k, v in (ev.get("input") or {}).items()}
                    await self.emit("tool_start", {"id": ev["id"], "name": name, "label": label, "icon": icon,
                                                   "args": _preview_args(args)})
                    actions.append({"id": ev["id"], "label": label, "icon": icon, "args": _preview_args(args)})
                elif ev["type"] == "tool_end":
                    for a in actions:
                        if a["id"] == ev["id"]:
                            a.update(ok=ev["ok"], preview=ev.get("content") or "")
                    await self.emit("tool_end", {"id": ev["id"], "name": _claude_tool(ev["name"])[0], "ok": ev["ok"],
                                                 "preview": (ev.get("content") or "")[:300]})
                elif ev["type"] == "result":
                    result = ev
        except Exception as e:  # SDK absent, CLI introuvable, identifiants refusés, coupure…
            log.warning("mission Claude : %s", e)
            result = {"ok": False, "error": f"{e.__class__.__name__}: {e}"}
        if result.get("input_tokens") or result.get("output_tokens"):
            registry.record_usage(self.user["id"], LLMResponse(
                text="", model=ref, input_tokens=result.get("input_tokens", 0), output_tokens=result.get("output_tokens", 0),
                cached_tokens=result.get("cached_tokens", 0)), "selfdev")
        error = result.get("error") or ("" if result.get("ok") else "réponse incomplète")
        deployed = bool(ctx.extra.get("deployed"))
        if not result.get("ok") and not acted and not deployed:
            fallback = registry.resolve("strong") or registry.resolve("main")
            self.save_state(claude="")
            await self.emit("stream_reset", {})
            await self.emit("model", {"model": fallback or "", "reason": f"{ref} indisponible ({error[:160]}), bascule sur {fallback or '—'}"})
            return False
        if result.get("limit"):  # quota atteint en pleine mission : on arrête, on consigne, on recommence sans Claude
            await self.relaunch_without_claude(ref, objective, error, actions, texts, deployed)
            return True
        if result.get("ok"):
            msg = {"role": "assistant", "content": result.get("text") or "Mission terminée.", "model": ref}
        else:  # Claude a déjà agi : pas de reprise automatique par un autre modèle
            msg = {"role": "assistant", "kind": "note", "model": ref, "content": (
                f"⚠️ La mission confiée à Claude s'est arrêtée : {error}.\n"
                + ("Ce qui a été déployé s'active au redémarrage d'Ely. " if deployed else "")
                + "Les modifications non déployées restent dans la copie de travail ; relancez l'auto-amélioration pour reprendre.")}
        await self.publish_message(self.persist(msg))
        db.run("UPDATE runs SET status = ?, error = ?, updated_at = ? WHERE id = ?",
               ("done" if result.get("ok") else "error", None if result.get("ok") else error[:1000], now(), self.run_id))
        if deployed and os.environ.get("ELY_SUPERVISED") == "1":  # la nouvelle version s'active une fois la mission close
            pipeline.restart_soon()
        return True

    async def relaunch_without_claude(self, ref: str, objective: str, error: str, actions: list[dict], texts: list[str],
                                      deployed: bool) -> None:
        """Claude a agi puis son quota est tombé : son travail est consigné dans un fichier markdown, la tâche s'arrête,
        et la mission recommence sur le modèle d'escalade (sinon le principal) avec ce contexte. Rien n'est repris au
        vol : le nouveau modèle repart de la mission, en sachant ce qui est déjà en place."""
        from ..selfdev import pipeline
        from ..selfdev.tools import claude_report, relaunch_objective

        try:
            diff = await pipeline.diff()
        except Exception as e:
            diff = f"(état de la copie de travail illisible : {e})"
        report = claude_report(self.user, objective, ref, error, actions, texts, diff, deployed)
        fallback = registry.resolve("strong") or registry.resolve("main") or "—"
        note = {"role": "assistant", "kind": "note", "model": ref, "content": (
            f"⚠️ Quota de Claude atteint en pleine mission ({error[:200]}). Ce qu'il a fait est consigné dans Fichiers → "
            f"{report}. La mission recommence avec {fallback}, qui en tient compte.")}
        await self.publish_message(self.persist(note))
        db.run("UPDATE runs SET status = 'stopped', error = ?, updated_at = ? WHERE id = ?", (error[:1000], now(), self.run_id))
        await self.emit("model", {"model": fallback, "reason": f"quota de Claude atteint : mission relancée avec {fallback}"})
        text = relaunch_objective(objective, report, actions, diff, deployed)
        task = self.st.task

        async def relaunch() -> None:  # une fois la tâche de Claude close
            if task and task is not asyncio.current_task():
                await asyncio.wait({task})
            if not self.runner.shutting_down:
                await self.runner.submit(self.user, self.conv_id, text, channel="selfdev", kind="relaunch",
                                         state={"without_claude": True})

        asyncio.get_running_loop().create_task(relaunch())
        if deployed and os.environ.get("ELY_SUPERVISED") == "1":
            pipeline.restart_soon()

    async def after_run(self) -> None:
        """Titre de la conversation + apprentissage (en arrière-plan, sans bloquer)."""
        from ..memory.learner import learn_from_run, make_title

        try:
            if (self.conv.get("title") or "") in ("", "Nouvelle conversation"):
                title = await make_title(self.conv_id, self.user["id"])
                if title:
                    db.update("conversations", "id = ?", (self.conv_id,), title=title)
                    await self.emit("title", {"title": title})
        except Exception as e:
            log.info("titre : %s", e)
        if self.state.get("channel") == "schedule":  # tâche planifiée : on prévient l'utilisateur du résultat
            from ..notify import notify

            last = db.one("SELECT data FROM messages WHERE run_id = ? AND role = 'assistant' AND json_extract(data, '$.unverified') "
                          "IS NULL ORDER BY id DESC LIMIT 1", (self.run_id,))
            text = message_text(json.loads(last["data"])) if last else "Tâche terminée."
            await notify(self.user["id"], "Ely · tâche planifiée", text, url=f"/?c={self.conv_id}")  # coupé pour le push seulement
        try:
            await learn_from_run(self.user, self.conv_id, self.run_id)
        except Exception as e:
            log.info("apprentissage : %s", e)


def _claude_tool(name: str) -> tuple[str, str, str]:
    """Nom, libellé et icône d'un outil utilisé par Claude."""
    short = name.removeprefix(f"mcp__{claude_agent.BRIDGE}__")
    if short != name and short in TOOLS:
        return short, TOOLS[short].label, TOOLS[short].icon
    label, icon = CLAUDE_LABELS.get(name, (name, "⚙️"))
    return name, label, icon


def _preview_args(args: dict) -> str:
    parts = []
    for k, v in args.items():
        s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
        if k.lower() in SECRET_ARGS:
            s = "••••"
        parts.append(f"{k}={s[:80]}")
    return ", ".join(parts)[:240]


# ---------------------------------------------------------------------- sous-agents
async def run_subagent(parent: ToolContext, task: str, context: str, idx: int, max_steps: int = 40) -> str:
    async def emit(type_: str, data: dict) -> None:
        if type_ in ("tool_start", "tool_end", "browser_frame"):
            await parent.emit(type_, {**data, "sub": idx})

    ctx = ToolContext(user=parent.user, conversation_id=parent.conversation_id, run_id=parent.run_id, emit=emit,
                      ask=None, depth=1, extra={"browser_key": f"sub-{idx}"})
    tools = tools_for(ctx)
    schemas = [t.schema() for t in tools]
    system = [STABLE + "\n\n# Rôle\nTu es un sous-agent : accomplis ta sous-tâche de façon autonome puis rends un rapport "
                       "factuel, complet et structuré (c'est tout ce que l'agent principal verra).",
              await dynamic_block(parent.user, task)]
    history: list[dict] = [{"role": "user", "content": (f"Contexte : {context}\n\n" if context else "") + f"Ta sous-tâche : {task}"}]
    role = parent.extra.get("role") or "main"  # le modèle d'escalade si la tâche y est passée
    last = ""
    for _ in range(max_steps):
        resp = await registry.chat(role=role, system=system, messages=history, tools=schemas, user_id=parent.user_id, purpose="subagent")
        msg = resp.to_message()
        history.append(msg)
        last = msg["content"] or last
        if not msg.get("tool_calls"):
            if PLACEHOLDER.search(last or ""):
                return (last + "\n\n⚠️ Rapport incomplet : il contient des valeurs laissées en blanc entre crochets (gabarit non rempli). "
                        "Rien de ce qui est entre crochets n'a été constaté : ne le reprends pas, refais la recherche toi-même avec tes outils.")
            return last or "(rapport vide)"
        for tc in msg["tool_calls"]:
            t = TOOLS.get(tc["name"])
            await emit("tool_start", {"id": tc["id"], "name": tc["name"], "label": t.label if t else tc["name"],
                                      "icon": t.icon if t else "⚙️", "args": _preview_args(tc.get("arguments", {}))})
        results = await asyncio.gather(*(execute(ctx, tc["name"], tc.get("arguments") or {}) for tc in msg["tool_calls"]))
        for tc, res in zip(msg["tool_calls"], results):
            await emit("tool_end", {"id": tc["id"], "name": tc["name"], "ok": not res.is_error, "preview": res.content[:200]})
            m = {"role": "tool", "tool_call_id": tc["id"], "name": tc["name"], "content": res.content, "is_error": res.is_error}
            if res.images:
                m["images"] = res.images
            history.append(m)
        elide(history, keep_last=6, keep=keep_elided(ctx.workspace))
    # tâche 410 : le sous-agent Outlook a épuisé ses étapes sans jamais écrire de texte, 5 min 30 pour un rapport vide ;
    # il rend donc ce qu'il a constaté, comme l'agent principal à sa propre limite
    history.append({"role": "user", "kind": "control", "content": "[Limite d'étapes atteinte] N'appelle plus d'outil. Rends "
                    "maintenant ton rapport avec ce que tu as réellement constaté, et dis clairement ce qui n'a pas pu être fait."})
    try:
        resp = await registry.chat(role=role, system=system, messages=history, tools=schemas, user_id=parent.user_id, purpose="subagent")
        last = resp.to_message()["content"] or last
    except LLMError as e:
        log.info("rapport final du sous-agent : %s", e)
    return f"(limite d'étapes atteinte, rapport partiel) {last}"
