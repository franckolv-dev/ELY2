"""Gmail : une recherche large ne se fait pas refuser par Google pour trop de requêtes simultanées."""
from __future__ import annotations

import asyncio
import time

import httpx

from ely.integrations import google, put


def fake_gmail(monkeypatch, handler):
    real = httpx.AsyncClient
    monkeypatch.setattr(google.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))


async def test_wide_gmail_search_is_not_refused(user, monkeypatch):
    put(user["id"], "google", {"access_token": "jeton", "refresh_token": "", "expires_at": time.time() + 3600})
    state = {"live": 0}

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/messages"):
            return httpx.Response(200, json={"messages": [{"id": f"m{i}"} for i in range(100)]})
        state["live"] += 1
        try:
            await asyncio.sleep(0.01)
            if state["live"] > 10:  # comme Gmail : « Too many concurrent requests for user »
                return httpx.Response(429, json={"error": {"code": 429, "message": "Too many concurrent requests for user."}})
            return httpx.Response(200, json={"snippet": "x", "labelIds": [], "payload": {"headers": [
                {"name": "Subject", "value": request.url.path.rsplit("/", 1)[-1]}]}})
        finally:
            state["live"] -= 1

    fake_gmail(monkeypatch, handler)
    found = await google.gmail_search(user["id"], "in:anywhere newer_than:60d", 100)
    assert len(found) == 100 and all(m["subject"] == m["id"] for m in found)


async def test_email_read_drops_newsletter_css_and_invisible_padding(user, monkeypatch):
    """Une newsletter HTML arrive lisible : ni feuille de style, ni remplissage invisible, ni centaines de lignes vides."""
    import base64

    from conftest import new_conversation

    from ely.tools import ToolContext, execute

    async def _noop(*a, **k):
        pass

    put(user["id"], "google", {"access_token": "jeton", "refresh_token": "", "expires_at": time.time() + 3600})
    html = ("<html><head><style>.book-item { width: 48% !important; }</style></head><body>"
            "<div>Les sorties de la semaine͏ ‌ ͏ ‌ ­</div>" + "<div>\n  \n</div>" * 200 +
            "<p>Divided Fates, Tome 1</p><script>track()</script></body></html>")
    data = base64.urlsafe_b64encode(html.encode()).decode()

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"id": "n1", "payload": {"mimeType": "text/html", "body": {"data": data},
                                                                  "headers": [{"name": "Subject", "value": "Booknode"}]}})

    fake_gmail(monkeypatch, handler)
    ctx = ToolContext(user=user, conversation_id=new_conversation(user), run_id=0, emit=_noop)
    r = await execute(ctx, "email_read", {"id": "n1"})
    assert not r.is_error, r.content
    body = r.content.split("Objet : Booknode\n\n", 1)[1]
    assert body.startswith("Les sorties de la semaine\n") and "Divided Fates, Tome 1" in body and "\n\n\n" not in body
    assert "important" not in r.content and "track()" not in r.content and "͏" not in r.content


async def test_email_manage_trashes_and_files_invoices_in_gmail(user, monkeypatch):
    """La routine de midi trie la boîte par l'API : corbeille, et factures classées sous un libellé (créé s'il manque)."""
    import json

    from conftest import new_conversation

    from ely.tools import ToolContext, execute

    async def _noop(*a, **k):
        pass

    put(user["id"], "google", {"access_token": "jeton", "refresh_token": "", "expires_at": time.time() + 3600})
    seen: list[tuple] = []
    labels = [{"id": "INBOX", "name": "INBOX"}, {"id": "Label_7", "name": "Factures"}]

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        seen.append((request.method, request.url.path.split("/users/me")[-1], body))
        if request.url.path.endswith("/labels") and request.method == "GET":
            return httpx.Response(200, json={"labels": labels})
        if request.url.path.endswith("/labels"):
            return httpx.Response(200, json={"id": "Label_9", "name": body["name"]})
        return httpx.Response(200, json={} if request.url.path.endswith("batchModify") else {"id": "x"})

    fake_gmail(monkeypatch, handler)
    ctx = ToolContext(user=user, conversation_id=new_conversation(user), run_id=0, emit=_noop)

    r = await execute(ctx, "email_manage", {"ids": ["a1", "a2"], "action": "trash"})
    assert not r.is_error and "2 e-mail(s)" in r.content
    assert sorted(p for m, p, b in seen if m == "POST") == ["/messages/a1/trash", "/messages/a2/trash"]

    seen.clear()
    r = await execute(ctx, "email_manage", {"ids": ["f1"], "action": "label", "label": "factures"})
    assert not r.is_error, r.content
    assert seen[-1] == ("POST", "/messages/batchModify", {"ids": ["f1"], "addLabelIds": ["Label_7"], "removeLabelIds": ["INBOX", "SPAM"]})

    seen.clear()
    r = await execute(ctx, "email_manage", {"ids": ["f2"], "action": "label", "label": "Factures/2026"})
    assert ("POST", "/labels", {"name": "Factures/2026"}) in seen
    assert seen[-1][2]["addLabelIds"] == ["Label_9"]

    r = await execute(ctx, "email_manage", {"ids": ["f3"], "action": "label"})
    assert r.is_error


async def test_spam_false_positives_go_back_to_inbox(user, monkeypatch):
    """Tâche 422 : folder=SPAM cherchait hors du spam, et label=INBOX échouait (« Cannot both add and remove the same label »)."""
    import json

    from conftest import new_conversation

    from ely.tools import ToolContext, execute

    async def _noop(*a, **k):
        pass

    put(user["id"], "google", {"access_token": "jeton", "refresh_token": "", "expires_at": time.time() + 3600})
    seen: list[tuple] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/messages") and request.method == "GET":
            seen.append(("q", request.url.params["q"]))
            return httpx.Response(200, json={"messages": [{"id": "s1"}]})
        if path.endswith("/labels"):
            return httpx.Response(200, json={"labels": [{"id": "INBOX", "name": "INBOX"}, {"id": "SPAM", "name": "SPAM"}]})
        if path.endswith("batchModify"):
            body = json.loads(request.content)
            if set(body["addLabelIds"]) & set(body["removeLabelIds"]):
                return httpx.Response(400, json={"error": {"code": 400, "message": "Cannot both add and remove the same label"}})
            seen.append(("modify", body))
            return httpx.Response(200, json={})
        return httpx.Response(200, json={"snippet": "x", "labelIds": ["SPAM", "UNREAD"], "payload": {"headers": [
            {"name": "Subject", "value": "Indy : vérifiez votre identité"}]}})

    fake_gmail(monkeypatch, handler)
    ctx = ToolContext(user=user, conversation_id=new_conversation(user), run_id=0, emit=_noop)

    r = await execute(ctx, "email_search", {"folder": "SPAM", "query": "after:2026/11/18"})
    assert not r.is_error and "Indy" in r.content
    assert seen[-1][1].startswith("in:spam ") and "2026" in seen[-1][1]
    r = await execute(ctx, "email_search", {"query": "in:spam"})
    assert seen[-1] == ("q", "in:spam")

    r = await execute(ctx, "email_manage", {"ids": ["s1"], "action": "label", "label": "INBOX"})
    assert not r.is_error, r.content
    assert seen[-1] == ("modify", {"ids": ["s1"], "addLabelIds": ["INBOX"], "removeLabelIds": ["SPAM"]})


async def test_trash_keeps_mail_from_correspondents(user, monkeypatch):
    """La routine de midi avait mis à la corbeille, avec les newsletters, les e-mails d'une proche et de sa propre adresse."""
    from conftest import new_conversation

    from ely.tools import ToolContext, execute

    async def _noop(*a, **k):
        pass

    put(user["id"], "google", {"access_token": "jeton", "refresh_token": "", "expires_at": time.time() + 3600,
                               "email": "moi@gmail.com"})
    senders = {"temu": "Temu <temu@eu.temuemail.com>", "gert": "Gert <Gert@gmail.com>", "moi": "Moi <moi@gmail.com>"}
    trashed = []

    async def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/trash"):
            trashed.append(path.split("/")[-2])
            return httpx.Response(200, json={"id": "x"})
        if path.endswith("/messages"):  # recherche « from:me to:… » : seule Gert a déjà reçu un e-mail
            sent = request.url.params["q"] == "from:me to:gert@gmail.com"
            return httpx.Response(200, json={"messages": [{"id": "s1"}]} if sent else {})
        mid = path.rsplit("/", 1)[-1]
        return httpx.Response(200, json={"payload": {"headers": [{"name": "From", "value": senders[mid]}]}})

    fake_gmail(monkeypatch, handler)
    ctx = ToolContext(user=user, conversation_id=new_conversation(user), run_id=0, emit=_noop)

    r = await execute(ctx, "email_manage", {"ids": ["temu", "gert", "moi"], "action": "trash"})
    assert not r.is_error, r.content
    assert trashed == ["temu"]
    assert r.content.startswith("1 e-mail(s) mis à la corbeille") and "gert (gert@gmail.com)" in r.content and "moi (moi@gmail.com)" in r.content

    trashed.clear()
    r = await execute(ctx, "email_manage", {"ids": ["gert"], "action": "trash", "include_correspondents": True})
    assert trashed == ["gert"] and "1 e-mail(s) mis à la corbeille." == r.content


async def test_gmail_request_refused_for_load_is_retried(user, monkeypatch):
    put(user["id"], "google", {"access_token": "jeton", "refresh_token": "", "expires_at": time.time() + 3600})
    calls = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if len(calls) == 1:
            return httpx.Response(429, json={"error": {"code": 429, "message": "Too many concurrent requests for user."}})
        return httpx.Response(200, json={"messages": []})

    fake_gmail(monkeypatch, handler)
    assert await google.gmail_search(user["id"], "from:digiposte", 10) == []
    assert len(calls) == 2


async def test_revoked_google_token_shows_reconnect_until_refresh_works(user, monkeypatch):
    """Tâche 347 : le jeton de Gert était révoqué depuis dix jours, Réglages affichait « Connecté » et sa routine
    échouait chaque matin sans qu'il le sache."""
    from collections import OrderedDict

    from ely.agent.prompts import integrations_status
    from ely.api.app import create_app

    monkeypatch.setattr(google, "_token_failures", OrderedDict())
    client = httpx.AsyncClient  # avant fake_gmail, qui remplace httpx.AsyncClient partout
    put(user["id"], "google", {"access_token": "vieux", "refresh_token": "r", "expires_at": 0, "email": "gert@gmail.com"})
    revoked = [True]

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth2.googleapis.com":
            if revoked[0]:
                return httpx.Response(400, json={"error": "invalid_grant"})
            return httpx.Response(200, json={"access_token": "neuf", "expires_in": 3600})
        return httpx.Response(200, json={"messages": []})

    fake_gmail(monkeypatch, handler)
    try:
        await google.gmail_search(user["id"], "in:inbox", 5)
    except RuntimeError as e:
        assert "invalid_grant" in str(e)
    else:
        raise AssertionError("jeton révoqué accepté")

    async with client(transport=httpx.ASGITransport(app=create_app()), base_url="http://ely.test") as c:
        tok = (await c.post("/api/auth/login", json={"email": user["email"], "password": "motdepasse"})).json()["token"]
        h = {"Authorization": f"Bearer {tok}"}
        g = (await c.get("/api/integrations", headers=h)).json()["google"]
        assert g["connected"] and g["reconnect_required"]
        assert "à reconnecter" in integrations_status(user["id"])

        # la marque ne bloque pas un renouvellement qui réussit à nouveau
        revoked[0] = False
        google._token_failures.clear()
        assert await google.gmail_search(user["id"], "in:inbox", 5) == []
        g = (await c.get("/api/integrations", headers=h)).json()["google"]
        assert g["connected"] and not g["reconnect_required"]
        assert "connecté (gert@gmail.com)" in integrations_status(user["id"])
