"""Chiffrement des secrets gardés en base : mots de passe du coffre, jetons et mots de passe des connexions.

La clé dérive de la clé secrète d'Ely (data/secret.key ou ELY_SECRET_KEY) : une copie de la base seule ne livre
aucun secret. Une valeur sans préfixe est une ancienne valeur en clair, lue telle quelle puis chiffrée au démarrage.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
from html import escape
from urllib.parse import quote, quote_plus, urlsplit

from cryptography.fernet import Fernet, InvalidToken

from .config import settings
from .db import db

log = logging.getLogger("ely.vault")

PREFIX = "ely1:"

# Le modèle ne voit jamais un mot de passe du coffre : il reçoit ce jeton, que seul le navigateur remplace.
TOKEN = re.compile(r"\[coffre:([^\]]+)\]")


def placeholder(service: str) -> str:
    return f"[coffre:{service}]"


def _site(url: str) -> str:
    host = (urlsplit(url if "://" in url else f"https://{url}").hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def fill(user_id: int, text: str, page_url: str, secret_field: bool) -> str:
    """Remplace chaque jeton [coffre:service] par le mot de passe, seulement dans un champ de mot de passe d'une page
    HTTPS du site enregistré pour ce service. Sinon ValueError : une page piégée ne reçoit rien."""
    def secret(m: re.Match) -> str:
        service = m.group(1).strip()
        row = db.one("SELECT url, password FROM credentials WHERE user_id = ? AND lower(service) = lower(?)",
                     (user_id, service))
        if not row or not row["password"]:
            raise ValueError(f"aucun mot de passe '{service}' dans le coffre")
        site = _site(row["url"] or "")
        if not site:
            raise ValueError(f"aucune adresse enregistrée pour '{service}' : l'ajouter dans Réglages, Identifiants")
        if not secret_field:
            raise ValueError("un mot de passe ne se saisit que dans un champ de mot de passe")
        page = urlsplit(page_url or "")
        host = _site(page_url or "")
        same_site = host == site or host.endswith("." + site)
        # Outlook professionnel délègue sa connexion à Microsoft Entra ID. Autoriser
        # uniquement ce fournisseur officiel pour l'entrée Outlook mail officielle :
        # jamais un autre service, un domaine imité ou une URL de coffre arbitraire.
        microsoft_sso = (
            service.casefold() == "outlook mail"
            and site == "outlook.office.com"
            and urlsplit(row["url"] or "").scheme == "https"
            and host == "login.microsoftonline.com"
            and page.port in (None, 443)
        )
        if page.scheme != "https" or not (same_site or microsoft_sso):
            raise ValueError(f"la page {page.hostname or page_url} n'est pas le site enregistré pour '{service}' ({site})")
        return unseal(row["password"])
    return TOKEN.sub(secret, text)


def _fernet() -> Fernet:
    key = hashlib.sha256(b"ely-vault:" + settings.secret_key.encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def seal(text: str) -> str:
    if not text or text.startswith(PREFIX):
        return text
    return PREFIX + _fernet().encrypt(text.encode()).decode()


def unseal(text: str) -> str:
    """Valeur en clair ; vide si elle a été chiffrée avec une autre clé secrète (à ressaisir)."""
    if not text or not text.startswith(PREFIX):
        return text or ""
    try:
        return _fernet().decrypt(text[len(PREFIX):].encode()).decode()
    except InvalidToken:
        log.warning("secret illisible : la clé secrète d'Ely a changé depuis son enregistrement")
        return ""


def passwords(user_id: int) -> set[str]:
    """Mots de passe du coffre de la personne, pour les masquer (journaux, résultats d'outils, envois aux modèles)."""
    rows = db.all("SELECT password FROM credentials WHERE user_id = ? AND password != ''", (user_id,))
    return {p for p in (unseal(r["password"]) for r in rows) if len(p) >= 4}


def hide(text: str, hidden: set[str] | frozenset) -> str:
    """Masque les mots de passe, aussi sous la forme qu'ils prennent dans du JSON, une adresse ou une page HTML."""
    for secret in sorted(hidden, key=len, reverse=True):
        for form in {secret, json.dumps(secret, ensure_ascii=False)[1:-1], json.dumps(secret)[1:-1],
                     quote(secret, safe=""), quote_plus(secret), escape(secret)}:
            text = text.replace(form, "••••")
    return text


def hide_messages(messages: list[dict], hidden: set[str], keep_user: bool) -> list[dict]:
    """Copie des messages sans mot de passe du coffre. `keep_user` : ce que la personne écrit elle-même reste lisible,
    sinon elle ne pourrait plus enregistrer le même mot de passe pour un autre service."""
    def clean(v):
        if isinstance(v, str):
            return hide(v, hidden)
        if isinstance(v, list):
            return [clean(x) for x in v]
        return {k: clean(x) for k, x in v.items()} if isinstance(v, dict) else v

    out = []
    for m in messages if hidden else []:
        if not (keep_user and m["role"] == "user" and not m.get("kind")):
            m = dict(m)  # images et réflexion signée par le fournisseur repartent telles quelles
            c = m.get("content")
            m["content"] = [p if p.get("type") == "image" else clean(p) for p in c] if isinstance(c, list) else clean(c)
            if m.get("tool_calls"):
                m["tool_calls"] = [{**tc, "arguments": clean(tc.get("arguments", {}))} for tc in m["tool_calls"]]
        out.append(m)
    return out if hidden else messages


def clear_provider(provider: str) -> bool:
    """Telegram reste en clair : il est retrouvé par son numéro de discussion (json_extract), sans secret."""
    return provider.startswith("telegram")


def migrate() -> int:
    """Chiffre les secrets encore en clair (bases antérieures) ; renvoie le nombre de valeurs chiffrées."""
    n = 0
    for r in db.all("SELECT id, password FROM credentials WHERE password != '' AND password NOT LIKE ?", (PREFIX + "%",)):
        n += db.run("UPDATE credentials SET password = ? WHERE id = ?", (seal(r["password"]), r["id"]))
    for r in db.all("SELECT user_id, provider, data FROM integrations WHERE data NOT LIKE ?", (PREFIX + "%",)):
        if not clear_provider(r["provider"]):
            n += db.run("UPDATE integrations SET data = ? WHERE user_id = ? AND provider = ?",
                        (seal(r["data"]), r["user_id"], r["provider"]))
    return n
