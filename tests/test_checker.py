"""Le contrôleur voit les résultats des scripts, et vérifie lui-même en lecture seule."""
from __future__ import annotations

import json
import sys

import pytest
from conftest import call
from test_evidence import did

from ely import sandbox
from ely.agent import checker, loop
from ely.config import settings

DEMAND = "Range les fichiers du dossier vrac par client puis par année, et termine en m'indiquant le nombre de fichiers par client. " * 3


def workspace(user):
    root = settings.user_dir(user["id"]) / "files"
    for name in ("kubota/2024/a.txt", "kubota/2025/b.txt", "aliaxis/2024/c.txt"):
        p = root / "classement" / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(name)
    return root


def test_the_authorisation_line_never_hides_a_scripts_result():
    """Banc du 31/12 : la citation de la demande remplissait tout l'extrait, le contrôleur n'avait vu aucun résultat."""
    listing = "\n".join(f"  classement/kubota/2024/fichier_{i:03d}.txt" for i in range(200))
    log = loop.action_log(did("run_python", {"code": "x"}, f"Autorisé : « {DEMAND}\nMerci. »\nCorrigés : 19\n{listing}\nPar client : kubota 9"))
    assert "Corrigés : 19" in log and "Par client : kubota 9" in log and "[… coupé" in log
    assert "Range les fichiers" not in log


def test_a_long_task_shortens_its_oldest_results_first():
    history = []
    for i in range(40):
        history += did("run_python", {"code": f"etape {i}"}, f"debut{i} " + "x" * 4000 + f" total{i}", id_=f"c{i}")
    log = loop.action_log(history)
    assert len(log) <= 16000
    assert "total39" in log and "total38" in log and log.count("etape") == 40


async def test_the_controller_recounts_and_catches_a_wrong_total(fake, user):
    workspace(user)
    seen = []

    def controller(model, system, messages, tools):
        if not any(m["role"] == "tool" for m in messages):
            assert {"lister", "lire"} <= {t["name"] for t in tools}
            return call("lister", path="classement")
        seen.append(messages[-1]["content"])
        return json.dumps({"done": False, "missing": "kubota compte 2 fichiers, pas 3", "reste_a": "agent"})

    fake.script = controller
    history = did("run_python", {"code": "x"}, "fini")
    checks = checker.for_task(user, history)
    done, missing = await loop.verify("Range et donne le nombre par client", history, "Rangé. kubota : 3", user["id"], checks=checks)
    assert done is False and "2 fichiers" in missing
    assert "3 fichier(s) en tout" in seen[0] and "- kubota/ : 2 fichier(s)" in seen[0]
    assert checks.used


async def test_a_controller_that_never_stops_checking_must_conclude(fake, user):
    workspace(user)
    fake.script = lambda model, system, messages, tools: '{"done": true, "missing": ""}' if "Vérifications terminées" in str(messages[-1]["content"]) \
        else call("lister", path="")
    assert (await loop.verify("Range", did("run_python"), "Rangé.", user["id"], checks=checker.for_task(user, did("run_python"))))[0] is True


def test_no_tool_for_a_task_with_nothing_to_check(user):
    assert checker.for_task(user, []) is None
    assert checker.for_task(user, did("web_search")) is None
    c = checker.for_task(user, did("calendar_add"))
    assert "calendar_list" in {s["name"] for s in c.schemas()} and "calendar_add" not in {s["name"] for s in c.schemas()}


async def test_the_controller_can_neither_act_nor_leave_the_folder(user, tmp_path):
    root = workspace(user)
    (tmp_path / "secret.txt").write_text("secret")
    (root / "lien").symlink_to(tmp_path)
    c = checker.for_task(user, did("file_write"))
    for path in ("../../../ely.db", str(tmp_path / "secret.txt"), "lien/secret.txt"):
        assert "secret" not in (await c.call("lire", {"path": path})).replace("secret.txt", "")
    assert "inconnu" in await c.call("file_write", {"path": "x.txt", "content": "x"})
    assert "inconnu" in await c.call("email_send", {"to": "a@b.fr"})
    assert not (root / "x.txt").exists()


@pytest.mark.skipif(not sandbox.available(), reason="bac à sable de macOS")
async def test_the_controllers_code_only_reads(user):
    root = workspace(user)
    c = checker.for_task(user, did("run_python"))
    assert "3" in await c.call("calculer", {"code": "from pathlib import Path\nprint(len(list(Path('classement').rglob('*.txt'))))"})
    for code in ("open('x.txt', 'w')", "import os; os.remove('classement/kubota/2024/a.txt')",
                 "import urllib.request; urllib.request.urlopen('http://1.1.1.1', timeout=5)",
                 "import pathlib; print(list(pathlib.Path('~/Documents').expanduser().iterdir()))",
                 f"print(open({str(settings.data_dir / 'ely.db')!r}, 'rb').read(10))",
                 "import subprocess; subprocess.run(['osascript', '-e', 'tell application \"Finder\" to get name of startup disk'], check=True)"):
        out = await c.call("calculer", {"code": code})
        assert "code de sortie 1" in out, (code, out)
    assert not (root / "x.txt").exists() and (root / "classement/kubota/2024/a.txt").exists()


def test_sandbox_refuses_a_path_that_could_change_its_rules(tmp_path):
    with pytest.raises(ValueError):
        sandbox.profile([tmp_path / 'a")(allow network*)("'])


def test_without_sandbox_the_controller_never_runs_code(user, monkeypatch):
    monkeypatch.setattr(sandbox, "available", lambda: False)
    assert "calculer" not in {s["name"] for s in checker.for_task(user, did("run_python")).schemas()}
    with pytest.raises(RuntimeError):
        sandbox.wrap([sys.executable], [])


async def test_a_delivered_report_is_completed_once_not_again_and_again(fake, user):
    """Résumé matinal du 31/12 : trois manques signalés l'un après l'autre, trois compléments envoyés sur Telegram."""
    fake.script = lambda **k: json.dumps({"done": False, "missing": "il manque la note de caractère", "reste_a": "agent"})
    history = did("notify", content="Telegram : confirmé")
    ask = ("[Tâche planifiée #1] Résumé du matin, via notify", history, "Résumé envoyé.", user["id"])
    done, missing = await loop.verify(*ask)
    assert done is False and "note de caractère" in missing
    history.append({"role": "user", "kind": "control", "content": loop.rejection_note(missing, history)})
    history += did("notify", content="Telegram : confirmé", id_="c2")
    assert (await loop.verify(*ask))[0] is True
