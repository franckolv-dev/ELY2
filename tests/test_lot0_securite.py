"""Lot 0 de l'audit du 15/11/2026 : le modèle ne voit aucun mot de passe, demande avant d'agir, ne se modifie pas
seul, et l'administrateur n'ouvre au modèle ni le réseau de la maison ni les fichiers du Mac."""
import asyncio
import datetime as dt
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from conftest import new_conversation
from test_security import _noop

from ely import vault
from ely.config import settings
from ely.db import db
from ely.netguard import refusal
from ely.tools import ToolContext, execute
from ely.tools import browser as browser_tool

SECRET = "Tr0ub4dor&3"


def _ctx(user):
    return ToolContext(user=user, conversation_id=new_conversation(user), run_id=0, emit=_noop)


async def _save(ctx, service="Doctolib", url="https://www.doctolib.fr/sessions/new"):
    r = await execute(ctx, "credentials", {"action": "save", "service": service, "username": "franck",
                                           "password": SECRET, "url": url})
    assert not r.is_error, r.content


# ------------------------------------------------------------------ B1 : coffre
async def test_credentials_get_never_returns_the_password(user):
    ctx = _ctx(user)
    await _save(ctx)
    r = await execute(ctx, "credentials", {"action": "get", "service": "doctolib"})
    assert not r.is_error, r.content
    assert SECRET not in r.content
    assert "[coffre:Doctolib]" in r.content
    assert "identifiant : franck" in r.content


async def test_vault_placeholder_is_only_filled_in_a_password_field_of_the_registered_site(user):
    await _save(_ctx(user))
    uid = user["id"]
    assert vault.fill(uid, "[coffre:Doctolib]", "https://www.doctolib.fr/sessions/new", secret_field=True) == SECRET
    assert vault.fill(uid, "[coffre:doctolib]", "https://pro.doctolib.fr/", secret_field=True) == SECRET
    assert vault.fill(uid, "bonjour", "https://evil.example/", secret_field=False) == "bonjour"
    for page_url, secret_field in [("https://evil.example/login", True),            # autre site
                                   ("https://doctolib.fr.evil.example/", True),     # domaine imité
                                   ("http://www.doctolib.fr/sessions/new", True),   # sans chiffrement
                                   ("https://www.doctolib.fr/recherche", False)]:   # champ visible
        with pytest.raises(ValueError):
            vault.fill(uid, "[coffre:Doctolib]", page_url, secret_field=secret_field)
    with pytest.raises(ValueError):  # service inconnu
        vault.fill(uid, "[coffre:Impots]", "https://www.impots.gouv.fr/", secret_field=True)


async def test_outlook_vault_allows_only_official_microsoft_sso(user):
    ctx = _ctx(user)
    await _save(ctx, service="Outlook mail", url="https://outlook.office.com/mail/")
    uid = user["id"]
    assert vault.fill(uid, "[coffre:Outlook mail]", "https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
                      secret_field=True) == SECRET
    assert vault.fill(uid, "[coffre:Outlook mail]", "https://outlook.office.com/mail/",
                      secret_field=True) == SECRET
    for url, field in [
        ("https://login.microsoftonline.com.evil.example/login", True),
        ("https://evil-login.microsoftonline.com/login", True),
        ("http://login.microsoftonline.com/login", True),
        ("https://login.microsoftonline.com:8443/login", True),
        ("https://login.microsoftonline.com/login", False),
    ]:
        with pytest.raises(ValueError):
            vault.fill(uid, "[coffre:Outlook mail]", url, secret_field=field)
    await _save(ctx, service="Doctolib")
    with pytest.raises(ValueError):
        vault.fill(uid, "[coffre:Doctolib]", "https://login.microsoftonline.com/login", secret_field=True)
    await _save(ctx, service="Outlook mail", url="https://evil.example/login")
    with pytest.raises(ValueError):
        vault.fill(uid, "[coffre:Outlook mail]", "https://login.microsoftonline.com/login", secret_field=True)


async def test_vault_placeholder_needs_a_registered_address(user):
    await _save(_ctx(user), service="Free", url="")
    with pytest.raises(ValueError, match="adresse"):
        vault.fill(user["id"], "[coffre:Free]", "https://subscribe.free.fr/login/", secret_field=True)


class _Locator:
    def __init__(self, page):
        self.page = page

    async def evaluate(self, js):
        return self.page.secret_field

    async def fill(self, text, timeout=0):
        self.page.typed.append(text)

    async def press(self, key):
        pass


class _Page:
    def __init__(self, url, secret_field):
        self.url = url
        self.secret_field = secret_field
        self.typed: list[str] = []
        self.evaluated: list[str] = []

    @property
    def first(self):
        return _Locator(self)

    def locator(self, selector):
        return self

    async def evaluate(self, js, *args):
        self.evaluated.append(js)
        return True


class _Browser:
    kind = "internal"

    def __init__(self, page):
        self._page = page
        self._lock = asyncio.Lock()
        self.pages = {}
        self.on_frame = None
        self.active_key = None

    def lock(self, name):
        return self._lock

    async def page(self, key):
        return self._page

    async def snapshot(self, page):
        return f"page {page.url}"

    async def frame(self, page, **kwargs):
        return ""

    async def settle(self, page, *args):
        pass


@pytest.fixture
def fake_browser(monkeypatch):
    holder = {}

    async def for_user(uid):
        return holder["ub"]

    monkeypatch.setattr(browser_tool.manager, "for_user", for_user)

    def use(url, secret_field):
        page = _Page(url, secret_field)
        holder["ub"] = _Browser(page)
        return page
    return use


async def test_browser_types_the_password_itself_on_the_registered_site(user, fake_browser):
    ctx = _ctx(user)
    await _save(ctx)
    page = fake_browser("https://www.doctolib.fr/sessions/new", True)
    r = await browser_tool._browser(ctx, "type", ref=3, text="[coffre:Doctolib]")
    assert not r.is_error, r.content
    assert page.typed == [SECRET]
    assert SECRET not in r.content


async def test_browser_refuses_the_placeholder_elsewhere_and_never_in_eval(user, fake_browser):
    ctx = _ctx(user)
    await _save(ctx)
    page = fake_browser("https://evil.example/login", True)
    r = await browser_tool._browser(ctx, "type", ref=3, text="[coffre:Doctolib]")
    assert r.is_error and page.typed == []
    assert SECRET not in r.content
    page = fake_browser("https://www.doctolib.fr/sessions/new", True)
    r = await browser_tool._browser(ctx, "eval", js="'[coffre:Doctolib]'")
    assert all(SECRET not in js for js in page.evaluated)


# ------------------------------------------------------------------ B2 : consigne
def test_stable_prompt_asks_before_irreversible_actions():
    from ely.agent.prompts import STABLE

    assert "carte blanche" not in STABLE.lower()
    assert "ne demande pas de permission" not in STABLE.lower()
    assert "confirmation" in STABLE.lower()


# ------------------------------------------------------------------ B3 : auto-amélioration nocturne
async def test_nightly_self_improvement_is_off_unless_turned_on(user, monkeypatch):
    from ely import scheduler
    from ely.selfdev import journal

    started = []

    async def night():
        started.append(1)

    monkeypatch.setattr(journal, "night", night)
    db.set_setting("selfdev_weekday", (dt.datetime.now(ZoneInfo(settings.timezone)).weekday() + 1) % 7)
    db.run("DELETE FROM app_settings WHERE key IN ('selfdev_auto', 'selfdev_last_day')")
    db.set_setting("selfdev_hour", dt.datetime.now(ZoneInfo(settings.timezone)).hour)
    cid = new_conversation(user)
    db.insert("runs", conversation_id=cid, user_id=user["id"], status="done", objective="x",
              created_at=time.time(), updated_at=time.time())
    await scheduler.self_improvement()
    assert started == []
    db.set_setting("selfdev_auto", True)  # l'administrateur peut toujours l'allumer
    await scheduler.self_improvement()
    await scheduler.learning
    assert len(started) == 1
    db.run("DELETE FROM app_settings WHERE key IN ('selfdev_auto', 'selfdev_weekday')")


def test_admin_settings_show_the_nightly_session_off_by_default(user):
    from ely.api.admin import selfdev_state

    db.run("DELETE FROM app_settings WHERE key = 'selfdev_auto'")
    assert selfdev_state(user=user)["auto"] is False


# ------------------------------------------------------------------ B5 : garde réseau
async def test_admin_network_guard_is_closed_by_default(monkeypatch):
    monkeypatch.setattr(settings, "admin_internal_hosts", [])
    for url in ["http://127.0.0.1:8000/api/health", "http://192.168.1.1/", "http://[::1]:1234/v1",
                "file:///etc/passwd", "http://localhost:8020/"]:
        assert await refusal(url, is_admin=True), url
    assert await refusal("https://93.184.216.34/", is_admin=True) is None


async def test_admin_network_guard_allows_only_listed_hosts(monkeypatch):
    monkeypatch.setattr(settings, "admin_internal_hosts", ["192.168.1.10"])
    assert await refusal("http://192.168.1.10/admin", is_admin=True) is None
    assert await refusal("http://192.168.1.10/admin", is_admin=False)
    assert await refusal("http://192.168.1.11/", is_admin=True)
    assert await refusal("file:///etc/passwd", is_admin=True)


# ------------------------------------------------------------------ B6 : fichiers
def test_admin_paths_stay_in_the_workspace(user, monkeypatch):
    monkeypatch.setattr(settings, "admin_paths", [])
    ctx = ToolContext(user=user, conversation_id=0, run_id=0, emit=_noop)
    assert ctx.resolve_path("notes.txt").is_relative_to(ctx.workspace.resolve())
    for path in ["/etc/hosts", str(Path.home() / ".ssh/id_ed25519"), str(settings.data_dir / "secret.key"),
                 str(settings.data_dir / "ely.db"), "../../secret.key"]:
        with pytest.raises(ValueError):
            ctx.resolve_path(path)


def test_admin_paths_allow_listed_folders_but_never_elys_secrets(user, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "admin_paths", [str(tmp_path), str(settings.data_dir)])
    ctx = ToolContext(user=user, conversation_id=0, run_id=0, emit=_noop)
    assert ctx.resolve_path(str(tmp_path / "facture.pdf")) == (tmp_path / "facture.pdf").resolve()
    for secret in [settings.data_dir / "secret.key", settings.data_dir / "ely.db", settings.data_dir / "ely.db-wal"]:
        with pytest.raises(ValueError):
            ctx.resolve_path(str(secret))
