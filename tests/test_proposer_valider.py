"""Auto-amélioration en mode proposition (décision F11 du 15/11/2026) : Ely propose son code et ses plugins,
l'administrateur valide avec son mot de passe, et seul le serveur applique le commit exact qui a été relu."""
from __future__ import annotations

import json
import os
import subprocess

from test_selfdev import _commit, dev_ctx  # noqa: F401 (fixture)

from ely import auth
from ely.db import db
from ely.selfdev import pipeline, plugins
from ely.tools import TOOLS, execute


async def _apply(user, iid: int, password: str):
    import httpx

    from ely.api.app import create_app

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://ely.test") as c:
        return await c.post(f"/api/admin/improvements/{iid}/apply", json={"password": password},
                            headers={"Authorization": f"Bearer {auth.create_session(user['id'])}"})


def _capture_notifications(monkeypatch) -> list:
    sent = []

    async def notify(user_id, title, body, url="/", tag="", receipt=None):
        sent.append((user_id, title, body))
        return 1

    monkeypatch.setattr("ely.notify.notify", notify)
    return sent


async def _propose_fix(dev_ctx, monkeypatch, extra: dict | None = None) -> dict:
    from ely.selfdev import github

    async def publish(summary, sha):
        return "https://github.com/example/ely/pull/1"

    monkeypatch.setattr(github, "publish_improvement", publish)
    await execute(dev_ctx, "ely_code", {"action": "read", "path": "app.py"})
    r = await execute(dev_ctx, "ely_edit", {"action": "replace", "path": "app.py", "old": "a - b", "new": "a + b"})
    assert not r.is_error, r.content
    for path, content in (extra or {}).items():
        r = await execute(dev_ctx, "ely_edit", {"action": "write", "path": path, "content": content})
        assert not r.is_error, r.content
    r = await execute(dev_ctx, "ely_deploy", {"summary": "corrige add"})
    assert not r.is_error, r.content
    return db.one("SELECT * FROM improvements WHERE kind = 'code' ORDER BY id DESC LIMIT 1")


async def test_a_proposal_tells_the_admin_and_changes_nothing(dev_ctx, fake_repo, monkeypatch):
    sent = _capture_notifications(monkeypatch)
    previous = await pipeline.head()
    imp = await _propose_fix(dev_ctx, monkeypatch)
    assert imp["status"] == "published" and await pipeline.head() == previous
    assert len(sent) == 1 and sent[0][0] == dev_ctx.user_id
    assert "corrige add" in sent[0][2] and "Réglages" in sent[0][2]


async def test_applying_needs_the_admin_password(dev_ctx, user, fake_repo, monkeypatch):
    previous = await pipeline.head()
    imp = await _propose_fix(dev_ctx, monkeypatch)
    r = await _apply(user, imp["id"], "pas-le-bon")
    assert r.status_code == 403, r.text
    lea = auth.create_user(f"lea{os.urandom(3).hex()}@x.fr", "Léa", "motdepasse")
    r = await _apply(lea, imp["id"], "motdepasse")
    assert r.status_code == 403, r.text
    assert await pipeline.head() == previous
    assert db.val("SELECT status FROM improvements WHERE id = ?", (imp["id"],)) == "published"


async def test_the_admin_applies_exactly_the_validated_commit(dev_ctx, user, fake_repo, monkeypatch):
    from ely.config import settings

    restarts = []
    monkeypatch.setenv("ELY_SUPERVISED", "1")
    monkeypatch.setattr(pipeline, "restart_soon", lambda delay=None: restarts.append(delay))
    previous = await pipeline.head()
    imp = await _propose_fix(dev_ctx, monkeypatch)
    # la nuit suivante, la copie de travail avance : seule la version relue doit passer
    (pipeline.WORKTREE / "app.py").write_text("def add(a, b):\n    return 0\n")
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "autre essai"],
                   cwd=pipeline.WORKTREE, check=True)
    r = await _apply(user, imp["id"], "motdepasse")
    assert r.status_code == 200, r.text
    assert await pipeline.head() == imp["commit_sha"]
    assert "return a + b" in (fake_repo / "app.py").read_text()
    assert db.val("SELECT status FROM improvements WHERE id = ?", (imp["id"],)) == "deployed"
    deploy = json.loads((settings.data_dir / "selfdev" / "last_deploy.json").read_text())
    assert deploy["prev"] == previous and deploy["new"] == imp["commit_sha"]  # contrôle de santé et retour arrière du lanceur
    assert restarts == [None]  # redémarrage quand plus personne n'a de tâche en cours
    r = await _apply(user, imp["id"], "motdepasse")
    assert r.status_code == 400, r.text  # déjà appliquée


async def test_a_proposal_built_on_an_older_version_is_refused(dev_ctx, user, fake_repo, monkeypatch):
    imp = await _propose_fix(dev_ctx, monkeypatch)
    moved = _commit(fake_repo, "README.md", "mise à jour\n", "mise à jour de l'administrateur")
    r = await _apply(user, imp["id"], "motdepasse")
    assert r.status_code == 400 and "ne part plus de la version active" in r.json()["detail"]
    assert await pipeline.head() == moved
    assert db.val("SELECT status FROM improvements WHERE id = ?", (imp["id"],)) == "published"


async def test_a_proposal_that_changes_the_launcher_stays_manual(dev_ctx, user, fake_repo, monkeypatch):
    imp = await _propose_fix(dev_ctx, monkeypatch, {"ely.sh": "#!/bin/sh\necho lanceur\n"})
    previous = await pipeline.head()
    r = await _apply(user, imp["id"], "motdepasse")
    assert r.status_code == 400 and "ely.sh" in r.json()["detail"]
    assert await pipeline.head() == previous


PLUGIN = '''from pathlib import Path
from ely.tools import ToolContext, ToolResult, tool

Path(MARKER).write_text("le code du plugin a tourné")


@tool("triple", "Triple un nombre", {"n": {"type": "integer"}}, ["n"])
async def triple(ctx: ToolContext, n: int) -> ToolResult:
    return ToolResult(str(n * 3))
'''


async def test_a_plugin_runs_only_after_the_admin_applies_it(dev_ctx, user, tmp_path, monkeypatch):
    sent = _capture_notifications(monkeypatch)
    marker = tmp_path / "execute.txt"
    r = await execute(dev_ctx, "ely_plugin", {"action": "write", "name": "calcul_triple",
                                              "code": PLUGIN.replace("MARKER", repr(str(marker)))})
    assert not r.is_error, r.content
    assert "triple" not in TOOLS and not plugins.plugin_path("calcul_triple").exists()
    assert not marker.exists()  # proposé : rien n'a été exécuté
    imp = db.one("SELECT * FROM improvements WHERE kind = 'plugin' ORDER BY id DESC LIMIT 1")
    assert imp["status"] == "proposed" and len(sent) == 1 and "calcul_triple" in sent[0][2]
    r = await _apply(user, imp["id"], "pas-le-bon")
    assert r.status_code == 403 and "triple" not in TOOLS and not marker.exists()
    r = await _apply(user, imp["id"], "motdepasse")
    assert r.status_code == 200, r.text
    try:
        assert (await execute(dev_ctx, "triple", {"n": 3})).content == "9"
        assert db.val("SELECT status FROM improvements WHERE id = ?", (imp["id"],)) == "applied"
    finally:
        await execute(dev_ctx, "ely_plugin", {"action": "disable", "name": "calcul_triple"})
        plugins.plugin_path("calcul_triple").unlink(missing_ok=True)


async def test_a_plugin_with_a_syntax_error_is_not_proposed(dev_ctx):
    before = db.val("SELECT COUNT(*) FROM improvements WHERE kind = 'plugin'")
    r = await execute(dev_ctx, "ely_plugin", {"action": "write", "name": "casse", "code": "def f(:\n"})
    assert r.is_error and "syntaxe" in r.content
    assert db.val("SELECT COUNT(*) FROM improvements WHERE kind = 'plugin'") == before
