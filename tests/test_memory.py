"""Mémoire : ce que l'apprentissage retient, et le ménage fait quand Ely n'est pas sollicitée."""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from conftest import last_user_text, new_conversation
from ely import auth
from ely.api.app import create_app
from ely.db import db, now
from ely.memory import store, tidy

app = create_app()


@pytest.fixture
async def client():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://ely.test") as c:
        yield c


async def login(client, email):
    r = await client.post("/api/auth/login", json={"email": email, "password": "motdepasse"})
    return {"Authorization": f"Bearer {r.json()['token']}"}


def remember(user_id: int, content: str, source: str = "auto") -> int:
    mid = db.insert("memories", user_id=user_id, content=content, source=source, created_at=now(), updated_at=now())
    db.run("INSERT INTO memories_fts(rowid, content) VALUES(?, ?)", (mid, content))
    return mid


def contents(user_id: int) -> set[str]:
    return {m["content"] for m in store.list_memories(user_id)}


async def test_a_routine_report_teaches_nothing(fake, user):
    """Le compte rendu d'une routine (« aucune facture trouvée ») ne devient ni souvenir ni compétence ; le même échange
    hors routine, si."""
    from ely.agent.runner import save_message
    from ely.memory.learner import learn_from_run

    fake.script = lambda **k: json.dumps({"profile": None, "facts": ["Aucune facture n'a été trouvée dans la boîte ce midi."],
                                          "skill": None})

    def run(channel: str) -> tuple[int, int]:
        cid = new_conversation(user)
        rid = db.insert("runs", conversation_id=cid, user_id=user["id"], status="done", objective="Nettoyage de la boîte",
                        state=json.dumps({"channel": channel}), created_at=now(), updated_at=now())
        for m in ({"role": "user", "content": "[Tâche planifiée #2] Nettoyage de la boîte mail de midi"},
                  {"role": "assistant", "content": "Boîte nettoyée : 12 messages à la corbeille, aucune facture trouvée. " * 3}):
            save_message(cid, rid, m)
        return cid, rid

    calls = len(fake.calls)
    assert await learn_from_run(user, *run("schedule")) is None
    assert len(fake.calls) == calls and not contents(user["id"])
    await learn_from_run(user, *run("web"))
    assert contents(user["id"]) == {"Aucune facture n'a été trouvée dans la boîte ce midi."}


async def test_learner_keeps_no_belief_about_vault_tokens(fake, user):
    """Tâche 588 : « •••• » pris pour un échec du coffre devenait un souvenir faux ; les vrais faits restent retenus."""
    from ely.agent.runner import save_message
    from ely.memory.learner import learn_from_run

    prompts = []
    useful = "Franck utilise Digiposte pour ses bulletins de paie, avec une double authentification."

    def learner(model, system, messages, tools):
        prompts.append(last_user_text(messages))
        return json.dumps({"profile": None, "skill": None, "facts": [
            "Saisir le jeton « [coffre:Digiposte] » dans un champ ne déclenche pas la résolution du coffre.",
            "Le jeton [Coffre:Digiposte] doit être remplacé par la valeur réelle.", useful]})

    fake.script = learner
    cid = new_conversation(user)
    rid = db.insert("runs", conversation_id=cid, user_id=user["id"], status="done", objective="Accès Digiposte",
                    state=json.dumps({"channel": "web"}), created_at=now(), updated_at=now())
    for m in ({"role": "user", "content": "Vérifie que tu peux accéder à Digiposte."},
              {"role": "assistant", "content": "Mot de passe saisi, le site demande maintenant le code à six chiffres. " * 3}):
        save_message(cid, rid, m)
    await learn_from_run(user, cid, rid)
    assert contents(user["id"]) == {useful}
    assert "de passe masqué exprès" in prompts[0]


async def test_learner_gives_local_reasoning_models_enough_output_budget(fake, user, monkeypatch):
    """En 24 h (24/12), qwen3.5-9b et qwen3.6-35b-a3b-mlx ont atteint 2500/2500 tokens en tâche mémoire puis basculé
    sur ChatGPT (4017 tokens de sortie sur la même entrée)."""
    from ely.agent.runner import save_message
    from ely.llm import registry
    from ely.memory.learner import learn_from_run

    seen = []
    real_complete = registry.complete

    async def spy(prompt, **kwargs):
        seen.append(kwargs)
        return await real_complete(prompt, **kwargs)

    monkeypatch.setattr(registry, "complete", spy)
    fake.script = lambda **k: json.dumps({"profile": None, "facts": [], "skill": None})
    cid = new_conversation(user)
    rid = db.insert("runs", conversation_id=cid, user_id=user["id"], status="done", objective="Analyse",
                    state=json.dumps({"channel": "web"}), created_at=now(), updated_at=now())
    for m in ({"role": "user", "content": "Analyse ce rapport technique détaillé."},
              {"role": "assistant", "content": "Voici l'analyse complète des points techniques demandés. " * 4}):
        save_message(cid, rid, m)
    await learn_from_run(user, cid, rid)
    assert seen and seen[0]["role"] == "local" and seen[0]["purpose"] == "memory" and seen[0]["max_tokens"] >= 6000


async def test_memory_tidy_merges_and_forgets_with_a_way_back(fake, user, client):
    uid = user["id"]
    gert = auth.create_user("gert-menage@test.fr", "Gert", "motdepasse")
    doctor = remember(uid, "Le médecin traitant de Franck est le Dr Rassinoux Texier.")
    doctolib = remember(uid, "Franck consulte le Dr Rassinoux Texier, réservable sur Doctolib.")
    report = remember(uid, "La routine de nettoyage Gmail a été exécutée le 21 octobre.")
    asked = remember(uid, "Franck préfère être tutoyé.", source="utilisateur")
    theirs = remember(gert["id"], "Gert cultive des tomates.")
    store.set_profile(uid, "### Identité\n- Franck Franck Franck")
    merged = "Médecin traitant de Franck : Dr Rassinoux Texier, rendez-vous sur Doctolib."

    def tidier(model, system, messages, tools):
        assert "tomates" not in last_user_text(messages)  # chacun sa mémoire, jamais deux comptes dans le même passage
        return json.dumps({"merge": [{"ids": [doctor, doctolib], "content": merged}],
                           "delete": [{"id": report, "reason": "compte rendu de routine"}, {"id": asked, "reason": "déjà dit"},
                                      {"id": theirs, "reason": "inutile"}],
                           "profile": "### Identité\n- Franck Ollivier"})

    fake.script = tidier
    assert await tidy.tidy(user) == {"merged": 1, "removed": 2}
    assert contents(uid) == {merged, "Franck préfère être tutoyé."}  # ce que Franck a demandé de retenir reste
    assert contents(gert["id"]) == {"Gert cultive des tomates."}
    assert store.get_profile(uid) == "### Identité\n- Franck Ollivier"
    calls = len(fake.calls)
    assert await tidy.tidy(user) is None and len(fake.calls) == calls  # rien n'a bougé depuis : pas de nouveau passage

    h = await login(client, user["email"])
    trash = {m["content"]: m for m in (await client.get("/api/memory", headers=h)).json()["trash"]}
    assert trash["La routine de nettoyage Gmail a été exécutée le 21 octobre."]["reason"] == "compte rendu de routine"
    assert {"Le médecin traitant de Franck est le Dr Rassinoux Texier.",
            "Franck consulte le Dr Rassinoux Texier, réservable sur Doctolib.", "### Identité\n- Franck Franck Franck"} <= set(trash)
    routine = trash["La routine de nettoyage Gmail a été exécutée le 21 octobre."]["id"]
    other = await login(client, "gert-menage@test.fr")
    assert not (await client.post(f"/api/memory/trash/{routine}/restore", headers=other)).json()["ok"]
    assert (await client.post(f"/api/memory/trash/{routine}/restore", headers=h)).json()["ok"]
    assert "La routine de nettoyage Gmail a été exécutée le 21 octobre." in contents(uid)
    assert any(m["content"] == "La routine de nettoyage Gmail a été exécutée le 21 octobre."
               for m in await store.search_memories(uid, "routine nettoyage Gmail"))
    old = trash["### Identité\n- Franck Franck Franck"]["id"]
    assert (await client.post(f"/api/memory/trash/{old}/restore", headers=h)).json()["ok"]
    assert store.get_profile(uid) == "### Identité\n- Franck Franck Franck"
    assert "### Identité\n- Franck Ollivier" in {m["content"] for m in store.list_trash(uid)}


async def test_memory_tidy_never_empties_a_memory_at_once(fake, user):
    ids = [remember(user["id"], f"Fait numéro {i} sur Franck, assez long pour compter.") for i in range(12)]
    fake.script = lambda **k: json.dumps({"merge": [], "delete": [{"id": i, "reason": "inutile"} for i in ids], "profile": None})
    assert await tidy.tidy(user) is None
    assert len(contents(user["id"])) == 12 and not store.list_trash(user["id"])


async def test_memory_tidy_waits_until_ely_is_idle(fake, user, monkeypatch):
    from ely import scheduler

    passes = []

    async def tidy_all():
        passes.append(1)

    monkeypatch.setattr(tidy, "tidy_all", tidy_all)
    monkeypatch.setattr(scheduler, "IDLE", 0.5)
    db.set_setting("memory_tidy_day", "")
    db.insert("runs", conversation_id=new_conversation(user), user_id=user["id"], status="done", objective="Météo",
              created_at=now(), updated_at=now())
    await scheduler.memory_tidy()
    assert not passes and db.get_setting("memory_tidy_day") == ""  # une tâche vient de finir : Ely reste disponible
    await asyncio.sleep(0.6)
    await scheduler.memory_tidy()
    await scheduler.tidying
    await scheduler.memory_tidy()
    assert passes == [1]  # un passage par jour
