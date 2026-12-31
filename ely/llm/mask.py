"""Masquage réversible des identifiants directs (e-mails, téléphones, IBAN, cartes, numéro de sécurité sociale) dans ce qui
part vers un modèle distant. Le modèle reçoit un alias stable, sa réponse et ses appels d'outils retrouvent la vraie valeur.

C'est une pseudonymisation, pas une anonymisation : noms, contenus et images partent tels quels. Les noms sont laissés
exprès : les deviner (ancienne version : Presidio, GLiNER) coûtait du temps et abîmait les réponses.
Un modèle local reçoit tout en clair. Éteint par défaut : ELY_MASK_IDENTIFIERS=true dans .env.
"""
from __future__ import annotations

import re
from typing import Any

from ..config import settings
from ..db import db

FAKE_DOMAIN = "masque.invalid"  # un alias d'adresse garde la forme d'une adresse : les outils et le modèle s'y retrouvent
FOUND = re.compile(
    r"(?P<mail>(?<![\w.+-])[\w.+-]+@[\w-]+(?:\.[\w-]+)+)"
    r"|(?P<iban>\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){3,7}(?: ?[A-Z0-9]{1,3})?\b)"
    r"|(?P<nir>(?<![\w.])[12] ?\d{2} ?(?:0[1-9]|1[0-2]) ?(?:\d{2}|2[AB]) ?\d{3} ?\d{3} ?\d{2}(?!\w))"
    r"|(?P<carte>(?<![\w.])\d{4}(?P<sep>[ -]?)\d{4}(?P=sep)\d{4}(?P=sep)\d{4}(?!\w))"
    r"|(?P<tel>(?<![\w.])(?:(?:\+|00)33 ?(?:\(0\) ?)?[1-9]|0[1-9])(?:[ .-]?\d{2}){4}(?!\w)|(?<![\w.])\+(?:32|41|352|44|49|34|39|1)(?:[ .-]?\d){8,11}(?!\w))")
ALIAS = re.compile(rf"contact(\d+)@{re.escape(FAKE_DOMAIN)}|\[(IBAN|NIR|CARTE|TEL)_(\d+)\]", re.I)
HOLD = 48  # caractères retenus pendant l'écriture : un alias peut arriver coupé en deux


def active(provider: str) -> bool:
    from .registry import LOCAL

    return settings.mask_identifiers and provider not in LOCAL


def _luhn(digits: str) -> bool:
    total = 0
    for i, d in enumerate(reversed(digits)):
        n = int(d) * (2 if i % 2 else 1)
        total += n - 9 if n > 9 else n
    return total % 10 == 0


def _alias(user_id: int, kind: str, value: str) -> str:
    """Toujours le même alias pour une valeur : le préfixe du prompt reste en cache d'un appel à l'autre."""
    n = db.val("SELECT n FROM mask_aliases WHERE user_id = ? AND value = ?", (user_id, value))
    if n is None:
        n = (db.val("SELECT MAX(n) FROM mask_aliases WHERE user_id = ?", (user_id,)) or 0) + 1
        db.insert("mask_aliases", user_id=user_id, n=n, value=value)
    return f"contact{n}@{FAKE_DOMAIN}" if kind == "mail" else f"[{kind.upper()}_{n}]"


def _walk(v: Any, fn) -> Any:
    if isinstance(v, str):
        return fn(v)
    if isinstance(v, list):
        return [_walk(x, fn) for x in v]
    return {k: _walk(x, fn) for k, x in v.items()} if isinstance(v, dict) else v


def mask(v: Any, user_id: int) -> Any:
    def one(m: re.Match) -> str:
        kind, value = m.lastgroup, m.group(0)
        if kind == "carte" and not _luhn(re.sub(r"\D", "", value)) or value.lower().endswith("@" + FAKE_DOMAIN):
            return value
        return _alias(user_id, kind, value)

    return _walk(v, lambda s: FOUND.sub(one, s))


def unmask(v: Any, user_id: int) -> Any:
    def one(m: re.Match) -> str:
        value = db.val("SELECT value FROM mask_aliases WHERE user_id = ? AND n = ?", (user_id, int(m.group(1) or m.group(3))))
        return value if value is not None else m.group(0)

    return _walk(v, lambda s: ALIAS.sub(one, s))


def mask_messages(messages: list[dict], user_id: int) -> list[dict]:
    out = []
    for m in messages:  # images et réflexion signée par le fournisseur repartent telles quelles
        m = dict(m)
        c = m.get("content")
        m["content"] = [p if p.get("type") == "image" else mask(p, user_id) for p in c] if isinstance(c, list) else mask(c, user_id)
        if m.get("tool_calls"):
            m["tool_calls"] = [{**tc, "arguments": mask(tc.get("arguments", {}), user_id)} for tc in m["tool_calls"]]
        out.append(m)
    return out


class Unmasker:
    """Texte reçu au fil de l'eau : retient la fin tant qu'elle peut être le début d'un alias."""

    def __init__(self, on_delta, user_id: int) -> None:
        self.on_delta, self.user_id, self.buffer = on_delta, user_id, {}

    async def __call__(self, kind: str, text) -> None:
        if not isinstance(text, str):
            return await self.on_delta(kind, text)
        text = self.buffer.pop(kind, "") + text
        cut = max(text.rfind(" "), text.rfind("\n")) + 1
        start = text.rfind("[")
        if start >= 0 and "]" not in text[start:]:
            cut = min(cut, start)
        cut = max(cut, len(text) - HOLD)
        if text[cut:]:
            self.buffer[kind] = text[cut:]
        if text[:cut]:
            await self.on_delta(kind, unmask(text[:cut], self.user_id))

    async def flush(self) -> None:
        for kind, text in list(self.buffer.items()):
            await self.on_delta(kind, unmask(text, self.user_id))
        self.buffer.clear()
