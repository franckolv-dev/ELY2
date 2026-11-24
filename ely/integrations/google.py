"""Google : OAuth + Gmail, Agenda, Contacts (API REST directes, sans SDK)."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import time
from collections import OrderedDict
from email.message import EmailMessage
from contextlib import nullcontext
from urllib.parse import urlencode
from weakref import WeakKeyDictionary, WeakValueDictionary

import httpx

from ..config import settings
from . import get, put, sign_state

SCOPES = [
    "openid", "email", "profile",
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/calendar",
    "https://www.googleapis.com/auth/contacts",
]


def enabled() -> bool:
    return bool(settings.google_client_id and settings.google_client_secret)


def redirect_uri(base: str) -> str:
    return f"{settings.external_url(base)}/api/integrations/google/callback"


def auth_url(user_id: int, base: str) -> str:
    return "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode({
        "client_id": settings.google_client_id, "redirect_uri": redirect_uri(base), "response_type": "code",
        "scope": " ".join(SCOPES), "access_type": "offline", "prompt": "consent", "state": sign_state(user_id, "google"),
    })


async def exchange_code(user_id: int, code: str, base: str) -> dict:
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.post("https://oauth2.googleapis.com/token", data={
            "code": code, "client_id": settings.google_client_id, "client_secret": settings.google_client_secret,
            "redirect_uri": redirect_uri(base), "grant_type": "authorization_code"})
        r.raise_for_status()
        tok = r.json()
        info = (await c.get("https://openidconnect.googleapis.com/v1/userinfo",
                            headers={"Authorization": f"Bearer {tok['access_token']}"})).json()
    data = {"access_token": tok["access_token"], "refresh_token": tok.get("refresh_token", ""),
            "expires_at": time.time() + int(tok.get("expires_in", 3600)) - 60, "email": info.get("email", ""),
            "name": info.get("name", "")}
    put(user_id, "google", data)
    return data


# Un renouvellement à la fois par compte et boucle ; les verrous inactifs
# disparaissent. Le cache négatif est borné, bref et ne contient aucun jeton brut.
_token_locks: WeakKeyDictionary = WeakKeyDictionary()
_token_failures: OrderedDict = OrderedDict()
TOKEN_FAILURE_TTL = 60
TOKEN_FAILURE_LIMIT = 256
RECONNECT = ("Reconnexion Google nécessaire (invalid_grant) : jeton expiré ou révoqué. Seule la personne peut "
             "reconnecter son compte (Réglages → Connexions → Google) ; aucun mot de passe ne remplace cette "
             "reconnexion, ne le demande pas. Les outils Google restent indisponibles d'ici là : ne les réessaie pas, "
             "fais le reste de la tâche et signale ce blocage.")


def _token_lock(user_id: int) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    users = _token_locks.get(loop)
    if users is None:
        users = WeakValueDictionary()
        _token_locks[loop] = users
    lock = users.get(user_id)
    if lock is None:
        lock = asyncio.Lock()
        users[user_id] = lock
    return lock


def _token_fingerprint(data: dict) -> bytes:
    # Inclure toute la connexion : une reconnexion, même avec le même refresh
    # token, invalide immédiatement l'échec précédent. La marque « à reconnecter » n'en fait pas partie.
    return hashlib.sha256(repr(sorted((k, v) for k, v in data.items() if k != "reconnect_required")).encode()).digest()


async def _token(user_id: int) -> str:
    async with _token_lock(user_id):
        # Relire après l'attente : un autre appel a pu renouveler la connexion.
        for _ in range(3):
            data = get(user_id, "google")
            if not data:
                _token_failures.pop(user_id, None)
                raise RuntimeError("Compte Google non connecté (Réglages → Connexions)")
            if data["expires_at"] > time.time():
                _token_failures.pop(user_id, None)
                return data["access_token"]
            fingerprint = _token_fingerprint(data)
            failure = _token_failures.get(user_id)
            if failure and failure[0] == fingerprint and failure[1] > time.monotonic():
                raise RuntimeError(RECONNECT)
            _token_failures.pop(user_id, None)
            async with httpx.AsyncClient(timeout=20) as c:
                r = await c.post("https://oauth2.googleapis.com/token", data={
                    "client_id": settings.google_client_id, "client_secret": settings.google_client_secret,
                    "refresh_token": data["refresh_token"], "grant_type": "refresh_token"})
            # Ne jamais écraser une reconnexion/déconnexion survenue pendant HTTP.
            if get(user_id, "google") != data:
                continue
            if r.status_code >= 400:
                try:
                    error = r.json().get("error")
                except (ValueError, AttributeError):
                    error = None
                if r.status_code in (400, 401) and error == "invalid_grant":
                    _token_failures[user_id] = (fingerprint, time.monotonic() + TOKEN_FAILURE_TTL)
                    while len(_token_failures) > TOKEN_FAILURE_LIMIT:
                        _token_failures.popitem(last=False)
                    # affiché dans Réglages → Connexions : sinon la personne voit « Connecté » et ignore le blocage
                    if not data.get("reconnect_required"):
                        put(user_id, "google", {**data, "reconnect_required": True})
                    raise RuntimeError(RECONNECT)
                # Une panne réseau/serveur ou de configuration n'est pas la preuve
                # d'un jeton révoqué ; elle reste réessayable, sans cache négatif.
                raise RuntimeError(f"Échec du renouvellement Google OAuth (HTTP {r.status_code}) ; "
                                   "reconnexion utilisateur non établie.")
            tok = r.json()
            data.pop("reconnect_required", None)
            data.update(access_token=tok["access_token"], expires_at=time.time() + int(tok.get("expires_in", 3600)) - 60)
            if tok.get("refresh_token"):
                data["refresh_token"] = tok["refresh_token"]
            put(user_id, "google", data)
            return data["access_token"]
        raise RuntimeError("Connexion Google modifiée pendant le renouvellement ; réessayer.")


async def api(user_id: int, method: str, url: str, **kw) -> dict:
    # Un seul budget Gmail partagé par toutes les tâches de cet utilisateur,
    # lectures ET écritures. Contacts et Agenda gardent leur propre débit.
    gate = _gmail_limiter(user_id) if url == GMAIL or url.startswith(GMAIL + "/") else nullcontext()
    async with gate:
        token = await _token(user_id)
        for attempt in range(3):  # reprises 429 bornées, sans changer les erreurs métier
            async with httpx.AsyncClient(timeout=40) as c:
                r = await c.request(method, url, headers={"Authorization": f"Bearer {token}"}, **kw)
            if r.status_code != 429 or attempt == 2:
                break
            await asyncio.sleep(1 + 2 * attempt)
        if r.status_code >= 400:
            raise RuntimeError(f"Google API {r.status_code} : {r.text[:400]}")
        return r.json() if r.content else {}


# ---------------------------------------------------------------------- Gmail
GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me"
GMAIL_PARALLEL = 5  # budget partagé dans le processus, par utilisateur et boucle asyncio
# Références faibles : les sémaphores inactifs et les anciennes boucles de tests
# ne restent pas retenus. Les appels actifs/en attente gardent leur gate en vie.
_gmail_limits: WeakKeyDictionary = WeakKeyDictionary()


def _gmail_limiter(user_id: int) -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    users = _gmail_limits.get(loop)
    if users is None:
        users = WeakValueDictionary()
        _gmail_limits[loop] = users
    gate = users.get(user_id)
    if gate is None:
        gate = asyncio.Semaphore(GMAIL_PARALLEL)
        users[user_id] = gate
    return gate


def _header(msg: dict, name: str) -> str:
    for h in msg.get("payload", {}).get("headers", []):
        if h["name"].lower() == name.lower():
            return h["value"]
    return ""


def _body(part: dict) -> tuple[str, str]:
    """Renvoie (texte, html) d'une partie MIME Gmail, récursivement."""
    mime = part.get("mimeType", "")
    data = part.get("body", {}).get("data")
    if data and mime == "text/plain":
        return base64.urlsafe_b64decode(data + "==").decode(errors="replace"), ""
    if data and mime == "text/html":
        return "", base64.urlsafe_b64decode(data + "==").decode(errors="replace")
    text, html = "", ""
    for p in part.get("parts", []) or []:
        t, h = _body(p)
        text, html = text or t, html or h
    return text, html


async def gmail_search(user_id: int, query: str, limit: int) -> list[dict]:
    """Compatibilité pour les appelants attendant uniquement une liste."""
    return (await gmail_search_page(user_id, query, limit))["messages"]


async def gmail_search_page(user_id: int, query: str, limit: int, page_token: str = "") -> dict:
    params = {"q": query, "maxResults": limit}
    if page_token:
        params["pageToken"] = page_token
    res = await api(user_id, "GET", f"{GMAIL}/messages", params=params)
    ids = [m["id"] for m in res.get("messages", [])]
    slots = asyncio.Semaphore(GMAIL_PARALLEL)

    async def meta(mid):
        async with slots:
            m = await api(user_id, "GET", f"{GMAIL}/messages/{mid}", params={
                "format": "metadata", "metadataHeaders": ["From", "To", "Subject", "Date"]})
        return {"id": mid, "from": _header(m, "From"), "to": _header(m, "To"), "subject": _header(m, "Subject"),
                "date": _header(m, "Date"), "snippet": m.get("snippet", ""), "unread": "UNREAD" in m.get("labelIds", []),
                "label_ids": m.get("labelIds", [])}

    messages = list(await asyncio.gather(*(meta(i) for i in ids)))
    # Emplacement et libellés visibles : l'agent affirmait des factures « libellées Factures et hors de la boîte de
    # réception » qui y étaient encore, et le contrôleur ne pouvait pas trancher (tâche 425, six refus)
    names = {}
    if any(lid.startswith("Label_") for m in messages for lid in m["label_ids"]):
        names = {x["id"]: x["name"] for x in (await api(user_id, "GET", f"{GMAIL}/labels")).get("labels", [])
                 if x["id"].startswith("Label_")}
    for m in messages:
        lids = m.pop("label_ids")
        place = next((name for lid, name in PLACES if lid in lids), "archivé")
        m["labels"] = [place] + [names[lid] for lid in lids if lid in names]
    return {"messages": messages, "next_page_token": res.get("nextPageToken", "")}


PLACES = [("TRASH", "corbeille"), ("SPAM", "spam"), ("INBOX", "boîte de réception"), ("DRAFT", "brouillon"), ("SENT", "envoyé")]


async def gmail_read(user_id: int, mid: str) -> dict:
    m = await api(user_id, "GET", f"{GMAIL}/messages/{mid}", params={"format": "full"})
    text, html = _body(m.get("payload", {}))
    if not text and html:
        from .mail import html_text

        text = html_text(html)
    atts = []

    def walk(p):
        if p.get("filename"):
            atts.append(p["filename"])
        for q in p.get("parts", []) or []:
            walk(q)

    walk(m.get("payload", {}))
    return {"id": mid, "thread_id": m.get("threadId"), "from": _header(m, "From"), "to": _header(m, "To"),
            "cc": _header(m, "Cc"), "subject": _header(m, "Subject"), "date": _header(m, "Date"),
            "message_id": _header(m, "Message-ID"), "body": text.strip(), "attachments": atts}


async def gmail_send(user_id: int, msg: EmailMessage, draft: bool = False, thread_id: str | None = None) -> dict:
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    body: dict = {"raw": raw}
    if thread_id:
        body["threadId"] = thread_id
    if draft:
        return await api(user_id, "POST", f"{GMAIL}/drafts", json={"message": body})
    return await api(user_id, "POST", f"{GMAIL}/messages/send", json=body)


async def gmail_manage(user_id: int, ids: list[str], action: str, label: str = "") -> None:
    if action == "trash":
        slots = asyncio.Semaphore(GMAIL_PARALLEL)

        async def one(mid):
            async with slots:
                await api(user_id, "POST", f"{GMAIL}/messages/{mid}/trash")

        await asyncio.gather(*(one(i) for i in ids))
        return
    add, remove = {"archive": ([], ["INBOX"]), "read": ([], ["UNREAD"]), "unread": (["UNREAD"], [])}.get(action, ([], []))
    if action == "label":
        labels = (await api(user_id, "GET", f"{GMAIL}/labels")).get("labels", [])
        lid = next((x["id"] for x in labels if x["name"].lower() == label.lower()), None)
        if not lid:
            lid = (await api(user_id, "POST", f"{GMAIL}/labels", json={"name": label}))["id"]
        # déplacer, c'est aussi sortir du spam ; vers INBOX, Gmail refusait d'ajouter et retirer le même libellé
        add, remove = [lid], ["SPAM"] if lid == "INBOX" else ["INBOX", "SPAM"]
    await api(user_id, "POST", f"{GMAIL}/messages/batchModify", json={"ids": ids, "addLabelIds": add, "removeLabelIds": remove})


async def gmail_correspondents(user_id: int, ids: list[str]) -> dict[str, str]:
    """{id: adresse} des messages envoyés par le compte lui-même ou par quelqu'un à qui il a déjà écrit."""
    from email.utils import parseaddr

    own = (get(user_id, "google") or {}).get("email", "").lower()
    slots = asyncio.Semaphore(GMAIL_PARALLEL)

    async def sender(mid):
        async with slots:
            m = await api(user_id, "GET", f"{GMAIL}/messages/{mid}", params={"format": "metadata", "metadataHeaders": ["From"]})
        return mid, parseaddr(_header(m, "From"))[1].lower()

    senders = dict(await asyncio.gather(*(sender(i) for i in ids)))

    async def written_to(addr):
        async with slots:
            res = await api(user_id, "GET", f"{GMAIL}/messages", params={"q": f"from:me to:{addr}", "maxResults": 1})
        return addr, bool(res.get("messages"))

    addrs = {a for a in senders.values() if a and a != own}
    known = dict(await asyncio.gather(*(written_to(a) for a in addrs)))
    return {mid: a for mid, a in senders.items() if a and (a == own or known.get(a))}


# ---------------------------------------------------------------------- Agenda
CAL = "https://www.googleapis.com/calendar/v3/calendars/primary/events"


def _when(v: str, all_day: bool, tz: str) -> dict:
    return {"date": v[:10]} if all_day else {"dateTime": v if len(v) > 16 else v + ":00", "timeZone": tz}


CAL_MAX = 1000  # au-delà, la période demandée est trop large pour être utile en une fois


async def cal_list(user_id: int, start: str, end: str, query: str | None) -> list[dict]:
    """Événements de la période, toutes pages comprises (CAL_MAX au plus)."""
    params = {"timeMin": start, "timeMax": end, "singleEvents": "true", "orderBy": "startTime", "maxResults": 250}
    if query:
        params["q"] = query
    items: list[dict] = []
    while len(items) < CAL_MAX:
        res = await api(user_id, "GET", CAL, params=params)
        items += res.get("items", [])
        if not res.get("nextPageToken"):
            break
        params["pageToken"] = res["nextPageToken"]
    out = []
    for e in items[:CAL_MAX]:
        out.append({"id": e["id"], "title": e.get("summary", "(sans titre)"),
                    "start": e["start"].get("dateTime") or e["start"].get("date"),
                    "end": e["end"].get("dateTime") or e["end"].get("date"), "location": e.get("location", ""),
                    "description": (e.get("description") or "")[:300],
                    "attendees": [a.get("email") for a in e.get("attendees", [])]})
    return out


async def cal_add(user_id: int, ev: dict, tz: str) -> dict:
    body = {"summary": ev["title"], "start": _when(ev["start"], ev.get("all_day", False), tz),
            "end": _when(ev["end"], ev.get("all_day", False), tz)}
    if ev.get("location"):
        body["location"] = ev["location"]
    if ev.get("description"):
        body["description"] = ev["description"]
    if ev.get("attendees"):
        body["attendees"] = [{"email": a} for a in ev["attendees"]]
    if ev.get("reminder_minutes") is not None:
        body["reminders"] = {"useDefault": False, "overrides": [{"method": "popup", "minutes": int(ev["reminder_minutes"])}]}
    return await api(user_id, "POST", CAL, json=body, params={"sendUpdates": "all" if ev.get("attendees") else "none"})


async def cal_update(user_id: int, eid: str, fields: dict, tz: str) -> dict:
    body: dict = {}
    if "title" in fields:
        body["summary"] = fields["title"]
    for k in ("location", "description"):
        if k in fields:
            body[k] = fields[k]
    if "start" in fields:
        body["start"] = _when(fields["start"], fields.get("all_day", False), tz)
    if "end" in fields:
        body["end"] = _when(fields["end"], fields.get("all_day", False), tz)
    return await api(user_id, "PATCH", f"{CAL}/{eid}", json=body)


async def cal_delete(user_id: int, eid: str) -> None:
    await api(user_id, "DELETE", f"{CAL}/{eid}")


# ---------------------------------------------------------------------- Contacts
PEOPLE = "https://people.googleapis.com/v1"
FIELDS = "names,emailAddresses,phoneNumbers,organizations,addresses,birthdays,biographies"


def _person(p: dict) -> dict:
    first = lambda k, f: (p.get(k) or [{}])[0].get(f, "")  # noqa: E731
    b = (p.get("birthdays") or [{}])[0].get("date", {})
    return {"id": p["resourceName"], "name": first("names", "displayName"), "email": first("emailAddresses", "value"),
            "phone": first("phoneNumbers", "value"), "company": first("organizations", "name"),
            "address": first("addresses", "formattedValue"),
            "birthday": f"{b.get('year', '????')}-{b.get('month', 0):02d}-{b.get('day', 0):02d}" if b else "",
            "notes": first("biographies", "value")}


async def contacts_search(user_id: int, query: str) -> list[dict]:
    await api(user_id, "GET", f"{PEOPLE}/people:searchContacts", params={"query": "", "readMask": FIELDS})  # préchauffage
    res = await api(user_id, "GET", f"{PEOPLE}/people:searchContacts", params={"query": query, "readMask": FIELDS, "pageSize": 20})
    return [_person(r["person"]) for r in res.get("results", [])]


def _person_body(c: dict) -> dict:
    body: dict = {}
    if c.get("name"):
        parts = c["name"].split(" ", 1)
        body["names"] = [{"givenName": parts[0], "familyName": parts[1] if len(parts) > 1 else ""}]
    if c.get("email"):
        body["emailAddresses"] = [{"value": c["email"]}]
    if c.get("phone"):
        body["phoneNumbers"] = [{"value": c["phone"]}]
    if c.get("company"):
        body["organizations"] = [{"name": c["company"]}]
    if c.get("address"):
        body["addresses"] = [{"formattedValue": c["address"]}]
    if c.get("notes"):
        body["biographies"] = [{"value": c["notes"]}]
    if c.get("birthday") and len(c["birthday"]) >= 10:
        y, m, d = c["birthday"][:10].split("-")
        date = {"month": int(m), "day": int(d)}
        if y.isdigit():
            date["year"] = int(y)
        body["birthdays"] = [{"date": date}]
    return body


async def contacts_create(user_id: int, c: dict) -> dict:
    return _person(await api(user_id, "POST", f"{PEOPLE}/people:createContact", json=_person_body(c),
                             params={"personFields": FIELDS}))


async def contacts_update(user_id: int, resource: str, c: dict) -> dict:
    cur = await api(user_id, "GET", f"{PEOPLE}/{resource}", params={"personFields": FIELDS})
    body = _person_body(c)
    body["etag"] = cur["etag"]
    fields = ",".join(k for k in body if k != "etag")
    return _person(await api(user_id, "PATCH", f"{PEOPLE}/{resource}:updateContact",
                             params={"updatePersonFields": fields, "personFields": FIELDS}, json=body))
