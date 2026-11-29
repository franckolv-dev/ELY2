"""Non-régression des bogues trouvés en relecture."""
from __future__ import annotations

import asyncio
import json
import subprocess

import pytest
from conftest import FakeProvider, call, last_user_text, new_conversation, wait_idle
from test_agent import script, tool_results
from test_selfdev import _install

from ely.agent.runner import runner, save_message
from ely.db import db, now
from ely.llm.base import LLMError, LLMResponse
from ely.tools import TOOLS, ToolContext, execute


async def _noop(*a, **k):
    pass


async def wait_status(cid: int, status: str, timeout: float = 5) -> None:
    for _ in range(int(timeout / 0.02)):
        st = runner.states.get(cid)
        if st and st.status == status:
            return
        await asyncio.sleep(0.02)
    raise TimeoutError(status)


async def test_question_survives_graceful_restart(fake, user):
    def agent(messages, tools):
        if not tool_results(messages):
            return call("ask_user", question="Quel est ton code client ?")
        return f"Merci, {tool_results(messages)[-1]['content']}"

    fake.script = script(agent)
    cid = new_conversation(user)
    res = await runner.submit(user, cid, "Connecte-toi à mon espace client")
    await wait_status(cid, "waiting_user")
    await runner.shutdown()  # redémarrage propre (SIGTERM, auto-déploiement…)
    runner.shutting_down = False
    run = db.one("SELECT status, state FROM runs WHERE id = ?", (res["run_id"],))
    assert run["status"] == "waiting_user" and json.loads(run["state"])["pending_ask"]["question"].startswith("Quel est")
    runner.states.pop(cid, None)
    await runner.resume_all()
    await wait_status(cid, "waiting_user")
    assert runner.states[cid].ask["question"] == "Quel est ton code client ?"
    await runner.submit(user, cid, "C-42")
    await wait_idle(cid)
    last = json.loads(db.one("SELECT data FROM messages WHERE conversation_id = ? ORDER BY id DESC LIMIT 1", (cid,))["data"])
    assert "C-42" in last["content"]


async def test_scheduled_message_is_not_taken_as_an_answer(fake, user):
    def agent(messages, tools):
        if not tool_results(messages):
            return call("ask_user", question="Quelle couleur ?")
        return "ok " + tool_results(messages)[-1]["content"]

    fake.script = script(agent)
    cid = new_conversation(user)
    await runner.submit(user, cid, "Choisis une couleur avec moi")
    await wait_status(cid, "waiting_user")
    res = await runner.submit(user, cid, "[Tâche planifiée #9] Rappel", kind="scheduled")
    assert res["mode"] == "queued" and runner.states[cid].status == "waiting_user"
    await runner.submit(user, cid, "Bleu")
    await wait_idle(cid)
    answers = [m for m in db.all("SELECT data FROM messages WHERE conversation_id = ? AND role = 'tool'", (cid,))]
    assert "Bleu" in json.loads(answers[0]["data"])["content"]


async def test_two_questions_in_one_turn_are_asked_one_after_the_other(fake, user):
    def agent(messages, tools):
        if not tool_results(messages):
            return LLMResponse(text="", tool_calls=[call("ask_user", question="Prénom ?").tool_calls[0],
                                                    call("ask_user", question="Nom ?").tool_calls[0]])
        return "Merci : " + " / ".join(r["content"] for r in tool_results(messages))

    fake.script = script(agent)
    cid = new_conversation(user)
    await runner.submit(user, cid, "Présente-toi à moi en me demandant mon identité")
    await wait_status(cid, "waiting_user")
    first = runner.states[cid].ask["question"]
    await runner.submit(user, cid, "Franck" if first == "Prénom ?" else "Olivier")
    await asyncio.sleep(0.1)
    await wait_status(cid, "waiting_user")
    second = runner.states[cid].ask["question"]
    assert {first, second} == {"Prénom ?", "Nom ?"}
    await runner.submit(user, cid, "Olivier" if second == "Nom ?" else "Franck")
    await wait_idle(cid)
    last = json.loads(db.one("SELECT data FROM messages WHERE conversation_id = ? ORDER BY id DESC LIMIT 1", (cid,))["data"])
    assert "Franck" in last["content"] and "Olivier" in last["content"]


async def test_context_overflow_is_compacted_not_fatal(fake, user):
    state = {"n": 0}

    def fn(model, system, messages, tools):
        if "contrôleur qualité" in last_user_text(messages) or "Donne un titre" in last_user_text(messages):
            return script(lambda m, t: "")(model, system, messages, tools)
        state["n"] += 1
        if state["n"] == 1:
            return LLMError("prompt is too long", kind="context", status=400)
        return "Réponse après compaction."

    fake.script = fn
    cid = new_conversation(user)
    res = await runner.submit(user, cid, "Résume notre échange")
    await wait_idle(cid)
    assert db.val("SELECT status FROM runs WHERE id = ?", (res["run_id"],)) == "done"


async def test_slow_verification_does_not_hold_the_task(fake, user, monkeypatch):
    """Contrôleur sur un petit modèle local qui réfléchit jusqu'à sa limite : la réponse déjà donnée est rendue
    après le délai, sans second essai, au lieu de garder la tâche « en cours » plus de 3 minutes. Faute de verdict,
    la tâche est « terminée sans confirmation » (audit ARC-01)."""
    from ely.agent import loop

    calls = []
    answer = script(lambda m, t: "Demain à Béziers : ciel couvert, 15 à 24 °C.")

    async def fn(model, system, messages, tools):
        if "contrôleur qualité" in last_user_text(messages):
            calls.append(model)
            await asyncio.sleep(30)
            return '{"done": false, "missing": "x"}'
        return answer(model, system, messages, tools)

    monkeypatch.setattr(loop, "VERIFY_DEADLINE", 0.3)
    fake.script = fn
    cid = new_conversation(user)
    res = await runner.submit(user, cid, "Quelle est la météo demain à Béziers ?")
    await wait_idle(cid, timeout=5)
    assert db.val("SELECT status FROM runs WHERE id = ?", (res["run_id"],)) == "unverified"
    last = json.loads(db.val("SELECT data FROM messages WHERE conversation_id = ? ORDER BY id DESC LIMIT 1", (cid,)))
    assert last["content"].startswith("Demain à Béziers")
    assert len(calls) == 1


async def test_a_slow_local_verifier_hands_the_verdict_to_the_next_model(fake, user, monkeypatch):
    """Tâches 400 à 403 : qwen3.5-9b (LM Studio, rôle fast) réfléchissait au-delà du délai à chaque vérification,
    toutes les routines finissaient « sans confirmation ». Le modèle suivant rend le verdict, et le local lent
    n'est plus attendu à la vérification suivante."""
    from ely.agent import loop
    from ely.llm import registry

    local = FakeProvider("lmstudio")
    verifiers = []

    async def slow(model, system, messages, tools):
        verifiers.append(model)
        await asyncio.sleep(30)
        return '{"done": true, "missing": ""}'

    def agent(model, system, messages, tools):
        if "contrôleur qualité" in last_user_text(messages):
            verifiers.append(model)
            return '{"done": true, "missing": ""}'
        return "Demain à Béziers : ciel couvert, 15 à 24 °C."

    local.script = slow
    registry.providers["lmstudio"] = local
    registry.catalog["lmstudio"] = local.models
    registry.status["lmstudio"] = "ok (2 modèles)"
    db.set_setting("model_fast", "lmstudio:fast")
    monkeypatch.setattr(loop, "VERIFY_DEADLINE", 0.3)
    fake.script = agent
    for _ in range(2):
        cid = new_conversation(user)
        res = await runner.submit(user, cid, "Quelle est la météo demain à Béziers ?")
        await wait_idle(cid, timeout=5)
        assert db.val("SELECT status FROM runs WHERE id = ?", (res["run_id"],)) == "done"
    assert verifiers == ["fast", "agent", "agent"]


async def test_a_slow_local_verifier_skips_the_slow_local_main_model(fake, user, monkeypatch):
    """Tâches 429 à 432 : le contrôleur local (fast) dépassait le délai, le relais allait au modèle principal, local et
    aussi lent sur la même machine, et la vérification était abandonnée sans jamais joindre le modèle distant :
    quatre tâches sur six « sans confirmation ». Le verdict vient du premier modèle distant de la chaîne."""
    from ely.agent import loop
    from ely.llm import registry

    local = FakeProvider("lmstudio")
    verifiers = []

    async def slow_verifier(model, system, messages, tools):
        if "contrôleur qualité" in last_user_text(messages):
            verifiers.append(f"lmstudio:{model}")
            await asyncio.sleep(30)
            return '{"done": true, "missing": ""}'
        return "Demain à Béziers : ciel couvert, 15 à 24 °C."

    def remote(model, system, messages, tools):
        if "contrôleur qualité" in last_user_text(messages):
            verifiers.append(f"fake:{model}")
        return '{"done": true, "missing": ""}'

    local.script = slow_verifier
    registry.providers["lmstudio"] = local
    registry.catalog["lmstudio"] = local.models
    registry.status["lmstudio"] = "ok (2 modèles)"
    db.set_setting("model_main", "lmstudio:agent")
    db.set_setting("model_fast", "lmstudio:fast")
    db.set_setting("model_strong", "fake:agent")
    monkeypatch.setattr(loop, "VERIFY_DEADLINE", 0.3)
    fake.script = remote
    cid = new_conversation(user)
    res = await runner.submit(user, cid, "Quelle est la météo demain à Béziers ?")
    await wait_idle(cid, timeout=5)
    assert db.val("SELECT status FROM runs WHERE id = ?", (res["run_id"],)) == "done"
    assert verifiers == ["lmstudio:fast", "fake:agent"]


async def test_slow_local_verifier_uses_configured_remote_strong_even_with_local_fallbacks(fake, user, monkeypatch):
    """Tâches 434 à 437 : model_fallbacks pointait vers un seul modèle local (qwen3.5-9b) tandis que model_fast
    échouait à charger et model_strong (distant) était configuré. La chaîne de fast n'avait aucun modèle distant,
    donc toutes les tâches finissaient « sans confirmation ». Le relais joint le modèle distant déjà configuré,
    et les vérifications suivantes ne réattendent plus les modèles locaux pénalisés."""
    from ely.agent import loop
    from ely.llm import registry
    from ely.llm.base import ModelInfo

    local = FakeProvider("lmstudio")
    local.models.append(ModelInfo("lmstudio", "fallback", "Fallback", context=64000))
    verifiers = []

    async def broken_or_slow(model, system, messages, tools):
        if "contrôleur qualité" in last_user_text(messages):
            verifiers.append(f"lmstudio:{model}")
            if model == "fast":
                raise LLMError("Failed to load model", retryable=False, kind="invalid_request")
            await asyncio.sleep(30)
            return '{"done": true, "missing": ""}'
        return "Système opérationnel."

    def remote(model, system, messages, tools):
        if "contrôleur qualité" in last_user_text(messages):
            verifiers.append(f"fake:{model}")
        return '{"done": true, "missing": ""}'

    local.script = broken_or_slow
    registry.providers["lmstudio"] = local
    registry.catalog["lmstudio"] = local.models
    registry.status["lmstudio"] = "ok (3 modèles)"
    db.set_setting("model_main", "lmstudio:agent")
    db.set_setting("model_fast", "lmstudio:fast")
    db.set_setting("model_fallbacks", "lmstudio:fallback")
    db.set_setting("model_strong", "fake:agent")
    monkeypatch.setattr(loop, "VERIFY_DEADLINE", 0.3)
    fake.script = remote
    for _ in range(2):
        cid = new_conversation(user)
        res = await runner.submit(user, cid, "Essai")
        await wait_idle(cid, timeout=5)
        assert db.val("SELECT status FROM runs WHERE id = ?", (res["run_id"],)) == "done"
    assert verifiers == ["lmstudio:fast", "lmstudio:fallback", "fake:agent", "fake:agent"]


async def test_failed_compaction_does_not_retry_at_every_step(fake, user, monkeypatch):
    """Tâches 436 et 438 : quand le résumeur renvoyait vide, compact() retentait à chaque tour de boucle,
    perdant 2 à 4 minutes par étape. Après un échec, compact() attend avant de réessayer (sauf force=True)."""
    from ely.agent.loop import AgentLoop
    from ely.config import settings
    from ely.llm import registry

    calls = []
    local = FakeProvider("lmstudio")

    def empty_summary(model, system, messages, tools):
        calls.append(model)
        return LLMResponse(text="", stop_reason="length")

    local.script = empty_summary
    monkeypatch.setattr(settings, "context_soft_limit", 1000)
    monkeypatch.setattr(registry, "stalled", {})
    registry.providers = {"lmstudio": local}
    registry.catalog = {"lmstudio": local.models}
    registry.status = {"lmstudio": "ok (2 modèles)"}
    db.set_setting("model_main", "lmstudio:agent")
    db.set_setting("model_fast", "lmstudio:fast")
    db.set_setting("model_fallbacks", "lmstudio:agent")
    db.set_setting("model_strong", "auto")
    cid = new_conversation(user)
    run_id = db.insert("runs", conversation_id=cid, user_id=user["id"], status="running", objective="x", state="{}",
                       created_at=now(), updated_at=now())
    loop = AgentLoop(runner, runner.state(cid, user["id"]), run_id, user)
    history = [
        {"role": "user", "content": "a" * 3_000},
        {"role": "assistant", "content": "b" * 3_000},
        {"role": "user", "content": "c" * 3_000},
        {"role": "assistant", "content": "d" * 3_000},
        {"role": "user", "content": "suite"},
    ]
    await loop.compact(history)
    assert len(calls) == 2  # fast puis agent, jamais de rebouclage sur le même modèle vide
    await loop.compact(history)
    await loop.compact(history)
    assert len(calls) == 2  # pas de nouvelle tentative aux tours suivants
    await loop.compact(history, force=True)
    assert len(calls) > 2  # un vrai débordement de contexte (force=True) réessaie quand même


async def test_mac_stays_awake_only_while_a_task_works(fake, user, monkeypatch):
    """Tâche 351 : le Mac s'est mis en veille en plein résumé matinal, figé de 9 h 04 à 11 h 16. Une tâche qui
    travaille retient la veille ; une question en attente de réponse et la fin de la tâche la libèrent."""
    from ely.agent import runner as runner_mod

    launched, stopped = [], []

    class Caffeinate:
        def __init__(self, cmd):
            launched.append(cmd)
            self.code = None

        def poll(self):
            return self.code

        def terminate(self):
            self.code = 0
            stopped.append(True)

    monkeypatch.setattr(runner_mod, "CAFFEINATE", "/usr/bin/caffeinate")
    monkeypatch.setattr(runner_mod, "Popen", Caffeinate)
    release = asyncio.Event()

    async def fn(model, system, messages, tools):
        text = last_user_text(messages)
        if "contrôleur qualité" in text or "Donne un titre" in text:
            return '{"done": true, "missing": ""}'
        if not tool_results(messages):
            await release.wait()
            return call("ask_user", question="Quel compte ?")
        return "Résumé envoyé."

    fake.script = fn
    cid = new_conversation(user)
    await runner.submit(user, cid, "Fais mon résumé du matin")
    await asyncio.sleep(0.05)
    assert len(launched) == 1 and launched[0][:3] == ["/usr/bin/caffeinate", "-i", "-w"] and not stopped
    release.set()
    await wait_status(cid, "waiting_user")
    assert len(stopped) == 1
    await runner.submit(user, cid, "Gmail")
    await wait_idle(cid)
    assert len(launched) == 2 and len(stopped) == 2 and runner.awake is None


async def test_controller_is_told_not_to_demand_a_checkout(fake, user):
    """Pour une comparaison de prix, le contrôleur avait exigé que l'offre soit « vérifiée dans le panier » : l'agent a
    créé un compte Cdiscount, saisi date de naissance, adresse et téléphone et atteint la page de paiement."""
    prompts = []

    async def fn(model, system, messages, tools):
        text = last_user_text(messages)
        if "contrôleur qualité" in text:
            prompts.append(text)
            return '{"done": true, "missing": ""}'
        return "Lefant M310 : 99,99 € sur Cdiscount (vendeur Lefant robotics, livraison gratuite)."

    fake.script = fn
    cid = new_conversation(user)
    res = await runner.submit(user, cid, "Trouve le prix le plus avantageux du robot aspirateur Lefant, sur Cdiscount aussi")
    await wait_idle(cid, timeout=5)
    assert db.val("SELECT status FROM runs WHERE id = ?", (res["run_id"],)) == "done"
    assert len(prompts) == 1
    rule = " ".join(prompts[0].lower().split())
    assert "panier" in rule and "création de compte" in rule and "données personnelles" in rule
    assert "comparaison de prix" in rule and "sans passer par le panier" in rule


async def test_compaction_never_orphans_a_tool_result(fake, user):
    from ely.agent.loop import AgentLoop

    fake.script = script(lambda m, t: "Résumé.")
    cid = new_conversation(user)
    run_id = db.insert("runs", conversation_id=cid, user_id=user["id"], status="running", objective="x", state="{}",
                       created_at=now(), updated_at=now())
    loop = AgentLoop(runner, runner.state(cid, user["id"]), run_id, user)
    history = [
        {"role": "user", "content": "début"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "t1", "name": "web_search", "arguments": {}}]},
        {"role": "tool", "tool_call_id": "t1", "name": "web_search", "content": "r" * 500},
        {"role": "user", "content": "x" * 400_000},  # énorme message final
    ]
    await loop.compact(history, force=True)
    for i, m in enumerate(history):
        if m["role"] == "tool":
            assert history[i - 1].get("tool_calls"), "résultat d'outil sans son appel"


async def test_resume_after_final_answer_goes_straight_to_verification(fake, user):
    cid = new_conversation(user)
    m1 = save_message(cid, None, {"role": "user", "content": "Donne-moi la capitale du Pérou"}, user["id"])
    run_id = db.insert("runs", conversation_id=cid, user_id=user["id"], status="running", objective="Donne-moi la capitale du Pérou",
                       state=json.dumps({"start_message": m1}), created_at=now(), updated_at=now())
    db.run("UPDATE messages SET run_id = ? WHERE id = ?", (run_id, m1))
    save_message(cid, run_id, {"role": "assistant", "content": "Lima.", "model": "fake:agent"}, user["id"])

    def agent(messages, tools):
        raise AssertionError("le modèle ne doit pas être rappelé sur sa propre réponse")

    fake.script = script(agent)
    await runner.resume_all()
    await wait_idle(cid)
    assert db.val("SELECT status FROM runs WHERE id = ?", (run_id,)) == "done"


async def test_empty_replies_do_not_spin_forever(fake, user):
    fake.script = script(lambda m, t: LLMResponse(text=""))
    cid = new_conversation(user)
    res = await runner.submit(user, cid, "Fais quelque chose d'utile")
    await wait_idle(cid)
    assert db.val("SELECT status FROM runs WHERE id = ?", (res["run_id"],)) == "error"
    assert sum(1 for c in fake.calls if c["model"] == "agent") <= 3


async def test_verifier_sees_actions_even_after_compaction(fake, user):
    """Le contrôleur lit les actions depuis la base : une compaction ne les lui cache pas."""
    seen = {}

    def fn(model, system, messages, tools):
        text = last_user_text(messages)
        if "contrôleur qualité" in text:
            seen["log"] = text
            return '{"done": true}'
        return script(lambda m, t: call("contacts_save", name="Zoé") if not tool_results(m) else "Ajoutée.")(model, system, messages, tools)

    fake.script = fn
    cid = new_conversation(user)
    await runner.submit(user, cid, "Ajoute Zoé à mes contacts")
    await wait_idle(cid)
    assert "contacts_save" in seen["log"]


@pytest.fixture
def dev_ctx(user):
    return ToolContext(user=user, conversation_id=new_conversation(user), run_id=0, emit=_noop, extra={"selfdev": True})


async def test_rejected_plugin_leaves_no_tool_behind(dev_ctx):
    code = '''from ely.tools import ToolResult, tool

@tool("fantome", "outil de test", {})
async def fantome(ctx):
    return ToolResult("boo")

async def selftest():
    raise RuntimeError("ne marche pas")
'''
    r = await _install(dev_ctx, "fantome", code)
    assert r.is_error and "fantome" not in TOOLS


async def test_plugin_overriding_another_plugin_is_restored(dev_ctx):
    """Un plugin peut remplacer l'outil d'un autre plugin (jamais un outil du cœur) ; désactivé, il rend la place."""
    code = '''from ely.tools import ToolResult, tool

@tool("meteo_locale", "{0}", {{"location": {{"type": "string"}}}}, ["location"])
async def meteo_locale(ctx, location):
    return ToolResult("{0}")
'''
    r = await _install(dev_ctx, "meteo1", code.format("nuageux"))
    assert not r.is_error, r.content
    original = TOOLS["meteo_locale"]
    r = await _install(dev_ctx, "meteo2", code.format("toujours beau"))
    assert not r.is_error and (await execute(dev_ctx, "meteo_locale", {"location": "Poitiers"})).content == "toujours beau"
    await execute(dev_ctx, "ely_plugin", {"action": "disable", "name": "meteo2"})
    assert TOOLS["meteo_locale"] is original
    await execute(dev_ctx, "ely_plugin", {"action": "disable", "name": "meteo1"})
    assert "meteo_locale" not in TOOLS


async def test_cancelled_shell_kills_the_whole_process_group(user):
    ctx = ToolContext(user=user, conversation_id=new_conversation(user), run_id=0, emit=_noop)
    import random

    marker = f"3{random.randint(100, 999)}.{random.randint(10, 99)}"

    def sleepers() -> list[str]:
        ps = subprocess.run(["ps", "-eo", "pid=,args="], capture_output=True, text=True).stdout.splitlines()
        return [line for line in ps if line.split(None, 1)[-1].strip() == f"sleep {marker}"]

    task = asyncio.create_task(execute(ctx, "run_shell", {"command": f"sleep {marker} & sleep {marker}; wait"}))
    await asyncio.sleep(0.6)
    assert len(sleepers()) == 2
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.3)
    assert not sleepers(), f"processus restants : {sleepers()}"


async def test_utc_times_are_converted_to_the_user_timezone(user):
    ctx = ToolContext(user=user, conversation_id=new_conversation(user), run_id=0, emit=_noop)
    await execute(ctx, "calendar_add", {"title": "Appel UTC", "start": "2030-03-04T09:00:00Z"})
    ev = db.one("SELECT start FROM events WHERE user_id = ? AND title = 'Appel UTC'", (user["id"],))
    assert ev["start"] == "2030-03-04T10:00"  # Paris = UTC+1 en mars


async def test_deleting_a_user_does_not_break_search_index(user):
    from ely import auth
    from ely.memory.store import purge_user_index

    other = auth.create_user("jetable@x.fr", "Jetable", "motdepasse")
    ocid = new_conversation(other)
    for i in range(3):
        save_message(ocid, None, {"role": "user", "content": f"message jetable {i}"}, other["id"])
    purge_user_index(other["id"])
    db.run("DELETE FROM users WHERE id = ?", (other["id"],))
    cid = new_conversation(user)
    for i in range(3):
        save_message(cid, None, {"role": "user", "content": f"nouveau message {i}"}, user["id"])  # ne doit pas lever


async def test_worktree_is_reset_after_a_rollback(dev_ctx, tmp_path, monkeypatch):
    from ely.selfdev import pipeline

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.py").write_text("A = 'GOOD'\n")
    for cmd in (["git", "init", "-q", "-b", "main"], ["git", "add", "-A"], ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"]):
        subprocess.run(cmd, cwd=repo, check=True)
    monkeypatch.setattr(pipeline, "ROOT", repo)
    monkeypatch.setattr(pipeline, "WORKTREE", tmp_path / "wt")
    good = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True).stdout.strip()
    await pipeline.prepare()
    (tmp_path / "wt" / "a.py").write_text("A = 'BAD'\n")
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "bad"], cwd=tmp_path / "wt", check=True)
    subprocess.run(["git", "merge", "-q", "--ff-only", "ely-self"], cwd=repo, check=True)
    subprocess.run(["git", "reset", "-q", "--keep", good], cwd=repo, check=True)  # retour arrière du lanceur
    await pipeline.ensure_session()
    assert (tmp_path / "wt" / "a.py").read_text() == "A = 'GOOD'\n"


async def test_stale_worktree_catches_up_with_the_active_version_unless_work_is_in_progress(dev_ctx, tmp_path, monkeypatch):
    """26 et 27/10 : la version active avait avancé (améliorations fusionnées sur GitHub puis mises à jour) mais la copie
    de travail restait sur l'ancienne base ; le déploiement était refusé pour « tests disparus ». Une copie en retard
    sans travail en cours repart de la version active ; un travail en cours est conservé."""
    from ely.selfdev import pipeline

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.py").write_text("A = 1\n")
    for cmd in (["git", "init", "-q", "-b", "main"], ["git", "add", "-A"], ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"]):
        subprocess.run(cmd, cwd=repo, check=True)
    monkeypatch.setattr(pipeline, "ROOT", repo)
    monkeypatch.setattr(pipeline, "WORKTREE", tmp_path / "wt")
    await pipeline.prepare()
    (repo / "tests").mkdir()
    (repo / "tests" / "test_new.py").write_text("def test_new():\n    assert True\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "nouveau test"], cwd=repo, check=True)

    await pipeline.ensure_session()
    assert (tmp_path / "wt" / "tests" / "test_new.py").exists()

    (repo / "a.py").write_text("A = 2\n")
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "suite"], cwd=repo, check=True)
    (tmp_path / "wt" / "a.py").write_text("A = 'en cours'\n")
    await pipeline.ensure_session()
    assert (tmp_path / "wt" / "a.py").read_text() == "A = 'en cours'\n"


async def test_scheduled_task_starts_apart_while_another_is_still_running(fake, user):
    """30/09 : la routine du matin est restée bloquée et celle de midi, programmée dans la même conversation, s'y est
    greffée au lieu de s'exécuter. Une tâche planifiée qui tombe pendant qu'une autre tourne démarre à part."""
    import time

    from ely.scheduler import run_due_schedules

    morning_may_finish = asyncio.Event()

    async def script(model, system, messages, tools):
        text = last_user_text(messages)
        if "contrôleur qualité" in text:
            return '{"done": true, "missing": ""}'
        if "mémoire d'Ely" in text or "Donne un titre" in text or "Résume cet échange" in text:
            return '{"profile": null, "facts": [], "skill": null}'
        if "Routine du matin" in text:
            await morning_may_finish.wait()  # modèle qui ne répond pas
        return "Fait."

    fake.script = script
    cid = new_conversation(user)
    db.insert("schedules", user_id=user["id"], conversation_id=cid, instruction="Routine du matin", cron="0 9 * * *",
                        next_run=time.time() - 1, enabled=1, created_at=now())
    await run_due_schedules()
    await asyncio.sleep(0.2)
    noon = db.insert("schedules", user_id=user["id"], conversation_id=cid, instruction="Routine de midi", cron="0 12 * * *",
                     next_run=time.time() - 1, enabled=1, created_at=now())
    await run_due_schedules()
    run = None
    for _ in range(100):
        await asyncio.sleep(0.05)
        run = db.one("SELECT * FROM runs WHERE objective LIKE ? ORDER BY id DESC LIMIT 1", (f"[Tâche planifiée #{noon}]%",))
        if run and run["status"] == "done":
            break
    assert run and run["status"] == "done" and run["conversation_id"] != cid  # midi s'est fait, à part
    morning_run = db.one("SELECT * FROM runs WHERE conversation_id = ? ORDER BY id LIMIT 1", (cid,))
    assert morning_run["status"] == "running" and "Routine de midi" not in morning_run["objective"]
    morning_may_finish.set()
    await wait_idle(cid)
    assert db.val("SELECT status FROM runs WHERE id = ?", (morning_run["id"],)) == "done"
    assert db.one("SELECT conversation_id FROM schedules WHERE id = ?", (noon,))["conversation_id"] == cid  # la tâche garde sa conversation


def _push_service(handler):
    """Faux service de notifications push (celui du navigateur), dans un fil à part comme le vrai envoi."""
    import socket
    import threading
    import time as _time

    import uvicorn
    from starlette.applications import Starlette
    from starlette.responses import Response
    from starlette.routing import Route

    got = []

    async def push(request):
        got.append(dict(request.headers))
        await handler()
        return Response(status_code=201)

    app = Starlette(routes=[Route("/push/{sid}", push, methods=["POST"])])

    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    threading.Thread(target=srv.run, daemon=True).start()
    while not srv.started:
        _time.sleep(0.05)
    return srv, f"http://127.0.0.1:{port}/push/abc", got


def _subscription(endpoint: str) -> dict:
    import base64
    import os

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    pub = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()
    return {"endpoint": endpoint, "keys": {"p256dh": b64(pub), "auth": b64(os.urandom(16))}}


async def test_push_notifications_really_leave(monkeypatch):
    """La clé VAPID d'Ely est en PEM : les notifications push échouaient toutes en silence. Elles partent, signées,
    et un service de notification muet ne bloque pas plus de quelques secondes."""
    import time as _time

    from ely import notify

    async def fine():
        pass

    srv, endpoint, got = _push_service(fine)
    try:
        status = await asyncio.to_thread(notify._push_sync, _subscription(endpoint), {"title": "Ely", "body": "Test"}, notify.vapid_keys())
        assert status == 201 and len(got) == 1 and got[0]["authorization"].startswith("vapid ")
    finally:
        srv.should_exit = True

    async def silent():
        await asyncio.sleep(30)

    monkeypatch.setattr(notify, "PUSH_TIMEOUT", 1)
    srv, endpoint, got = _push_service(silent)
    try:
        started = _time.monotonic()
        status = await asyncio.to_thread(notify._push_sync, _subscription(endpoint), {"title": "Ely"}, notify.vapid_keys())
        assert status == 0 and _time.monotonic() - started < 5
    finally:
        srv.should_exit = True


async def test_a_broken_local_model_is_not_waited_for_at_every_call(fake, user):
    """LM Studio relancé sans ses modèles (« Model is unloaded ») : le premier appel bascule sur le modèle suivant, et
    les suivants (titres, vérifications, compactions) ne l'attendent plus pendant dix minutes."""
    from conftest import FakeProvider

    from ely.llm import registry
    from ely.llm.base import ModelInfo

    local = FakeProvider("lmstudio")
    local.models = [ModelInfo(id="qwen3.5-4b-mlx", provider="lmstudio", context=32000, loaded=True)]
    tried = []

    def unloaded(**kw):
        tried.append(kw["model"])
        return LLMError("{'message': 'Model is unloaded.'}")

    local.script = unloaded
    registry.providers["lmstudio"] = local
    registry.catalog["lmstudio"] = local.models
    registry.status["lmstudio"] = "ok (1 modèles)"
    db.set_setting("model_fast", "lmstudio:qwen3.5-4b-mlx")
    fake.script = lambda **kw: "Réponse du modèle suivant."
    for _ in range(3):
        assert await registry.complete("Donne un titre à cette conversation", role="fast") == "Réponse du modèle suivant."
    assert tried == ["qwen3.5-4b-mlx"]
