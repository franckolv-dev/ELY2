"""Configuration sans ouvrir le code : clé écrite dans .env, vérifiée, depuis la machine d'Ely seulement."""
from __future__ import annotations

import time

import httpx
import pytest

from ely import auth, config
from ely.api.app import create_app
from ely.db import db, now
from ely.llm import registry
from ely.llm.base import ModelInfo

app = create_app()
HERE, AWAY = ("127.0.0.1", 4242), ("203.0.113.9", 4242)


def test_env_var_replaces_the_empty_line_and_keeps_the_rest(setup_env):
    setup_env.write_text("# Modèles\nANTHROPIC_API_KEY=\nELY_PORT=8000\n")
    config.set_env_var("ANTHROPIC_API_KEY", "sk-ant-1")
    assert setup_env.read_text() == "# Modèles\nANTHROPIC_API_KEY=sk-ant-1\nELY_PORT=8000\n"
    assert config.settings.anthropic_api_key == "sk-ant-1"


def test_env_var_keeps_comments_and_export(setup_env):
    setup_env.write_text("# ANTHROPIC_API_KEY=ancienne\nexport ANTHROPIC_API_KEY=a\n")
    config.set_env_var("ANTHROPIC_API_KEY", "b")
    assert setup_env.read_text() == "# ANTHROPIC_API_KEY=ancienne\nexport ANTHROPIC_API_KEY=b\n"


def test_env_var_appends_after_a_last_line_without_newline(setup_env):
    setup_env.write_text("ELY_PORT=8000")
    config.set_env_var("OPENAI_API_KEY", "k")
    assert setup_env.read_text() == "ELY_PORT=8000\nOPENAI_API_KEY=k\n"


def test_env_file_with_keys_is_made_private(setup_env):
    setup_env.write_text("ELY_PORT=8000\n")
    setup_env.chmod(0o644)  # copié de .env.example par ely.sh install : lisible par les autres comptes du Mac
    config.set_env_var("OPENAI_API_KEY", "k")
    assert setup_env.stat().st_mode & 0o777 == 0o600


def test_env_file_is_created_private(setup_env):
    config.set_env_var("OPENAI_API_KEY", "k")
    assert setup_env.read_text() == "OPENAI_API_KEY=k\n"
    assert setup_env.stat().st_mode & 0o777 == 0o600


# ---------------------------------------------------------------------- routes de l'assistant


def client(where=HERE):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=where), base_url="http://ely.test")


async def login(c, user) -> dict:
    r = await c.post("/api/auth/login", json={"email": user["email"], "password": "motdepasse"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


@pytest.fixture
def member():
    u = auth.create_user(f"membre{now()}@x.fr", "Léa", "motdepasse")
    db.run("UPDATE users SET role = 'user' WHERE id = ?", (u["id"],))
    return auth.get_user(u["id"])


async def save_key(user, provider="openai", key="good-key", where=HERE, headers=None):
    async with client(where) as c:
        h = await login(c, user)
        return await c.post("/api/admin/setup/key", json={"provider": provider, "key": key}, headers={**h, **(headers or {})})


async def test_key_route_refuses_members_remote_admins_and_proxies(setup_env, user, member):
    assert (await save_key(member)).status_code == 403
    r = await save_key(user, where=AWAY)
    assert r.status_code == 403 and r.json()["detail"] == "La clé se saisit sur la machine où tourne Ely"
    assert (await save_key(user, headers={"X-Forwarded-For": "127.0.0.1"})).status_code == 403
    assert not setup_env.exists()


async def test_refused_key_leaves_env_untouched(setup_env, fake_vendor, user):
    r = await save_key(user, key="bad")
    assert r.status_code == 400 and r.json()["detail"] == "Clé refusée par le fournisseur"
    assert not setup_env.exists()


async def test_openrouter_key_is_checked_even_though_its_model_list_is_public(setup_env, fake_vendor, user):
    r = await save_key(user, provider="openrouter", key="sk-or-bad")
    assert r.status_code == 400 and r.json()["detail"] == "Clé refusée par le fournisseur"
    assert not setup_env.exists()
    assert (await save_key(user, provider="openrouter", key="good-key")).status_code == 200


async def test_anthropic_refusal_is_not_hidden_by_the_default_model_list(setup_env, fake_vendor, user):
    r = await save_key(user, provider="anthropic", key="sk-ant-bad")
    assert r.status_code == 400 and r.json()["detail"] == "Clé refusée par le fournisseur"
    assert not setup_env.exists()


async def test_unreachable_provider_is_a_502(setup_env, monkeypatch, user):
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:9/v1")
    r = await save_key(user)
    assert r.status_code == 502 and r.json()["detail"] == "Fournisseur injoignable : réessayez dans un instant"
    assert not setup_env.exists()


async def test_good_key_is_saved_and_never_echoed(setup_env, fake_vendor, user):
    setup_env.write_text("# Clés\nOPENAI_API_KEY=\nELY_PORT=8000\n")
    r = await save_key(user, key="  good-key\n")
    assert r.status_code == 200, r.text
    assert setup_env.read_text() == "# Clés\nOPENAI_API_KEY=good-key\nELY_PORT=8000\n"
    assert "good-key" not in r.text
    assert r.json()["roles"]["main"]["effective"] == "openai:gpt-5"


@pytest.mark.parametrize("key", ["a\nANTHROPIC_API_KEY=x", "deux mots", "k#1", "k'1", 'k"1', "k\x00", "x" * 513, "",
                                 "clé", "sk-\u200bzero-width"])
async def test_malformed_key_is_refused(setup_env, user, key):
    r = await save_key(user, key=key)
    assert r.status_code == 400 and r.json()["detail"] == "Clé invalide : collez-la telle quelle, sans espace ni guillemets"
    assert not setup_env.exists()


async def test_key_set_in_the_shell_environment_is_a_409(setup_env, monkeypatch, user):
    monkeypatch.setattr(config, "_BOOT_ENV", config._BOOT_ENV | {"OPENAI_API_KEY"})
    r = await save_key(user)
    assert r.status_code == 409
    assert not setup_env.exists()


async def test_unknown_provider_is_a_400(setup_env, user):
    r = await save_key(user, provider="lmstudio")
    assert r.status_code == 400 and r.json()["detail"] == "Fournisseur inconnu"


async def test_setup_test_reports_success_or_the_provider_message(setup_env, fake_vendor, user):
    assert (await save_key(user)).status_code == 200
    async with client() as c:
        h = await login(c, user)
        assert (await c.get("/api/admin/setup", headers=h)).json()["done"] is False
        r = await c.post("/api/admin/setup/test", headers=h)
        assert r.json() == {"ok": True, "model": "openai:gpt-5"}
        assert (await c.get("/api/admin/setup", headers=h)).json()["done"] is True
        fake_vendor.state["quota"] = True
        r = (await c.post("/api/admin/setup/test", headers=h)).json()
        assert r["ok"] is False and "quota" in r["error"]


async def test_setup_test_reports_a_model_that_takes_too_long(setup_env, fake_vendor, user, monkeypatch):
    from ely.api import setup

    assert (await save_key(user)).status_code == 200
    monkeypatch.setattr(setup, "TEST_TIMEOUT", 0.2)
    fake_vendor.state["delay"] = 1
    async with client() as c:
        h = await login(c, user)
        r = (await c.post("/api/admin/setup/test", headers=h)).json()
    assert r == {"ok": False, "error": "aucune réponse en 0.2 s"}


async def test_setup_test_without_a_model(setup_env, user):
    async with client() as c:
        h = await login(c, user)
        r = (await c.post("/api/admin/setup/test", headers=h)).json()
    assert r == {"ok": False, "error": "Aucun modèle principal disponible"}


async def test_setup_state(setup_env, user):
    async with client() as c:
        h = await login(c, user)
        st = (await c.get("/api/admin/setup", headers=h)).json()
        assert st["model"] == "" and st["done"] is False and st["local"] is True
        assert st["providers"][0] == {"name": "anthropic", "var": "ANTHROPIC_API_KEY", "set": False}
        assert {"name": "openai", "var": "OPENAI_API_KEY", "set": False} in st["providers"]
        assert st["lmstudio"] == {"configured": True, "reachable": False, "llms": []}
        assert st["chatgpt"] == {"connected": False, "codex_file": False}
        proxied = (await c.get("/api/admin/setup", headers={**h, "X-Forwarded-For": "1.2.3.4"})).json()
        assert proxied["local"] is False

        registry.catalog["lmstudio"] = [ModelInfo(id="nomic-embed-text", provider="lmstudio", kind="embeddings")]
        registry.status["lmstudio"] = "ok (1 modèles)"
        registry.refreshed_at = time.time()
        st = (await c.get("/api/admin/setup", headers=h)).json()
        assert st["lmstudio"] == {"configured": True, "reachable": True, "llms": []} and st["model"] == ""

        registry.catalog["lmstudio"].append(ModelInfo(id="mistral-7b-instruct", provider="lmstudio"))
        st = (await c.get("/api/admin/setup", headers=h)).json()
        assert st["lmstudio"]["llms"] == ["lmstudio:mistral-7b-instruct"] and st["model"] == ""
