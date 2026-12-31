"""Ely apprend de ses échecs : une méthode mise à l'épreuve, jamais une retouche de son code la nuit."""
from __future__ import annotations

import json
import time

import pytest
from conftest import call, new_conversation

from ely import sandbox
from ely.config import settings
from ely.db import db
from ely.llm.base import LLMError
from ely.memory import store
from ely.selfdev import journal, replay
from ely.selfdev import tools as selfdev_tools
from ely.tools import ToolContext

METHOD = {"complete": None, "nom": "Ranger des fichiers", "description": "déplacer ou classer des fichiers dans des dossiers",
          "contenu": "1. Déplacer les fichiers.\n2. Recompter depuis le dossier final, avec un script neuf, avant d'annoncer un nombre."}


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    for t in ("failures", "methods", "bench_scores", "improvement_causes", "improvements", "skills", "skills_fts", "runs", "messages", "schedules"):
        db.run(f"DELETE FROM {t}")
    monkeypatch.setattr(sandbox, "available", lambda: True)


async def nobody():
    return None


def make_run(user, text="Range les fichiers du dossier vrac", status="unverified", cid=None, tools=(), at=0.0, **state):
    cid = cid or new_conversation(user)
    at = at or time.time() - 3600
    rid = db.insert("runs", conversation_id=cid, user_id=user["id"], status=status, objective=text, state=json.dumps(state), created_at=at, updated_at=at + 60)
    kind = "scheduled" if state.get("schedule_id") else None
    msgs = [{"role": "user", "content": text, **({"kind": kind} if kind else {})}]
    for i, (name, args) in enumerate(tools):
        msgs += [{"role": "assistant", "content": "", "tool_calls": [{"id": f"t{i}", "name": name, "arguments": args}]},
                 {"role": "tool", "tool_call_id": f"t{i}", "name": name, "content": "ok"}]
    msgs.append({"role": "assistant", "content": "C'est rangé."})
    for m in msgs:
        db.insert("messages", conversation_id=cid, run_id=rid, role=m["role"], data=json.dumps(m), created_at=at)
    return rid, cid


def analysis(**kw):
    return json.dumps({"echec": True, "famille": "methode", "cause": "totaux annoncés sans recomptage", "constat": "décompte faux",
                       "methode": METHOD, "criteres": ["3 fichiers dans classement"], **kw}, ensure_ascii=False)


def kept(user, rid):
    files = settings.user_dir(user["id"]) / "files"
    files.mkdir(parents=True, exist_ok=True)
    (files / "vrac.txt").write_text("départ")
    journal.keep_start(rid, files)


def scores(monkeypatch, without: list[bool], with_: list[bool]):
    """Résultats simulés des essais, sans puis avec la méthode."""
    played = []

    async def trial(case, *, skills=None, code=None):
        played.append(skills)
        return {"status": "done", "answer": "", "files": "", "home": replay.folder("essais", "x")}

    async def judge(case, result):
        used = played[-1] is not None
        return (with_ if used else without)[sum((s is not None) == used for s in played) - 1], ""

    monkeypatch.setattr(replay, "trial", trial)
    monkeypatch.setattr(replay, "judge", judge)
    return played


# ---------------------------------------------------------------------- relever
def test_what_counts_as_a_failure(user):
    bad = {make_run(user)[0], make_run(user, status="error")[0], make_run(user, status="done", rejections=2)[0]}
    make_run(user, status="done")
    make_run(user, status="cancelled")
    corrected, cid = make_run(user, status="done")
    db.insert("messages", conversation_id=cid, run_id=corrected + 100, role="user", data=json.dumps({"role": "user", "content": "Non, c'est faux : il y en a 14"}),
              created_at=time.time())
    assert journal.collect(0) == 4
    assert {r["run_id"] for r in db.all("SELECT run_id FROM failures")} == bad | {corrected}
    assert db.val("SELECT signal FROM failures WHERE run_id = ?", (corrected,)) == "correction"
    assert journal.collect(0) == 0  # jamais deux fois


# ---------------------------------------------------------------------- éprouver par rejeu
async def test_a_method_that_clearly_helps_is_kept(fake, user, monkeypatch):
    rid, _ = make_run(user, tools=[("run_python", {"code": "x"})])
    kept(user, rid)
    fake.script = lambda **k: analysis()
    played = scores(monkeypatch, [False, True, False, False, False], [True] * 5)
    await journal.night(nobody)
    m = db.one("SELECT * FROM methods")
    assert (m["status"], m["before_ok"], m["after_ok"]) == ("adoptée", 1, 5)
    assert len(played) == 10  # cinq essais sans la méthode, cinq avec
    assert "Recompter" in store.list_skills(user["id"])[0]["content"]


@pytest.mark.parametrize("without,with_,reason", [([False, False, True, False, True], [True, False, True, False, True], "pas nettement mieux"),
                                                  ([True] * 5, [True] * 5, "échec isolé")])
async def test_a_method_that_does_not_clearly_help_is_dropped(fake, user, monkeypatch, without, with_, reason):
    rid, _ = make_run(user, tools=[("run_python", {"code": "x"})])
    kept(user, rid)
    fake.script = lambda **k: analysis()
    scores(monkeypatch, without, with_)
    await journal.night(nobody)
    m = db.one("SELECT * FROM methods")
    assert m["status"] == "écartée" and reason in m["reason"]
    assert store.list_skills(user["id"]) == []
    assert len(journal.bench()) == 1  # la tâche reste au banc


async def test_an_existing_skill_is_completed_never_gutted(fake, user, monkeypatch):
    old = "1. Lister le dossier de départ en entier.\n2. Déplacer chaque fichier vers son dossier."
    sid, _ = store.save_skill(user["id"], "Ranger des fichiers", "classer les fichiers d'un dossier", old)
    rid, _ = make_run(user, tools=[("run_python", {"code": "x"})])
    kept(user, rid)
    scores(monkeypatch, [False] * 5, [True] * 5)
    fake.script = lambda **k: analysis(methode={**METHOD, "complete": sid, "contenu": "Une tout autre procédure, qui oublie les étapes acquises jusque-là."})
    await journal.night(nobody)
    assert db.val("SELECT COUNT(*) FROM methods") == 0
    db.run("UPDATE failures SET status = 'à analyser'")
    kept(user, rid)
    fake.script = lambda **k: analysis(methode={**METHOD, "complete": sid, "contenu": old + "\n3. Recompter depuis le dossier final."})
    await journal.night(nobody)
    skill = db.one("SELECT * FROM skills WHERE id = ?", (sid,))
    assert skill["content"].startswith(old) and "Recompter" in skill["content"]
    journal.withdraw(db.one("SELECT * FROM methods"))
    assert db.val("SELECT content FROM skills WHERE id = ?", (sid,)) == old


async def test_only_file_tasks_can_be_replayed(user):
    for tools, ok in (([("run_python", {"code": "print(1)"})], True), ([("run_python", {"code": "x"}), ("email_send", {})], False),
                      ([("run_shell", {"command": "rm ~/Documents/a"})], False), ([("run_python", {"code": "get('https://a.fr')"})], False)):
        rid, _ = make_run(user, tools=tools)
        kept(user, rid)
        assert journal.replayable(db.one("SELECT * FROM runs WHERE id = ?", (rid,))) is ok


async def test_a_task_that_cannot_be_replayed_waits_for_the_administrator(fake, user):
    make_run(user, tools=[("email_send", {})])
    fake.script = lambda **k: analysis()
    await journal.night(nobody)
    m = db.one("SELECT * FROM methods")
    assert m["status"] == "en attente" and store.list_skills(user["id"]) == []

    from ely.api.admin import MethodIn, method_decision

    assert method_decision(m["id"], MethodIn(keep=True), user=user)["status"] == "adoptée"
    assert len(store.list_skills(user["id"])) == 1
    assert method_decision(m["id"], MethodIn(keep=False), user=user)["status"] == "retirée"
    assert store.list_skills(user["id"]) == []


@pytest.mark.parametrize("family", ["code", "service", "modele"])
async def test_other_causes_never_produce_a_method(fake, user, family):
    make_run(user)
    fake.script = lambda **k: analysis(famille=family)
    await journal.night(nobody)
    assert db.val("SELECT COUNT(*) FROM methods") == 0 and journal.recurring()[0]["family"] == family


async def test_a_failure_not_analysed_is_taken_up_the_next_night(fake, user):
    make_run(user)
    fake.script = lambda **k: LLMError("indisponible")
    await journal.night(nobody)
    assert db.val("SELECT status FROM failures") == "à analyser"


# ---------------------------------------------------------------------- éprouver une routine
async def test_a_routine_tries_the_method_on_its_next_five_runs(fake, user):
    sid = db.insert("schedules", user_id=user["id"], instruction="résumé", cron="0 8 * * *", enabled=1, created_at=time.time())
    text = f"[Tâche planifiée #{sid}] résumé du matin"
    t0 = time.time() - 40000
    for i in range(5):
        make_run(user, text, status="unverified" if i else "done", at=t0 + i, schedule_id=sid)
    fake.script = lambda **k: analysis()
    await journal.night(nobody)
    m = db.one("SELECT * FROM methods")
    assert (m["status"], m["before_ok"]) == ("à l'essai", 1)

    from ely.agent.prompts import dynamic_block

    assert "Recompter" in await dynamic_block(user, text)
    assert "Recompter" not in await dynamic_block(user, "[Tâche planifiée #9999] autre")
    assert store.list_skills(user["id"]) == []  # rien d'acquis pendant l'essai
    for i in range(5):
        make_run(user, text, status="done", at=time.time() + i / 1000, schedule_id=sid)
        time.sleep(0.01)
        journal.judge_routines()
        assert db.val("SELECT status FROM methods") == ("adoptée" if i == 4 else "à l'essai")


# ---------------------------------------------------------------------- vrai rejeu, dans un autre processus
async def test_a_replay_runs_apart_and_touches_nothing_real(fake, user, monkeypatch):
    rid, _ = make_run(user, "Écris bilan.txt avec le total", tools=[("file_write", {"path": "bilan.txt"})])
    kept(user, rid)
    db.insert("failures", user_id=user["id"], run_id=rid, signal="correction", criteria='["bilan.txt contient 42"]', happened_at=time.time(), created_at=time.time())
    fid = db.val("SELECT id FROM failures")
    journal.keep_case(fid, rid)
    files = settings.user_dir(user["id"]) / "files"
    offered, marks = [], []

    def script(model, system, messages, tools):
        text = str(messages[0]["content"])
        if text.startswith("Tu notes"):
            if len(messages) == 1:
                return call("lire", path="apres/bilan.txt")
            marks.append(messages[-1]["content"])
            return json.dumps({"criteres": [{"ok": "42" in messages[-1]["content"], "constat": "lu"}]})
        if "contrôleur qualité" in text:
            return '{"done": true, "missing": ""}'
        if not tools:
            return "{}"
        offered.append({t["name"] for t in tools})
        return "Bilan écrit." if messages[-1]["role"] == "tool" else call("file_write", path="bilan.txt", content="total 42")

    fake.script = script
    runs = db.val("SELECT COUNT(*) FROM runs")
    res = await replay.play(journal.bench()[0], n=1, label="essai")
    assert (res["ok"], res["n"]) == (1, 1), res
    assert marks == ["total 42"]
    assert offered[0] <= replay.SAFE_TOOLS and "email_send" not in offered[0]
    assert not (files / "bilan.txt").exists() and db.val("SELECT COUNT(*) FROM runs") == runs
    assert not any(replay.folder("essais").iterdir())  # copie effacée après l'essai


# ---------------------------------------------------------------------- code : seulement une cause récurrente
def review(user, objective):
    rid, cid = make_run(user, objective, status="running", at=time.time() - 5)
    return ToolContext(user=user, conversation_id=cid, run_id=rid, emit=None, extra={"selfdev": True})


def test_the_weekly_review_only_changes_code_for_a_recurring_cause(user):
    from ely.scheduler import WEEKLY

    ctx = review(user, WEEKLY)
    now = time.time()
    for i in range(3):
        db.insert("failures", user_id=user["id"], run_id=9000 + i, signal="erreur", family="code", cause="Résultat coupé", happened_at=now - i * 100, created_at=now)
    assert "récurrente" in selfdev_tools.weekly_refusal(ctx, "")
    assert "récurrente" in selfdev_tools.weekly_refusal(ctx, "résultat coupé")  # trois fois, mais le même jour
    db.run("UPDATE failures SET happened_at = ? WHERE run_id = 9002", (now - 3 * 86400,))
    assert selfdev_tools.weekly_refusal(ctx, "résultat coupé") == ""
    for _ in range(2):
        db.insert("improvements", kind="code", title="x", created_at=time.time())
    assert "au plus" in selfdev_tools.weekly_refusal(ctx, "résultat coupé")
    assert selfdev_tools.weekly_refusal(review(user, "Répare le tri des e-mails"), "") == ""  # demande de l'administrateur


def test_the_report_shows_causes_scores_and_effects(user):
    from ely.selfdev import metrics

    now = time.time()
    iid = db.insert("improvements", kind="code", title="Extrait plus long", status="deployed", created_at=now - 20 * 86400)
    db.run("INSERT INTO improvement_causes VALUES (?, 'Résultat coupé')", (iid,))
    for i, days in enumerate((25, 24, 22, 10)):
        db.insert("failures", user_id=user["id"], run_id=8000 + i, signal="erreur", family="code", cause="résultat coupé", happened_at=now - days * 86400, created_at=now)
    text = metrics.report(7)
    assert "« résultat coupé » [code] : 4 tâche(s) sur 4 jour(s)" in text
    assert "3 → 1 échec(s)" in text
