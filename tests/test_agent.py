"""La boucle d'agent : action réelle, contrôle d'objectif, questions, messages en cours de route, reprise, repli."""
from __future__ import annotations

import asyncio
import json
import time

from conftest import call, last_user_text, new_conversation, wait_idle

from ely.agent.runner import runner
from ely.config import settings
from ely.db import db, now
from ely.llm.base import LLMError, LLMResponse


def script(agent, verdicts=None):
    """Aiguille les appels : contrôleur, titre, mémoire → réponses fixes ; le reste → agent()."""
    verdicts = list(verdicts or [])

    def fn(model, system, messages, tools):
        text = last_user_text(messages)
        if "contrôleur qualité" in text:
            v = verdicts.pop(0) if verdicts else {"done": True, "missing": ""}
            return json.dumps(v)
        if "Donne un titre" in text:
            return "Titre de test"
        if "mémoire d'Ely" in text:
            return '{"profile": "## Identité\\n- Prénom : Franck", "facts": ["Franck aime le café serré"], "skill": null}'
        if "Résume cet échange" in text:
            return "Résumé."
        return agent(messages, tools)

    return fn


def tool_results(messages):
    return [m for m in messages if m["role"] == "tool"]


async def test_action_is_really_performed(fake, user):
    def agent(messages, tools):
        assert "contacts_save" in [t["name"] for t in tools]
        if not tool_results(messages):
            return call("contacts_save", name="Jean Dupont", phone="0601020304")
        return "C'est fait : Jean Dupont est dans tes contacts."

    fake.script = script(agent)
    cid = new_conversation(user)
    res = await runner.submit(user, cid, "Ajoute Jean Dupont 0601020304 à mes contacts")
    assert res["mode"] == "started"
    await wait_idle(cid)
    assert db.one("SELECT * FROM contacts WHERE user_id = ? AND name = 'Jean Dupont'", (user["id"],))
    run = db.one("SELECT * FROM runs WHERE id = ?", (res["run_id"],))
    assert run["status"] == "done" and run["steps"] == 1
    roles = [json.loads(m["data"])["role"] for m in db.all("SELECT data FROM messages WHERE conversation_id = ? ORDER BY id", (cid,))]
    assert roles == ["user", "assistant", "tool", "assistant"]


async def test_controller_forces_agent_to_continue(fake, user):
    """Le modèle dit « je vais le faire » sans agir : le contrôleur le relance jusqu'à l'action réelle."""
    def agent(messages, tools):
        controls = [m for m in messages if m["role"] == "user" and "Contrôle automatique" in str(m["content"])]
        if not controls:
            return "Je vais ajouter ce rendez-vous à ton agenda."
        if not tool_results(messages):
            return call("calendar_add", title="Dentiste", start="2030-03-04T10:00")
        return "Rendez-vous ajouté le 4 mars à 10 h."

    fake.script = script(agent, verdicts=[{"done": False, "missing": "le rendez-vous n'a pas été ajouté"}, {"done": True}])
    cid = new_conversation(user)
    await runner.submit(user, cid, "Ajoute un rendez-vous chez le dentiste le 4 mars 2030 à 10h")
    await wait_idle(cid)
    assert db.one("SELECT * FROM events WHERE user_id = ? AND title = 'Dentiste'", (user["id"],))
    datas = [json.loads(m["data"]) for m in db.all("SELECT data FROM messages WHERE conversation_id = ? ORDER BY id", (cid,))]
    assert any(d.get("kind") == "control" for d in datas)
    assert datas[-1]["content"].startswith("Rendez-vous ajouté")


async def test_verifier_knows_today_date(fake, user):
    """Le contrôleur juge « nous serons le … » d'après la date du jour, comme l'agent, pas d'après ses connaissances."""
    from ely.agent.prompts import today_text

    prompts = []

    def fn(model, system, messages, tools):
        text = last_user_text(messages)
        if "contrôleur qualité" in text:
            prompts.append(text)
        return script(lambda m, t: "Dans 25 jours, nous serons le 27 octobre.")(model, system, messages, tools)

    fake.script = fn
    cid = new_conversation(user)
    await runner.submit(user, cid, "Quelle date serons-nous dans 25 jours ?")
    await wait_idle(cid)
    assert prompts and today_text(user).split(", il est")[0] in prompts[0]


async def test_user_only_blocker_is_accepted_without_relaunch(fake, user):
    """Compte Google à reconnecter : le contrôleur sait qu'un tel blocage se signale, il ne relance pas l'agent."""
    def fn(model, system, messages, tools):
        text = last_user_text(messages)
        if "contrôleur qualité" in text:
            accepted = "seul l'utilisateur peut lever" in text and "invalid_grant" in text
            return json.dumps({"done": accepted, "missing": "" if accepted else "reconnecter Google"})
        return script(lambda m, t: "Accès Google expiré (invalid_grant) : reconnectez le compte dans Réglages → Connexions → Google.")(
            model, system, messages, tools)

    fake.script = fn
    cid = new_conversation(user)
    res = await runner.submit(user, cid, "Nettoie ma boîte Gmail")
    await wait_idle(cid)
    run = db.one("SELECT * FROM runs WHERE id = ?", (res["run_id"],))
    datas = [json.loads(m["data"]) for m in db.all("SELECT data FROM messages WHERE conversation_id = ? ORDER BY id", (cid,))]
    assert run["status"] == "done" and not any(d.get("kind") == "control" for d in datas)


async def test_no_endless_loop_without_progress(fake, user):
    """Relances sans progrès : la réponse est rendue, mais la tâche n'est pas présentée comme réussie (statut, réserve
    dite à la personne) et n'apprend aucune procédure."""
    fake.script = script(lambda m, t: "Impossible.", verdicts=[{"done": False, "missing": "aucune table n'est réservée"}] * 20)
    cid = new_conversation(user)
    res = await runner.submit(user, cid, "Réserve-moi une table au restaurant ce soir")
    await wait_idle(cid)
    run = db.one("SELECT * FROM runs WHERE id = ?", (res["run_id"],))
    assert run["status"] == "unverified"
    assert json.loads(run["state"])["no_progress"] == 3
    last = json.loads(db.val("SELECT data FROM messages WHERE conversation_id = ? ORDER BY id DESC LIMIT 1", (cid,)))
    assert last["kind"] == "note" and "pas pu confirmer" in last["content"] and "aucune table n'est réservée" in last["content"]


async def test_a_verdict_written_as_text_is_still_a_refusal(fake, user):
    """« "done": "false" » écrit en texte par le contrôleur est un refus, pas une validation ; un contrôleur muet laisse
    la réponse arriver, sans confirmer la tâche."""
    def agent(messages, tools):
        if not tool_results(messages) and not any("Contrôle automatique" in str(m["content"]) for m in messages if m["role"] == "user"):
            return "Je vais l'ajouter."
        if not tool_results(messages):
            return call("contacts_save", name="Lucie Martin", phone="0611223344")
        return "Lucie Martin est dans vos contacts."

    fake.script = script(agent, verdicts=[{"done": "false", "missing": "le contact n'est pas enregistré"}, {"done": "true"}])
    cid = new_conversation(user)
    res = await runner.submit(user, cid, "Ajoute Lucie Martin 0611223344 à mes contacts")
    await wait_idle(cid)
    assert db.one("SELECT * FROM contacts WHERE user_id = ? AND name = 'Lucie Martin'", (user["id"],))
    assert db.val("SELECT status FROM runs WHERE id = ?", (res["run_id"],)) == "done"

    fake.script = script(lambda m, t: "Voici le résumé demandé.", verdicts=[{"verdict": "ok"}] * 4)
    res = await runner.submit(user, cid, "Résume-moi les nouvelles de la semaine")
    await wait_idle(cid)
    assert db.val("SELECT status FROM runs WHERE id = ?", (res["run_id"],)) == "unverified"


async def test_ask_user_waits_for_answer(fake, user):
    def agent(messages, tools):
        results = tool_results(messages)
        if not results:
            return call("ask_user", question="Quel code as-tu reçu par SMS ?")
        return f"Code utilisé : {results[-1]['content']}"

    fake.script = script(agent)
    cid = new_conversation(user)
    await runner.submit(user, cid, "Connecte-toi à mon compte")
    for _ in range(100):
        await asyncio.sleep(0.02)
        if runner.states[cid].status == "waiting_user":
            break
    st = runner.states[cid]
    assert st.status == "waiting_user" and "SMS" in st.ask["question"]
    res = await runner.submit(user, cid, "482913")
    assert res["mode"] == "answer"
    await wait_idle(cid)
    last = json.loads(db.one("SELECT data FROM messages WHERE conversation_id = ? ORDER BY id DESC LIMIT 1", (cid,))["data"])
    assert "482913" in last["content"]


class FakeSMTP:
    """Serveur d'envoi simulé : chaque transmission est notée ; la première coupe la connexion en cours de route."""
    sent: list[str] = []
    failures: list[Exception] = []

    def __init__(self, host, port, context=None, timeout=None):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass

    def login(self, user, password):
        pass

    def send_message(self, msg):
        FakeSMTP.sent.append(msg["To"])
        if FakeSMTP.failures:
            raise FakeSMTP.failures.pop(0)


def _smtp_mailbox(user, monkeypatch, *failures):
    import smtplib

    from ely.integrations import put

    put(user["id"], "email", {"address": "franck@exemple.fr", "password": "x", "smtp_host": "smtp.gmail.com",
                              "smtp_port": 465, "imap_host": "imap.gmail.com"})
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSMTP)
    FakeSMTP.sent, FakeSMTP.failures = [], list(failures)


async def test_a_cut_while_sending_is_uncertain_but_a_refusal_is_not(fake, user, monkeypatch):
    """Connexion coupée pendant la transmission : l'e-mail est peut-être parti, le résultat le dit. Destinataire
    refusé par le serveur : rien n'est parti, c'est un échec ordinaire."""
    import smtplib

    from conftest import new_conversation as _nc

    from ely.tools import ToolContext, execute

    async def _noop(*a, **k):
        pass

    _smtp_mailbox(user, monkeypatch, smtplib.SMTPServerDisconnected("Connection unexpectedly closed"),
                  smtplib.SMTPRecipientsRefused({"paul@exemple.fr": (550, b"no such user")}))
    ctx = ToolContext(user=user, conversation_id=_nc(user), run_id=0, emit=_noop)
    args = {"to": "paul@exemple.fr", "subject": "Facture", "body": "Ci-joint la facture."}
    r = await execute(ctx, "email_send", args)
    assert r.is_error and r.content.startswith("Résultat incertain"), r.content
    r = await execute(ctx, "email_send", args)
    assert r.is_error and not r.content.startswith("Résultat incertain") and "SMTPRecipientsRefused" in r.content


async def test_an_uncertain_email_is_never_sent_again_without_asking(fake, user, monkeypatch):
    """La connexion lâche pendant l'envoi : l'e-mail est peut-être parti. Ely ne le renvoie pas à l'identique de son
    propre chef ; elle demande, et ne le renvoie qu'avec l'accord de la personne."""
    import smtplib

    _smtp_mailbox(user, monkeypatch, smtplib.SMTPServerDisconnected("Connection unexpectedly closed"))
    mail = {"to": "paul@exemple.fr", "subject": "Facture", "body": "Ci-joint la facture."}

    def agent(messages, tools):
        results = tool_results(messages)
        last = results[-1] if results else None
        if not results or (last["name"] == "ask_user" and "oui" in last["content"]):
            return call("email_send", **mail)
        if last["content"].startswith("Résultat incertain"):
            return call("email_send", **mail)  # le modèle tente de renvoyer aussitôt
        if last["content"].startswith("Action non relancée"):
            return call("ask_user", question="L'envoi a été coupé : je le renvoie ?")
        return "E-mail envoyé à Paul."

    fake.script = script(agent)
    cid = new_conversation(user)
    await runner.submit(user, cid, "Envoie la facture à paul@exemple.fr")
    for _ in range(200):
        await asyncio.sleep(0.02)
        if runner.states[cid].status == "waiting_user":
            break
    assert runner.states[cid].status == "waiting_user"
    assert FakeSMTP.sent == ["paul@exemple.fr"]  # la relance immédiate n'a pas atteint le serveur
    await runner.submit(user, cid, "oui, renvoie-le")
    await wait_idle(cid)
    assert FakeSMTP.sent == ["paul@exemple.fr", "paul@exemple.fr"]


async def test_message_added_during_task_is_taken_into_account(fake, user):
    seen = []

    async def agent(messages, tools):
        texts = " | ".join(str(m.get("content")) for m in messages if m["role"] == "user")
        seen.append(texts)
        if len(seen) == 1:
            await asyncio.sleep(0.3)
            return call("weather_fake_missing_tool")
        return "Bien noté, avec les deux demandes."

    fake.script = script(agent)
    cid = new_conversation(user)
    await runner.submit(user, cid, "Prépare la liste de courses")
    await asyncio.sleep(0.1)
    res = await runner.submit(user, cid, "et ajoute du pain")
    assert res["mode"] == "queued"
    await wait_idle(cid)
    assert "ajoute du pain" in seen[-1]
    assert db.val("SELECT COUNT(*) FROM runs WHERE conversation_id = ?", (cid,)) == 1


async def test_resume_after_restart_never_replays_uncertain_action(fake, user):
    cid = new_conversation(user)
    uid = user["id"]
    m1 = db.insert("messages", conversation_id=cid, role="user", data=json.dumps({"role": "user", "content": "Envoie le mail à Paul"}),
                   created_at=now())
    run_id = db.insert("runs", conversation_id=cid, user_id=uid, status="running", objective="Envoie le mail à Paul",
                       state=json.dumps({"start_message": m1}), created_at=now(), updated_at=now())
    db.run("UPDATE messages SET run_id = ? WHERE id = ?", (run_id, m1))
    assistant = {"role": "assistant", "content": "", "tool_calls": [{"id": "call_x", "name": "email_send", "arguments": {"to": "paul@x.fr", "body": "Salut"}}]}
    db.insert("messages", conversation_id=cid, run_id=run_id, role="assistant", data=json.dumps(assistant), created_at=now())

    def agent(messages, tools):
        lost = [m for m in tool_results(messages) if "redémarré" in m["content"]]
        assert lost, "le résultat perdu doit être signalé, pas l'action rejouée"
        return "J'ai vérifié : le mail est parti."

    fake.script = script(agent)
    n = await runner.resume_all()
    assert n >= 1
    await wait_idle(cid)
    assert db.val("SELECT status FROM runs WHERE id = ?", (run_id,)) == "done"


async def test_fallback_to_next_model(fake, user):
    from ely.llm import registry

    db.set_setting("model_fallbacks", "fake:backup")

    def agent(messages, tools):
        return "Réponse du modèle de secours."

    def fn(model, system, messages, tools):
        if model == "agent":
            return LLMError("clé refusée", kind="auth", status=401)
        return script(agent)(model, system, messages, tools)

    fake.script = fn
    cid = new_conversation(user)
    await runner.submit(user, cid, "Quelle est la capitale de l'Australie ?")
    await wait_idle(cid)
    last = json.loads(db.one("SELECT data FROM messages WHERE conversation_id = ? AND role = 'assistant' ORDER BY id DESC LIMIT 1", (cid,))["data"])
    assert last["model"] == "fake:backup"
    db.set_setting("model_fallbacks", "auto")
    assert registry.chain("main")[0] == "fake:agent"


async def test_learning_updates_profile_and_memories(fake, user):
    from ely.memory import store

    fake.script = script(lambda m, t: call("remember", fact="Franck a un chat nommé Pixel") if not tool_results(m) else "Noté !")
    cid = new_conversation(user)
    await runner.submit(user, cid, "Retiens que mon chat s'appelle Pixel")
    await wait_idle(cid)
    await asyncio.sleep(0.3)  # apprentissage en arrière-plan
    assert "Franck" in store.get_profile(user["id"])
    found = await store.search_memories(user["id"], "chat Pixel")
    assert any("Pixel" in m["content"] for m in found)
    assert db.val("SELECT title FROM conversations WHERE id = ?", (cid,)) == "Titre de test"


async def test_parallel_tool_calls(fake, user):
    def agent(messages, tools):
        if not tool_results(messages):
            return LLMResponse(text="", tool_calls=[
                call("contacts_save", name="A").tool_calls[0], call("contacts_save", name="B").tool_calls[0]])
        return "Deux contacts ajoutés."

    fake.script = script(agent)
    cid = new_conversation(user)
    await runner.submit(user, cid, "Ajoute les contacts A et B")
    await wait_idle(cid)
    names = {r["name"] for r in db.all("SELECT name FROM contacts WHERE user_id = ?", (user["id"],))}
    assert {"A", "B"} <= names


async def test_cancel(fake, user):
    async def agent(messages, tools):
        await asyncio.sleep(5)
        return "trop tard"

    fake.script = script(agent)
    cid = new_conversation(user)
    res = await runner.submit(user, cid, "Tâche très longue")
    await asyncio.sleep(0.1)
    assert await runner.cancel(cid)
    await wait_idle(cid)
    assert db.val("SELECT status FROM runs WHERE id = ?", (res["run_id"],)) == "cancelled"


async def test_delegate_runs_subagents_in_parallel(fake, user):
    """delegate lance des sous-agents en parallèle ; chacun agit avec les outils et rend un rapport."""
    started = []

    async def agent(messages, tools):
        first = last_user_text(messages[:1])
        if "Ta sous-tâche" in first:
            started.append(first)
            await asyncio.sleep(0.2)  # si les sous-agents étaient séquentiels, le test serait lent
            if not tool_results(messages):
                name = "Alpha" if "Alpha" in first else "Beta"
                return call("contacts_save", name=name)
            return f"Rapport : contact ajouté ({'Alpha' if 'Alpha' in first else 'Beta'})."
        if not tool_results(messages):
            return call("delegate", tasks=["Ajoute le contact Alpha", "Ajoute le contact Beta"])
        return "Les deux sous-agents ont terminé : " + tool_results(messages)[-1]["content"][:200]

    fake.script = script(agent)
    cid = new_conversation(user)
    t0 = asyncio.get_running_loop().time()
    await runner.submit(user, cid, "Ajoute Alpha et Beta à mes contacts en parallèle")
    await wait_idle(cid)
    names = {r["name"] for r in db.all("SELECT name FROM contacts WHERE user_id = ?", (user["id"],))}
    assert {"Alpha", "Beta"} <= names and len(started) == 4
    assert asyncio.get_running_loop().time() - t0 < 2.0
    last = json.loads(db.one("SELECT data FROM messages WHERE conversation_id = ? ORDER BY id DESC LIMIT 1", (cid,))["data"])
    assert "Rapport" in last["content"]


async def test_subagent_out_of_steps_still_reports_what_it_saw(fake, user, monkeypatch):
    """Tâche 410 : le sous-agent Outlook a enchaîné les actions jusqu'à sa limite d'étapes sans écrire une ligne, et
    l'agent principal n'a reçu que « (limite d'étapes atteinte) ». À la limite, le sous-agent rend son rapport partiel."""
    from ely.agent import loop

    monkeypatch.setattr(loop.run_subagent, "__defaults__", (3,))

    def agent(messages, tools):
        if "Ta sous-tâche" in last_user_text(messages[:1]):
            if "Limite d'étapes atteinte" in last_user_text(messages):
                return f"Rapport partiel : {len(tool_results(messages))} contacts enregistrés, agenda non consulté."
            return call("contacts_save", name=f"Contact {len(tool_results(messages))}")
        if not tool_results(messages):
            return call("delegate", tasks=["Enregistre les contacts puis consulte l'agenda"])
        return tool_results(messages)[-1]["content"]

    fake.script = script(agent)
    cid = new_conversation(user)
    await runner.submit(user, cid, "Enregistre les contacts puis consulte l'agenda, en parallèle")
    await wait_idle(cid)
    last = json.loads(db.one("SELECT data FROM messages WHERE conversation_id = ? AND role = 'assistant' ORDER BY id DESC LIMIT 1",
                             (cid,))["data"])
    assert "Rapport partiel : 3 contacts enregistrés, agenda non consulté." in last["content"]


def _three_providers(fake):
    """LM Studio choisi pour l'agent, abonnement ChatGPT pour l'escalade, et une clé Anthropic jamais choisie."""
    from conftest import FakeProvider
    from ely.llm import registry
    from ely.llm.base import ModelInfo

    provs = {}
    for name, mid in (("lmstudio", "google/gemma-4-26b-a4b"), ("chatgpt", "gpt-6-astra"), ("anthropic", "claude-opus-5")):
        p = FakeProvider(name)
        p.models = [ModelInfo(id=mid, provider=name, context=32768 if name == "lmstudio" else 200_000)]
        registry.providers[name] = p
        registry.catalog[name] = p.models
        registry.status[name] = "ok (1 modèle)"
        provs[name] = p
    provs["anthropic"].script = lambda **k: "réponse payante"
    provs["chatgpt"].script = lambda **k: "réponse de l'abonnement"
    db.set_setting("model_main", "lmstudio:google/gemma-4-26b-a4b")
    db.set_setting("model_strong", "chatgpt:gpt-6-astra")
    return provs


async def test_auto_fallbacks_never_use_an_unchosen_paid_model(fake, user):
    from ely.llm import registry

    provs = _three_providers(fake)
    provs["lmstudio"].script = lambda **k: LLMError("LM Studio a planté", kind="error")
    assert "anthropic:claude-opus-5" not in registry.chain("main")
    r = await registry.chat(role="main", system=[], messages=[{"role": "user", "content": "Bonjour"}])
    assert r.model == "chatgpt:gpt-6-astra" and not provs["anthropic"].calls
    db.set_setting("model_fallbacks", "anthropic:claude-opus-5")  # choisi explicitement : là, oui
    assert registry.chain("main")[1] == "anthropic:claude-opus-5"
    db.set_setting("model_fallbacks", "auto")


async def test_switching_model_says_why(fake, user):
    """« Astra indisponible » ne suffit pas pour agir : la raison du basculement est dite dans la conversation."""
    from ely.llm import registry

    provs = _three_providers(fake)
    provs["lmstudio"].script = lambda **k: LLMError("chatgpt : connexion à l'abonnement expirée (401)", kind="auth")
    notices = []

    async def on_switch(ref, reason):
        notices.append(reason)

    await registry.chat(role="main", system=[], messages=[{"role": "user", "content": "Bonjour"}], on_switch=on_switch)
    assert notices == ["lmstudio:google/gemma-4-26b-a4b indisponible (chatgpt : connexion à l'abonnement expirée (401)), "
                       "bascule sur chatgpt:gpt-6-astra"], notices


async def test_context_overflow_condenses_instead_of_switching_model(fake, user):
    provs = _three_providers(fake)
    state = {"overflowed": False}

    def local(model, system, messages, tools):
        if not last_user_text(messages).startswith("Tu es le contrôleur") and not state["overflowed"]:
            state["overflowed"] = True
            return LLMError("request exceeds the model's context length (32768)", kind="context", status=400)
        return script(lambda m, t: "Voici ta réponse, avec gemma.")(model, system, messages, tools)

    provs["lmstudio"].script = local
    cid = new_conversation(user)
    await runner.submit(user, cid, "Résume-moi les nouvelles du jour.")
    await wait_idle(cid)
    last = json.loads(db.one("SELECT data FROM messages WHERE conversation_id = ? AND role = 'assistant' ORDER BY id DESC LIMIT 1", (cid,))["data"])
    assert state["overflowed"] and last["model"] == "lmstudio:google/gemma-4-26b-a4b"
    assert not provs["anthropic"].calls and not provs["chatgpt"].calls


async def test_vouvoiement_by_default_and_tutoiement_on_request(fake, user):
    from ely import auth

    systems = []

    def fn(model, system, messages, tools):
        text = last_user_text(messages)
        if "mémoire d'Ely" in text:  # apprentissage après l'échange
            return json.dumps({"profile": None, "facts": [], "address": "tu" if "tutoie-moi" in text else None, "skill": None})
        if "contrôleur qualité" in text:
            return json.dumps({"done": True, "missing": ""})
        if "Donne un titre" in text:
            return "Titre de test"
        systems.append("\n".join(system))
        return "D'accord, je te tutoie." if "tutoie" in text else "Bonjour."

    fake.script = fn
    cid = new_conversation(user)
    await runner.submit(user, cid, "Tu peux me tutoyer : tutoie-moi, s'il te plaît.")
    await wait_idle(cid)
    assert "s'adresser à elle : vouvoiement" in systems[0]  # par défaut, Ely vouvoie
    await asyncio.sleep(0.3)  # apprentissage en arrière-plan
    fresh = auth.get_user(user["id"])
    assert fresh["settings"].get("address") == "tu"
    cid2 = new_conversation(user)
    await runner.submit(fresh, cid2, "Quel temps fera-t-il demain ?")
    await wait_idle(cid2)
    assert "s'adresser à elle : tutoiement" in systems[-1]
    cid3 = new_conversation(user)
    await runner.submit(fresh, cid3, "Finalement, ne me tutoie pas.")
    await wait_idle(cid3)
    await asyncio.sleep(0.3)
    assert auth.get_user(user["id"])["settings"].get("address") == "vous"


# ---------------------------------------------------------------- choix du modèle : escalade, demande explicite, auto-amélioration
def with_strong_model(fake):
    """Le faux fournisseur propose aussi un modèle « fort », choisi pour l'escalade (Astra chez Franck)."""
    from ely.llm import registry
    from ely.llm.base import ModelInfo

    fake.models = [*fake.models, ModelInfo(id="fort", provider="fake", context=200_000)]
    registry.catalog["fake"] = fake.models
    db.set_setting("model_strong", "fake:fort")


def routed(agent, verdicts=None):
    """Comme script(), en notant le modèle de chaque appel de l'agent lui-même."""
    used, cur = [], {}

    def mark(messages, tools):
        used.append(cur["model"])
        return agent(messages, tools)

    inner = script(mark, verdicts)

    def fn(model, system, messages, tools):
        cur["model"] = model
        return inner(model, system, messages, tools)

    return fn, used


def model_notices(q) -> list[str]:
    out = []
    while not q.empty():
        ev = q.get_nowait()
        if ev["type"] == "model" and ev.get("reason"):
            out.append(ev["reason"])
    return out


async def test_escalation_as_soon_as_the_goal_is_not_met(fake, user):
    """Dès le premier rejet du contrôleur, la suite de la tâche passe au modèle d'escalade, et Ely le dit."""
    with_strong_model(fake)

    def agent(messages, tools):
        if not tool_results(messages) and not any("Contrôle automatique" in str(m["content"]) for m in messages if m["role"] == "user"):
            return "Je vais ajouter ce rendez-vous."
        if not tool_results(messages):
            return call("calendar_add", title="Ostéopathe", start="2030-05-06T09:00")
        return "Rendez-vous ajouté le 6 mai à 9 h."

    fake.script, used = routed(agent, verdicts=[{"done": False, "missing": "le rendez-vous n'est pas dans l'agenda"}, {"done": True}])
    q = runner.subscribe(user["id"])
    try:
        cid = new_conversation(user)
        await runner.submit(user, cid, "Ajoute l'ostéopathe le 6 mai 2030 à 9 h")
        await wait_idle(cid)
    finally:
        runner.unsubscribe(user["id"], q)
    assert used[0] == "agent" and set(used[1:]) == {"fort"}, used
    assert any("objectif pas encore atteint" in r and "fake:fort" in r for r in model_notices(q))


async def test_identical_read_only_call_is_refused_and_escalates(fake, user):
    """Un petit modèle refaisait la même recherche toutes les 9 s : au 3e appel identique en lecture seule, Ely
    ne l'exécute plus, le dit au modèle et passe au modèle d'escalade ; une autre requête reste exécutée."""
    with_strong_model(fake)

    def agent(messages, tools):
        done = tool_results(messages)
        if len(done) < 4:
            return call("calendar_list", start="2030-05-06", end="2030-05-07")
        if len(done) == 4:
            return call("calendar_list", start="2030-05-08", end="2030-05-09")
        return "Aucun rendez-vous."

    fake.script, used = routed(agent)
    q = runner.subscribe(user["id"])
    try:
        cid = new_conversation(user)
        await runner.submit(user, cid, "Qu'ai-je à l'agenda le 6 mai 2030 ?")
        await wait_idle(cid)
    finally:
        runner.unsubscribe(user["id"], q)
    results = [d for d in (json.loads(m["data"]) for m in db.all("SELECT data FROM messages WHERE conversation_id = ? ORDER BY id", (cid,)))
               if d["role"] == "tool"]
    assert [r["is_error"] for r in results] == [False, False, True, True, False]
    assert "Appel identique déjà fait 2 fois" in results[2]["content"]
    assert used[:3] == ["agent"] * 3 and set(used[3:]) == {"fort"}, used
    assert any("répète la même action" in r for r in model_notices(q))


async def test_empty_answer_escalates_to_strong_model(fake, user):
    """Un petit modèle local rendait trois réponses vides de suite (33 minutes, puis erreur) : dès la première,
    la tâche passe au modèle d'escalade, qui répond."""
    with_strong_model(fake)

    def agent(messages, tools):
        return "" if used[-1] == "agent" else "Il fera 12 °C."

    fake.script, used = routed(agent)
    q = runner.subscribe(user["id"])
    try:
        cid = new_conversation(user)
        await runner.submit(user, cid, "Et à Vendeuvre-du-Poitou ?")
        await wait_idle(cid)
    finally:
        runner.unsubscribe(user["id"], q)
    assert used[:2] == ["agent", "fort"], used
    assert any("réponse vide" in r for r in model_notices(q))
    assert db.val("SELECT status FROM runs WHERE conversation_id = ?", (cid,)) != "error"


async def test_scheduled_task_without_any_action_is_not_accepted_when_controller_fails(fake, user):
    """Un petit modèle rédigeait le compte rendu d'une routine sans avoir appelé un seul outil, et le contrôleur muet
    l'acceptait : sans verdict, une tâche planifiée sans aucune action est relancée (et passe au modèle d'escalade)."""
    with_strong_model(fake)

    def agent(messages, tools):
        if not tool_results(messages) and not any("Aucun outil n'a été utilisé" in str(m["content"]) for m in messages if m["role"] == "user"):
            return "J'ai vérifié Gmail : aucun nouveau mail Digiposte."
        if not tool_results(messages):
            return call("calendar_list", start="2030-05-06", end="2030-05-07")
        return "Agenda consulté : aucun événement."

    routed_fn, used = routed(agent)

    def fn(model, system, messages, tools):
        if "contrôleur qualité" in last_user_text(messages):
            return "illisible"
        return routed_fn(model, system, messages, tools)

    fake.script = fn
    cid = new_conversation(user)
    await runner.submit(user, cid, "[Tâche planifiée #4] Surveille mes mails Digiposte", kind="scheduled")
    await wait_idle(cid)
    datas = [json.loads(m["data"]) for m in db.all("SELECT data FROM messages WHERE conversation_id = ? ORDER BY id", (cid,))]
    assert any(d.get("kind") == "control" and "Aucun outil" in d["content"] for d in datas)
    assert datas[-1]["content"] == "Agenda consulté : aucun événement."
    assert used[0] == "agent" and set(used[1:]) == {"fort"}, used


async def test_a_routine_starts_on_the_local_model_and_moves_up_only_when_needed(fake, user, monkeypatch):
    """Routine sur un modèle local : il commence. Refusé par le contrôleur, il passe la main ; deux fois de suite, la routine
    part directement sur le modèle d'escalade (un petit modèle répondait « c'est noté » chaque jour), avant un nouvel
    essai une semaine plus tard."""
    from ely.agent import loop

    with_strong_model(fake)
    monkeypatch.setattr(loop, "LOCAL", ("fake",))
    sid = db.insert("schedules", user_id=user["id"], instruction="agenda", cron="0 9 * * *", created_at=time.time())
    lazy = {"on": False}

    def agent(messages, tools):
        if lazy["on"] and not any(m.get("role") == "user" and "Contrôle" in str(m["content"]) for m in messages):
            return "C'est noté, je surveillerai ton agenda."
        if not tool_results(messages):
            return call("calendar_list", start="2030-05-06", end="2030-05-07")
        return "Agenda consulté : aucun événement."

    fake.script, used = routed(agent)

    async def routine():
        used.clear()
        cid = new_conversation(user)
        await runner.submit(user, cid, f"[Tâche planifiée #{sid}] Surveille mon agenda", kind="scheduled", channel="schedule", state={"schedule_id": sid})
        await wait_idle(cid)
        return list(used)

    assert await routine() == ["agent", "agent"]  # réussie par le modèle local seul
    lazy["on"] = True
    for _ in range(2):
        assert await routine() == ["agent", "fort", "fort"]
    assert set(await routine()) == {"fort"}
    db.run("UPDATE runs SET created_at = created_at - 8 * 86400 WHERE json_extract(state, '$.schedule_id') = ?", (sid,))
    lazy["on"] = False
    assert await routine() == ["agent", "agent"]
    assert await routine() == ["agent", "agent"]  # une réussite lui rend la routine


async def test_subagents_follow_the_escalated_model_and_blank_templates_are_flagged(fake, user, monkeypatch):
    """Tâche escaladée sur le modèle fort : ses sous-agents (delegate) tournaient quand même sur le petit modèle
    local et rendaient un gabarit vide (« [Nom du Modèle A] ») que l'agent principal prenait pour un rapport. Les
    sous-agents suivent le modèle de la tâche, et un rapport aux valeurs en blanc est signalé comme non constaté ;
    dans une conversation ordinaire, les sous-agents restent sur le modèle principal."""
    from ely.agent import loop

    with_strong_model(fake)
    monkeypatch.setattr(loop, "LOCAL", ("fake",))
    monkeypatch.setattr(loop, "too_hard_for", lambda *a: True)

    def agent(messages, tools):
        if "Ta sous-tâche" in last_user_text(messages[:1]):
            return "**1. [Nom du Modèle A]**\nLien poids : [URL précise du dépôt]"
        if not tool_results(messages):
            return call("delegate", tasks=["Trouve les modèles sortis cette semaine"])
        report = tool_results(messages)[-1]["content"]
        return "Sous-agent : gabarit non rempli, rien de constaté." if "Rapport incomplet" in report else "Rapport pris tel quel."

    fake.script, used = routed(agent)
    cid = new_conversation(user)
    await runner.submit(user, cid, "[Tâche planifiée #1] Veille IA : modèles locaux de la semaine", kind="scheduled")
    await wait_idle(cid)
    assert used == ["fort", "fort", "fort"], used
    last = json.loads(db.one("SELECT data FROM messages WHERE conversation_id = ? ORDER BY id DESC LIMIT 1", (cid,))["data"])
    assert last["content"] == "Sous-agent : gabarit non rempli, rien de constaté."

    cid2 = new_conversation(user)
    await runner.submit(user, cid2, "Trouve les modèles sortis cette semaine, en parallèle")
    await wait_idle(cid2)
    assert used[3:] == ["agent", "agent", "agent"], used


async def test_scheduled_task_that_must_notify_is_relaunched_until_notify_is_called(fake, user, monkeypatch):
    """Veille de prix « notifier Franck via Telegram » : le petit modèle avait rendu un rapport aux liens fictifs
    (« [Lien de la fiche produit Cdiscount] ») sans jamais appeler notify, et le contrôleur, tout aussi petit, l'avait
    accepté. Ces deux manques sont constatés sans modèle : la tâche est relancée (sur le modèle fort) jusqu'à l'envoi."""
    from ely.tools import planning

    with_strong_model(fake)
    sent = []

    async def fake_notify(user_id, title, body, url=None, receipt=None, **kw):
        receipt.update(push_accepted=1, push_total=1, telegram_status="accepted", telegram_ids=[7], telegram_total=1)
        sent.append(body)
        return 1

    monkeypatch.setattr(planning, "send_notification", fake_notify)

    def agent(messages, tools):
        controls = [str(m["content"]) for m in messages if m["role"] == "user" and "Contrôle automatique" in str(m["content"])]
        if not tool_results(messages):
            return call("calendar_list", start="2030-05-06", end="2030-05-07")
        if not controls:
            return "Meilleure offre : M310 à 90 € chez Tradevisio. Lien : [Lien de la fiche produit Cdiscount]"
        if "fictives" in controls[-1]:
            return "Meilleure offre : M310 à 90 € chez Tradevisio, https://www.cdiscount.com/m310"
        if "notify" in controls[-1] and not any(m.get("name") == "notify" for m in tool_results(messages)):
            return call("notify", title="Veille Lefant", message="M310 à 90 € chez Tradevisio : https://www.cdiscount.com/m310")
        return "Offre envoyée sur Telegram."

    fake.script, used = routed(agent)  # le contrôleur simulé accepte tout : seuls les garde-fous relancent
    cid = new_conversation(user)
    res = await runner.submit(user, cid, "[Tâche planifiée #9] Chercher le prix du Lefant M310 et notifier Franck via Telegram", kind="scheduled")
    await wait_idle(cid)
    datas = [json.loads(m["data"]) for m in db.all("SELECT data FROM messages WHERE conversation_id = ? ORDER BY id", (cid,))]
    controls = [d["content"] for d in datas if d.get("kind") == "control"]
    assert len(controls) == 2 and "fictives" in controls[0] and "notify" in controls[1], controls
    assert sent == ["M310 à 90 € chez Tradevisio : https://www.cdiscount.com/m310"]
    assert datas[-1]["content"] == "Offre envoyée sur Telegram."
    assert db.val("SELECT status FROM runs WHERE id = ?", (res["run_id"],)) == "done"
    assert used[:2] == ["agent"] * 2 and set(used[2:]) == {"fort"}, used


async def test_controller_still_sees_early_actions_of_a_long_routine(fake, user):
    """Nettoyage Gmail en 30 étapes : le contrôleur ne voyait que la fin du journal (pages Drive parcourues) et
    réclamait six fois la « preuve » du bilan notify et des mises à la corbeille faites au début. Les lectures de
    contenu tiers sont abrégées, sauf les dernières : les actions du début restent visibles."""
    from ely.agent import loop
    from ely.tools import EXTERNAL_START

    prompts = []

    def fn(model, system, messages, tools):
        prompts.append(last_user_text(messages))
        return '{"done": true, "missing": ""}'

    fake.script = fn
    objective = "[Tâche planifiée #2] Nettoyage Gmail, bilan via notify"
    steps = [("email_manage", {"action": "trash", "ids": ["a", "b"]}, "2 e-mail(s) mis à la corbeille."),
             ("notify", {"message": "Bilan : 19 examinés, 12 à la corbeille"}, "Telegram : 1/1 partie(s) confirmée(s) ; message_id : 820.")]
    steps += [("browser", {"action": "open", "url": f"https://drive.google.com/{i}"},
               EXTERNAL_START.format(name="browser") + "\nPage : Drive " + "x" * 2000) for i in range(40)]
    history = [{"role": "user", "content": objective}]
    for i, (name, args, content) in enumerate(steps):
        history.append({"role": "assistant", "content": "", "tool_calls": [{"id": f"c{i}", "name": name, "arguments": args}]})
        history.append({"role": "tool", "tool_call_id": f"c{i}", "name": name, "content": content})
    done, _ = await loop.verify(objective, history, "Bilan envoyé (message 820).", user["id"])
    assert done is True
    prompt = next(p for p in prompts if "contrôleur qualité" in p)
    assert "message_id : 820" in prompt and "2 e-mail(s) mis à la corbeille" in prompt
    assert prompt.count("x" * 200) == 8  # les dernières pages restent entières


async def test_conditional_notification_is_not_demanded_twice(fake, user):
    """Routine « notifier seulement s'il y a du nouveau » sans nouveauté : la remarque n'est faite qu'une fois, puis le
    verdict du contrôleur s'applique ; la tâche se termine sans notification."""
    def agent(messages, tools):
        if not tool_results(messages):
            return call("calendar_list", start="2030-05-06", end="2030-05-07")
        return "Rien de nouveau : pas de notification à envoyer."

    fake.script = script(agent)
    cid = new_conversation(user)
    res = await runner.submit(user, cid, "[Tâche planifiée #5] S'il y a un nouvel événement, préviens-moi via notify", kind="scheduled")
    await wait_idle(cid)
    datas = [json.loads(m["data"]) for m in db.all("SELECT data FROM messages WHERE conversation_id = ? ORDER BY id", (cid,))]
    assert sum(1 for d in datas if d.get("kind") == "control") == 1
    assert db.val("SELECT status FROM runs WHERE id = ?", (res["run_id"],)) == "done"


async def test_changing_a_routine_without_any_tool_is_relaunched_until_the_schedule_is_updated(fake, user):
    """« Inutile de m'envoyer la veille chaque jour si le prix n'a pas bougé » : le petit modèle répondait « c'est noté »
    sans toucher à la tâche planifiée, et le contrôleur acceptait. Le manque est constaté sans modèle, une seule fois."""
    import time

    sid = db.insert("schedules", user_id=user["id"], conversation_id=None, instruction="Veille quotidienne du prix du Lefant M310",
                    cron="30 12 * * *", next_run=time.time() + 3600, enabled=1, created_at=now())

    def agent(messages, tools):
        controls = [str(m["content"]) for m in messages if m["role"] == "user" and "Contrôle automatique" in str(m["content"])]
        if not controls:
            return "J'ai bien noté : vous ne recevrez un rapport qu'en cas de baisse."
        if not tool_results(messages):
            assert "schedule" in controls[-1]
            return call("schedule", action="update", id=sid, instruction="Veille quotidienne du prix du Lefant M310 ; "
                        "notifier Franck uniquement si un prix inférieur à ceux déjà vus est trouvé")
        return "Veille modifiée : rapport uniquement en cas de baisse de prix."

    fake.script = script(agent)
    cid = new_conversation(user)
    res = await runner.submit(user, cid, "Concernant la veille pour le robot aspirateur Lefant, inutile de m'envoyer un rapport "
                              "chaque jour si le prix n'a pas évolué. Envoie-moi un rapport uniquement si tu trouves un tarif inférieur.")
    await wait_idle(cid)
    datas = [json.loads(m["data"]) for m in db.all("SELECT data FROM messages WHERE conversation_id = ? ORDER BY id", (cid,))]
    controls = [d["content"] for d in datas if d.get("kind") == "control"]
    assert len(controls) == 1 and "schedule" in controls[0], controls
    assert "uniquement si un prix inférieur" in db.val("SELECT instruction FROM schedules WHERE id = ?", (sid,))
    assert datas[-1]["content"].startswith("Veille modifiée") and db.val("SELECT status FROM runs WHERE id = ?", (res["run_id"],)) == "done"

    # une simple demande sans routine à modifier n'est pas relancée
    cid2 = new_conversation(user)
    fake.script = script(lambda messages, tools: "Les points clés : A, B, C.")
    await runner.submit(user, cid2, "Résume-moi uniquement les points clés de ce texte : A, B et C sont importants.")
    await wait_idle(cid2)
    assert not any(json.loads(m["data"]).get("kind") == "control"
                   for m in db.all("SELECT data FROM messages WHERE conversation_id = ?", (cid2,)))


async def test_announced_action_without_any_tool_is_relaunched_once(fake, user):
    """Tâche 339 : « je vais lancer un nettoyage approfondi maintenant… Je commence immédiatement » sans aucun outil,
    et le contrôleur acceptait : rien n'était fait. Le manque est constaté sans modèle, une seule fois."""
    def agent(messages, tools):
        controls = [str(m["content"]) for m in messages if m["role"] == "user" and "Contrôle automatique" in str(m["content"])]
        if not controls:
            return "Je vais lancer un nettoyage approfondi maintenant.\n\nJe commence immédiatement le nettoyage complet."
        if not tool_results(messages):
            return call("remember", fact="Franck veut que ses catégories Gmail soient vidées chaque jour")
        return "Nettoyage noté et préférence enregistrée."

    fake.script = script(agent)
    cid = new_conversation(user)
    res = await runner.submit(user, cid, "Le ménage de mes mails n'a pas été fait, fais le nettoyage stp.")
    await wait_idle(cid)
    datas = [json.loads(m["data"]) for m in db.all("SELECT data FROM messages WHERE conversation_id = ? ORDER BY id", (cid,))]
    controls = [d["content"] for d in datas if d.get("kind") == "control"]
    assert len(controls) == 1 and "aucun outil" in controls[0], controls
    assert any(d["role"] == "tool" and d.get("name") == "remember" for d in datas)
    assert db.val("SELECT status FROM runs WHERE id = ?", (res["run_id"],)) == "done"

    # une offre qui attend l'accord de la personne n'est pas relancée
    cid2 = new_conversation(user)
    fake.script = script(lambda messages, tools: "Votre boîte contient 75 spams. Voulez-vous que je lance le nettoyage ?")
    await runner.submit(user, cid2, "Combien de spams j'ai à peu près, d'après toi ?")
    await wait_idle(cid2)
    assert not any(json.loads(m["data"]).get("kind") == "control"
                   for m in db.all("SELECT data FROM messages WHERE conversation_id = ?", (cid2,)))


async def test_refusal_that_only_asks_for_the_google_reconnection_already_reported_is_accepted(fake, user):
    """Routine Gmail de Gert, jeton Google expiré : l'agent avait tenté le navigateur et dit quoi faire, mais le petit
    contrôleur refusait deux fois en réclamant la reconnexion elle-même, et la routine finissait bloquée sur ask_user."""
    from ely.agent import loop
    from ely.integrations.google import RECONNECT

    verdict = {"missing": "Le token Google est expiré ; l'utilisateur doit se reconnecter dans Réglages → Connexions → Google."}

    def fn(model, system, messages, tools):
        return json.dumps({"done": False, **verdict}, ensure_ascii=False)

    fake.script = fn
    objective = "[Tâche planifiée #7] Nettoyage Gmail quotidien, rapport disponible"
    history = [{"role": "user", "content": objective},
               {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "name": "email_search", "arguments": {"query": "in:inbox"}}]},
               {"role": "tool", "tool_call_id": "c1", "name": "email_search", "is_error": True, "content": f"Erreur dans email_search : RuntimeError: {RECONNECT}"}]
    answer = "Nettoyage non exécuté : jeton expiré. Reconnectez le compte dans Réglages → Connexions → Google."
    assert await loop.verify(objective, history, answer, user["id"]) == (True, "")

    # un autre manque reste un refus
    verdict["missing"] = "Les e-mails des catégories Promotions n'ont pas été supprimés."
    done, missing = await loop.verify(objective, history, answer, user["id"])
    assert done is False and "Promotions" in missing


async def test_explicit_internal_report_does_not_trigger_notification(fake, user):
    """Run 522: a mistaken notification-only verdict must not override 'internal report only'."""
    from ely.agent import loop

    verdict = {"missing": "Aucune notification n'a été envoyée alors que le bilan doit être envoyé via notify."}
    fake.script = lambda model, system, messages, tools: json.dumps({"done": False, **verdict}, ensure_ascii=False)
    objective = ("[Tâche planifiée #2] RENDU : compte rendu interne uniquement ; ne PAS appeler notify/Telegram "
                 "pour ce bilan, sauf urgence personnelle vérifiée exigeant une action immédiate.")
    answer = "Bilan interne : rien à classer, aucune urgence personnelle vérifiée."
    history = [{"role": "user", "content": objective},
               {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "name": "browser", "arguments": {"action": "snapshot"}}]},
               {"role": "tool", "tool_call_id": "c1", "name": "browser", "content": "Gmail : aucun élément urgent."}]
    assert await loop.verify(objective, history, answer, user["id"]) == (True, "")

    # Le refus qui signale aussi une action manquante reste valide.
    verdict["missing"] = "Aucune notification n'a été envoyée et le PDF de facture n'est pas archivé dans Drive."
    assert await loop.verify(objective, history, answer, user["id"]) == (False, verdict["missing"])
    verdict["missing"] = "Aucune notification n'a été envoyée alors que le bilan doit être envoyé via notify."
    # Sans confirmation d'absence d'urgence, l'exception de notification reste à évaluer.
    assert await loop.verify(objective, history, "Urgence personnelle constatée.", user["id"]) == (False, verdict["missing"])
    # Une routine qui demande vraiment notify doit toujours l'envoyer.
    send_objective = "[Tâche planifiée #1] Envoie le compte rendu sur Telegram via notify."
    assert await loop.verify(send_objective, history, answer, user["id"]) == (False, loop.NO_NOTIFY)


async def test_routine_already_notified_is_relaunched_only_once_by_the_controller(fake, user):
    """Tâche 341 : résumé matinal envoyé sur Telegram, une relance utile (veille Hugging Face), puis deux refus erronés
    du petit contrôleur (sections « manquantes » pourtant présentes, rapport « en cours » déjà livré)."""
    from ely.agent import loop

    def fn(model, system, messages, tools):
        return json.dumps({"done": False, "missing": "Le rapport ne contient pas la section Agenda du jour."}, ensure_ascii=False)

    fake.script = fn
    objective = "[Tâche planifiée #1] Résumé matinal de Franck, à envoyer via notify sur Telegram"
    history = [{"role": "user", "content": objective},
               {"role": "assistant", "content": "", "tool_calls": [{"id": "n1", "name": "notify", "arguments": {"message": "Résumé"}}]},
               {"role": "tool", "tool_call_id": "n1", "name": "notify", "content": "Telegram : 1/1 partie(s) confirmée(s) par l'API"}]
    answer = "Résumé envoyé sur Telegram."
    done, missing = await loop.verify(objective, history, answer, user["id"])
    assert done is False and "Agenda" in missing  # première relance après l'envoi : gardée

    history.append({"role": "user", "kind": "control", "content": loop.rejection_note(missing, history)})
    assert await loop.verify(objective, history, answer, user["id"]) == (True, "")

    # une relance antérieure à l'envoi ne compte pas
    early = [history[0], {"role": "user", "kind": "control", "content": loop.rejection_note("Envoi manquant", [])}, *history[1:3]]
    done, _ = await loop.verify(objective, early, answer, user["id"])
    assert done is False


async def test_refusal_that_only_leaves_an_action_to_the_user_ends_the_task(fake, user):
    """Tâche 330 : conseil sur les modèles locaux, le petit contrôleur réclamait cinq fois la capture et les extraits
    Markdown que seule la personne peut transmettre ; la tâche finissait « non confirmée » après des relances inutiles."""
    verdicts = [{"done": False, "missing": "La capture du PDF manque ; l'utilisateur doit la transmettre pour valider le script."}]

    def agent(messages, tools):
        return "Essayez Qwen3.8-27B. Transmettez-moi la capture du PDF pour que je vérifie le script généré."

    fake.script = script(agent, verdicts=verdicts)
    cid = new_conversation(user)
    res = await runner.submit(user, cid, "Quel modèle local choisir pour écrire de l'ExtendScript ?")
    await wait_idle(cid)
    run = db.one("SELECT * FROM runs WHERE id = ?", (res["run_id"],))
    datas = [json.loads(m["data"]) for m in db.all("SELECT data FROM messages WHERE conversation_id = ? ORDER BY id", (cid,))]
    assert run["status"] == "done" and not any(d.get("kind") in ("control", "note") for d in datas)

    # un manque qui reste à la charge de l'agent est toujours un refus
    from ely.agent import loop
    verdict = {}

    def fn(model, system, messages, tools):
        return json.dumps({"done": False, **verdict}, ensure_ascii=False)

    fake.script = fn
    for missing in ("Il faut générer le script, puis l'utilisateur doit l'exécuter dans InDesign.",
                    "L'agent doit envoyer le compte rendu ; l'utilisateur doit le recevoir par Telegram.",
                    "Il faut retrouver le document ou contacter l'utilisateur."):
        verdict["missing"] = missing
        assert await loop.verify("Prépare le script", [], "Voici", user["id"]) == (False, missing)


async def test_refusal_that_asks_for_nothing_is_accepted(fake, user):
    """Tâche 361 : « quel modèle es-tu ? » refusé parce que « la demande ne contient pas d'action » ; tâche 365 :
    surveillance Digiposte refusée trois fois pour « aucun nouveau mail pertinent n'a été trouvé », cas où la routine
    dit de terminer. Un manque réel, ou « nouveau » hors d'une routine, reste un refus."""
    from ely.agent import loop
    verdict = {}

    def fn(model, system, messages, tools):
        return json.dumps({"done": False, **verdict}, ensure_ascii=False)

    fake.script = fn
    verdict["missing"] = "la demande ne contient pas d'action, donc aucune action n'a été effectuée."
    assert await loop.verify("quel modèle es-tu ?", [], "Je suis Ely.", user["id"]) == (True, "")

    routine = "[Tâche planifiée #5] Surveiller les nouveaux mails Digiposte ; s'il n'y en a pas, terminer immédiatement."
    history = [{"role": "user", "content": routine},
               {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "name": "email_search", "arguments": {"query": "from:digiposte"}}]},
               {"role": "tool", "tool_call_id": "c1", "name": "email_search", "content": "2 e-mail(s), déjà traités"}]
    answer = "Aucun nouveau mail Digiposte pertinent. Je termine sans accéder à Digiposte."
    for missing in ("Aucun nouveau mail Digiposte pertinent n'a été trouvé. Les deux notifications ont déjà été traitées.",
                    "Aucun nouveau mail Digiposte pertinent n'a été trouvé depuis le 30/09/2026; la routine ne peut être "
                    "exécutée sans accès Digiposte ni téléchargement de nouveau PDF."):
        verdict["missing"] = missing
        assert await loop.verify(routine, history, answer, user["id"]) == (True, "")

    for objective, missing in ((routine, "Aucun nouveau mail n'a été trouvé : il faut aussi chercher dans les spams."),
                               (routine, "Le bulletin d'octobre n'a pas été importé dans Drive."),
                               ("Trouve-moi les nouveaux mails", "Aucun nouveau mail n'a été trouvé.")):
        verdict["missing"] = missing
        assert await loop.verify(objective, history, answer, user["id"]) == (False, missing)


async def test_damaged_verdict_json_is_still_read(fake, user):
    """Tâche 379 : deux verdicts illisibles du petit contrôleur sur un conseil de fine-tuning, tâche finie « sans
    confirmation ». Un verdict au JSON abîmé reste lu ; sans aucun verdict, la tâche reste non confirmée."""
    from ely.agent import loop
    raw = {}
    fake.script = lambda model, system, messages, tools: raw["text"]

    raw["text"] = '{"done": true, "missing": ""'
    assert await loop.verify("Comment spécialiser Devstral ?", [], "Avec un LoRA.", user["id"]) == (True, "")
    raw["text"] = '[Analyse] {"done": false, "missing": "Il faut citer la commande "mlx_lm.lora" et ses options."}'
    assert await loop.verify("Comment spécialiser Devstral ?", [], "Avec un LoRA.", user["id"]) == (
        False, 'Il faut citer la commande "mlx_lm.lora" et ses options.')
    raw["text"] = '<think>"done": false ?</think>```json\n{"done": "true", "missing": ""}\n```'
    assert await loop.verify("Comment spécialiser Devstral ?", [], "Avec un LoRA.", user["id"]) == (True, "")
    raw["text"] = "Je ne sais pas."
    assert await loop.verify("Comment spécialiser Devstral ?", [], "Avec un LoRA.", user["id"]) == (None, "")


async def test_deep_research_done_with_a_single_search_is_relaunched_once(fake, user):
    """Tâche 371 : « fais une recherche approfondie… analyse de marché » de la traduction IDML, rendue par lfm3-omni-2b
    après un seul web_search (prix tirés des extraits, aucune page ouverte) ; le petit contrôleur acceptait."""
    from ely.agent import loop

    fake.script = script(lambda messages, tools: "")
    objective = ("Fais une recherche approfondie pour lister les solutions de traduction IDML, leurs prix, "
                 "et une analyse de marché du besoin.")

    def searched(*names):
        history = [{"role": "user", "content": objective}]
        for i, name in enumerate(names):
            history += [{"role": "assistant", "content": "", "tool_calls": [{"id": f"c{i}", "name": name, "arguments": {}}]},
                        {"role": "tool", "tool_call_id": f"c{i}", "name": name, "content": "Résultats…"}]
        return history

    answer = "| Solution | Prix |\n| IDML Translate | 25,75 € |"
    done, missing = await loop.verify(objective, searched("web_search"), answer, user["id"])
    assert done is False and "web_fetch" in missing

    # une seule relance ; une recherche réellement menée ou déléguée passe au contrôleur habituel
    relaunched = searched("web_search") + [{"role": "user", "kind": "control", "content": loop.rejection_note(missing, [])}]
    assert await loop.verify(objective, relaunched, answer, user["id"]) == (True, "")
    assert await loop.verify(objective, searched("web_search", "web_fetch", "web_fetch"), answer, user["id"]) == (True, "")
    assert await loop.verify(objective, searched("delegate"), answer, user["id"]) == (True, "")
    assert await loop.verify("Cherche un code promo Indy", searched("web_search"), answer, user["id"]) == (True, "")


async def test_link_to_a_file_never_written_is_relaunched_until_the_file_exists(fake, user):
    """« Génère un fichier markdown » : gemma-4-12b répondait avec un lien /files/… sans avoir appelé file_write, le
    contrôleur acceptait et la personne cliquait sur un fichier introuvable. Le lien est vérifié sans modèle."""
    def agent(messages, tools):
        controls = [str(m["content"]) for m in messages if m["role"] == "user" and "Contrôle automatique" in str(m["content"])]
        if not controls:
            return "J'ai généré le document : [Analyse statut](/files/Analyse%20statut.md)"
        if not tool_results(messages):
            assert "Analyse statut.md" in controls[-1] and "file_write" in controls[-1]
            return call("file_write", path="Analyse statut.md", content="# Statuts\nMicro-entreprise, EURL, SASU")
        return "Document créé : [Analyse statut](/files/Analyse%20statut.md)"

    fake.script = script(agent)
    cid = new_conversation(user)
    res = await runner.submit(user, cid, "Compare les statuts juridiques et génère un fichier markdown à télécharger")
    await wait_idle(cid)
    datas = [json.loads(m["data"]) for m in db.all("SELECT data FROM messages WHERE conversation_id = ? ORDER BY id", (cid,))]
    assert sum(1 for d in datas if d.get("kind") == "control") == 1
    assert (settings.user_dir(user["id"]) / "files" / "Analyse statut.md").is_file()
    assert datas[-1]["content"].startswith("Document créé") and db.val("SELECT status FROM runs WHERE id = ?", (res["run_id"],)) == "done"


async def test_relaunch_after_a_sent_report_says_not_to_send_it_again(fake, user, monkeypatch):
    """Nettoyage Gmail : le bilan était parti sur Telegram, puis chaque refus du contrôleur (preuves déjà apportées)
    faisait renvoyer un nouveau message ; quatre notifications pour une routine. La relance le dit explicitement."""
    from ely.tools import planning

    sent = []

    async def fake_notify(user_id, title, body, url=None, receipt=None, **kw):
        receipt.update(push_accepted=1, push_total=1, telegram_status="accepted", telegram_ids=[7], telegram_total=1)
        sent.append(body)
        return 1

    monkeypatch.setattr(planning, "send_notification", fake_notify)

    def agent(messages, tools):
        controls = [str(m["content"]) for m in messages if m["role"] == "user" and "Contrôle automatique" in str(m["content"])]
        if not tool_results(messages):
            return call("notify", title="Bilan", message="16 messages traités, 10 en corbeille.")
        if controls:
            assert "déjà été envoyé par notify" in controls[-1]
            return "Les documents étaient déjà classés dans Drive : rien à ajouter, bilan déjà transmis."
        return "Bilan envoyé sur Telegram."

    fake.script = script(agent, verdicts=[{"done": False, "missing": "prouver le classement des factures dans Drive"}])
    cid = new_conversation(user)
    res = await runner.submit(user, cid, "[Tâche planifiée #2] Nettoyer Gmail puis envoyer le bilan via notify", kind="scheduled")
    await wait_idle(cid)
    datas = [json.loads(m["data"]) for m in db.all("SELECT data FROM messages WHERE conversation_id = ? ORDER BY id", (cid,))]
    controls = [d["content"] for d in datas if d.get("kind") == "control"]
    assert len(controls) == 1 and "déjà été envoyé par notify" in controls[0], controls
    assert sent == ["16 messages traités, 10 en corbeille."]
    assert db.val("SELECT status FROM runs WHERE id = ?", (res["run_id"],)) == "done"


def test_address_requests_phrased_as_a_preference_are_recognised():
    """« Je préfère le tutoiement » n'était pas retenu : Franck a dû le redire un mois plus tard."""
    from ely.memory.learner import address_request

    assert address_request("Notes dans ta mémoire que je préfère le tutoiement. Je l'utilise pour te parler.") == "tu"
    assert address_request("Ely, je t'ai déjà dit que tu peux me tutoyer. Je préfère que tu me tutoie, stp.") == "tu"
    assert address_request("Finalement je préfère le vouvoiement.") == "vous"
    assert address_request("Arrête le tutoiement, s'il te plaît.") == "vous"
    assert address_request("Ne me tutoie pas.") == "vous"
    assert address_request("Comment dit-on le tutoiement en espagnol ?") is None


async def test_strong_model_on_request(fake, user):
    """« Prenez le modèle fort » : Ely y passe dès le premier appel. Une simple question sur le modèle fort ne
    change rien, et « utilise Opus » passe sur le modèle fort tant que Claude n'est pas relié."""
    with_strong_model(fake)
    q = runner.subscribe(user["id"])
    try:
        for text, expected, notice in (
            ("Prenez le modèle fort pour me résumer la loi de finances", "fort", "modèle fort demandé"),
            ("Le modèle fort répond-il vite ?", "agent", None),
            ("Utilise Opus pour comparer ces deux devis", "fort", "Claude Opus n'est pas encore relié"),
            ("use the strong model to plan my week", "fort", "modèle fort demandé"),
        ):
            fake.script, used = routed(lambda messages, tools: "Voici.")
            cid = new_conversation(user)
            await runner.submit(user, cid, text)
            await wait_idle(cid)
            notices = model_notices(q)
            assert used == [expected], (text, used)
            assert (notice is None and not notices) or any(notice in n for n in notices), (text, notices)
    finally:
        runner.unsubscribe(user["id"], q)


async def test_self_improvement_uses_its_own_model(fake, user):
    """Réglages → Modèles → Auto-amélioration : automatique = le modèle d'escalade ; un choix explicite s'applique
    à la session suivante, sans redémarrage. Les conversations ordinaires restent sur le modèle principal."""
    from ely.llm import registry
    from ely.selfdev.tools import start_session

    with_strong_model(fake)
    assert registry.roles_view()["selfdev"] == {"configured": "auto", "effective": "fake:fort", "effort": "high"}
    fake.script, used = routed(lambda messages, tools: "Rien à améliorer aujourd'hui.")
    cid = start_session(user, "Sois plus rapide sur Doctolib")
    await wait_idle(cid)
    assert used and set(used) == {"fort"}, used

    db.set_setting("model_selfdev", "fake:agent")  # choisi dans les réglages
    fake.script, used = routed(lambda messages, tools: "Rien à améliorer aujourd'hui.")
    start_session(user, "Sois plus fiable sur LinkedIn")
    await wait_idle(cid)
    assert used and set(used) == {"agent"}, used
    db.set_setting("model_selfdev", "auto")


def test_model_requests_are_recognised_only_as_requests():
    from ely.agent.loop import asked_model

    assert asked_model("Passe sur le modèle le plus puissant, s'il te plaît") == "strong"
    assert asked_model("Utilisez Claude Fable pour relire ce contrat") == "fable"
    assert asked_model("switch to the strongest model") == "strong"
    assert asked_model("Je n'utilise pas le modèle fort pour ça") is None
    assert asked_model("Quel est le modèle fort configuré ?") is None
    assert asked_model("Relis l'opus 3 de Chopin") is None


async def test_two_tasks_ending_together_both_enrich_the_profile(fake, user):
    """Deux tâches finissent en même temps : chacune apprend quelque chose sur Franck, et le profil garde les deux
    (la seconde mise à jour part de la première au lieu de l'écraser)."""
    from ely.agent.runner import save_message
    from ely.memory import store
    from ely.memory.learner import learn_from_run

    async def learner(model, system, messages, tools):
        text = last_user_text(messages)
        current = text.split("PROFIL ACTUEL :\n", 1)[1].split("\n\n", 1)[0]
        lines = [l for l in current.splitlines() if l.startswith("- ")]
        await asyncio.sleep(0.2)  # le modèle local prend son temps
        new = "- Ville : Poitiers" if "J'habite à Poitiers" in text else "- Prénom : Franck"
        return json.dumps({"profile": "## Identité\n" + "\n".join(lines + [new]), "facts": [], "skill": None})

    fake.script = learner
    runs = []
    for said in ("Je m'appelle Franck, retiens mon prénom.", "J'habite à Poitiers, retiens ma ville."):
        cid = new_conversation(user)
        run = db.insert("runs", conversation_id=cid, user_id=user["id"], status="done", objective=said, created_at=now(),
                        updated_at=now())
        for m in ({"role": "user", "content": said}, {"role": "assistant", "content": "C'est noté, je m'en souviendrai " * 6}):
            save_message(cid, run, m)
        runs.append((cid, run))
    await asyncio.gather(*(learn_from_run(user, cid, run) for cid, run in runs))
    profile = store.get_profile(user["id"])
    assert "Prénom : Franck" in profile and "Ville : Poitiers" in profile, profile


async def test_action_log_strips_external_wrapper_and_keeps_email_body(fake, user):
    """Tâche 441 : action_log coupait email_read à 350 car. AVEC l'en-tête externe (~90 car.) et les en-têtes mail,
    masquant « Periode 202610 » au contrôleur (trois refus en boucle)."""
    from ely.agent import loop
    from ely.tools import EXTERNAL_END, EXTERNAL_START

    body = (
        "De : Digiposte <ne-pas-repondre@digiposte.fr>\n"
        "À : franck.olv@gmail.com\n"
        "Date : Fri, 30 Oct 2026 11:39:11 +0000\n"
        "Objet : Digiposte : un nouveau document a été déposé dans votre coffre par DATASOLUTION\n\n"
        "Visualisez votre document directement dans votre espace\n\n"
        "Bonjour Franck,\n"
        "DATASOLUTION vous a mis à disposition un nouveau document : Periode 202610 - Matricule 00000617."
    )
    wrapped = f"{EXTERNAL_START.format(name='email_read')}\n{body}\n{EXTERNAL_END}"
    history = [
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "name": "email_read", "arguments": {"id": "1a18d3341ab55de8"}}]},
        {"role": "tool", "tool_call_id": "c1", "name": "email_read", "content": wrapped},
    ]
    log_text = loop.action_log(history)
    assert "Periode 202610 - Matricule 00000617" in log_text
    assert "⟦contenu externe" not in log_text and "⟦fin du contenu externe⟧" not in log_text


def test_action_log_keeps_browser_eval_evidence_at_end_of_result():
    """Routine #5 : le contrôleur ne voyait pas URL/heure après les lignes Gmail (>1000 caractères)."""
    from ely.agent import loop
    from ely.tools import EXTERNAL_END, EXTERNAL_START

    result = ("Résultat : {'rows': [{'id': '1a229428f14c552e', 'subject': 'Digiposte', "
              "'excerpt': '" + "contenu " * 100 + "'}, "
              "{'id': '1a18d3341ab55de8', 'subject': 'Digiposte'}], "
              "'counts': ['1–2 sur 2'], 'buttons': [{'label': 'Résultats suivants', "
              "'ariaDisabled': 'true'}], 'time': '2026-12-13T11:15:35Z', "
              "'url': 'https://mail.google.com/mail/u/0/#search/in%3Aanywhere'}")
    assert result.index("'url':") > 1000
    history = [
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "name": "browser", "arguments": {"action": "eval", "js": "extract Gmail rows"}}]},
        {"role": "tool", "tool_call_id": "c1", "name": "browser",
         "content": f"{EXTERNAL_START.format(name='browser')}\n{result}\n{EXTERNAL_END}"},
    ]
    log = loop.action_log(history)
    assert "'url': 'https://mail.google.com" in log
    assert "'time': '2026-12-13T11:15:35Z'" in log
    assert "'ariaDisabled': 'true'" in log
    assert "⟦contenu externe" not in log

    # Les autres lectures navigateur gardent leur plafond : pas de gros transfert au contrôleur.
    history[0]["tool_calls"][0]["arguments"]["action"] = "snapshot"
    history[1]["content"] = f"{EXTERNAL_START.format(name='browser')}\n{result * 20}\n{EXTERNAL_END}"
    assert len(loop.action_log(history)) < 1300


async def test_progress_of_a_local_model_reaches_the_page_even_during_the_check(fake, user, monkeypatch):
    """L'avancement s'affiche pendant la réponse et pendant le contrôle ; le texte du contrôleur, lui, ne sort jamais."""
    chat = fake.chat

    async def slow(model, system, messages, tools=None, on_delta=None, *rest):
        if on_delta:
            await on_delta("progress", {"phase": "read", "percent": 50, "tokens": 9000})
        return await chat(model, system, messages, tools, on_delta, *rest)

    monkeypatch.setattr(fake, "chat", slow)
    fake.script = script(lambda messages, tools: "Le marché ouvre à 8 h le samedi.")
    q = runner.subscribe(user["id"])
    conv = new_conversation(user)
    try:
        await runner.submit(user, conv, "À quelle heure ouvre le marché de Poitiers le samedi ?")
        await wait_idle(conv)
    finally:
        runner.unsubscribe(user["id"], q)
    events = []
    while not q.empty():
        events.append(q.get_nowait())
    kinds = [e["type"] if e["type"] != "status" else e.get("detail") for e in events]
    check = kinds.index("Vérification de l'objectif…")
    assert "progress" in kinds[:check] and "progress" in kinds[check:]
    assert "delta" not in kinds[check:]
    assert next(e for e in events if e["type"] == "progress")["percent"] == 50


def _agenda(count):
    """Résultat de calendar_list tel que rendu à l'agent : le dernier événement est le plus récent."""
    lines = [f"[evenement{i:02d}abcdefghijklmnop] 2026-{i + 1:02d}-10 09:00 → 09:30 : Consultation Dr Martin · 12 rue des Lilas, Poitiers"
             for i in range(count)]
    result = f"{count} événement(s) :\n" + "\n".join(lines)
    return [
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "name": "calendar_list", "arguments": {"query": "Martin"}}]},
        {"role": "tool", "tool_call_id": "c1", "name": "calendar_list", "content": result},
    ]


def test_action_log_keeps_last_calendar_event():
    """Tâche 584 : l'agenda coupé à 350 car. cachait le rendez-vous le plus récent, bonne réponse refusée."""
    from ely.agent import loop

    log = loop.action_log(_agenda(6))
    assert "2026-06-10 09:00" in log
    assert "coupé" not in log


def test_action_log_marks_cut_results():
    """Un résultat trop long est signalé comme coupé : le contrôleur ne doit pas conclure à une absence."""
    from ely.agent import loop

    log = loop.action_log(_agenda(12))
    assert "2026-01-10 09:00" in log and "2026-12-10 09:00" in log  # le début et la fin
    assert "2026-07-10 09:00" not in log
    assert "[… coupé" in log


async def test_verify_warns_that_cut_results_prove_no_absence(fake, user):
    from ely.agent import loop

    fake.script = lambda model, system, messages, tools: '{"done": true, "missing": ""}'
    await loop.verify("Quand était mon dernier rendez-vous ?", _agenda(12), "Le 10 décembre 2026.", user["id"])
    prompt = fake.calls[-1]["messages"][-1]["content"]
    assert "[… coupé" in prompt and "ne prouve pas que la réponse est fausse" in prompt


async def test_action_log_preserves_early_gmail_search_evidence_after_long_run(fake, user):
    """Run 486 : la première recherche spam était perdue après 88 captures du navigateur."""
    from ely.agent import loop

    def snapshot(query, count, last=False):
        return (f"Page : Résultats de recherche - Gmail\n"
                f"URL : https://mail.google.com/mail/u/0/#search/{query}\n"
                "## Texte visible\n" + "navigation\n" * 80 +
                f"{count}\nsur\n{count}\n" +
                ('[99] bouton "Résultats suivants" désactivé\n' if last else ''))

    history = [{"role": "tool", "name": "browser", "tool_call_id": "first", "content": snapshot("in%3Aspam", 3, True)}]
    history.extend({"role": "tool", "name": "browser", "tool_call_id": f"middle{i}", "content": snapshot("category%3Aupdates", 80)} for i in range(90))
    history.append({"role": "tool", "name": "browser", "tool_call_id": "last", "content": snapshot("in%3Aspam", 4, True)})
    log_text = loop.action_log(history, limit_chars=4000)
    assert "in%3Aspam : 3/3 ; dernière page confirmée" in log_text
    assert "in%3Aspam : 4/4 ; dernière page confirmée" in log_text
    assert "category%3Aupdates : 80/80 ; pagination non confirmée" in log_text
    assert len(log_text) <= 4000


async def test_action_log_does_not_infer_gmail_pagination_from_count(fake, user):
    from ely.agent import loop

    history = [{"role": "tool", "name": "browser", "tool_call_id": "one", "content":
                "URL : https://mail.google.com/mail/u/0/#search/in%3Aspam\n"
                "1\nsur\n1\n"}]
    assert "pagination non confirmée" in loop.action_log(history)


async def test_verify_receives_known_memories_from_dynamic_prompt(fake, user):
    """Tâche 441 : le contrôleur reçoit les souvenirs déjà injectés dans le contexte de l'agent afin de ne pas exiger
    de revérifier un document déjà marqué traité."""
    from ely.agent import loop
    from ely.memory import store

    assert loop.memories_section("# Personne\nFranck\n\n# Souvenirs pertinents\n- Fait A\n- Fait B\n\n# Connexions\nGoogle") == "- Fait A\n- Fait B"
    assert loop.memories_section("# Personne\nFranck") == ""

    await store.add_memory(user["id"], "Notification Digiposte id Gmail 1a18d3341ab55de8 période 202610 déjà archivée dans Drive BulletinsPaie/2026/10.", "fait")
    verify_prompts = []

    def fn(model, system, messages, tools):
        text = last_user_text(messages)
        if "contrôleur qualité" in text:
            verify_prompts.append(text)
            return '{"done": true, "missing": ""}'
        if not tool_results(messages):
            return call("remember", fact="vérification du jour")
        return "Aucun nouveau mail Digiposte pertinent ; 1a18d3341ab55de8 (202610) est déjà archivé."

    fake.script = fn
    cid = new_conversation(user)
    res = await runner.submit(user, cid, "[Tâche planifiée #5] Surveiller les nouveaux mails Digiposte DATASOLUTION ; sans nouveau mail, terminer immédiatement.", kind="scheduled")
    await wait_idle(cid)
    assert db.val("SELECT status FROM runs WHERE id = ?", (res["run_id"],)) == "done"
    assert verify_prompts and "1a18d3341ab55de8" in verify_prompts[0] and "SOUVENIRS CONNUS DE L'AGENT" in verify_prompts[0]


async def test_memories_are_not_mistaken_for_requests_by_the_verifier(fake, user):
    """Tâche 571 : « si je te confie la gestion d'une entreprise, penses-tu pouvoir y arriver ? » refusé quatre fois, le
    contrôleur réclamant la veille IA et la cohérence FB+/BAT+ lues dans les souvenirs. Un vrai manque reste un refus."""
    from ely.agent import loop

    prompts = []
    verdict = {"done": True, "missing": ""}

    def fn(model, system, messages, tools):
        prompts.append(last_user_text(messages))
        return json.dumps(verdict, ensure_ascii=False)

    fake.script = fn
    memories = "- Vérifier la cohérence FB+ dans BAT+"
    question = ("Ok. J'ai une question. Si je te confie la gestion d'une entreprise, incluant marketing, support, "
                "comptabilité, etc... Penses tu pouvoir y arriver ?")
    await loop.verify(question, [], "Oui, en partie.", user["id"], memories=memories)
    assert "cohérence FB+" not in prompts[-1] and "question hypothétique" in prompts[-1]

    # demande ordinaire, routine, ou ajout d'une action après la question : souvenirs transmis, comme contexte seulement
    for objective in ("Peux-tu envoyer la facture à Paul ?", "[Tâche planifiée #5] Si je te confie ce tri, peux-tu le faire ?",
                      question + "\nEnvoie aussi la facture à Paul."):
        await loop.verify(objective, [{"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "name": "email_search", "arguments": {}}]},
                                      {"role": "tool", "tool_call_id": "c1", "name": "email_search", "content": "1 e-mail"}],
                          "Voici.", user["id"], memories=memories)
        assert "cohérence FB+" in prompts[-1] and "PAS des demandes" in prompts[-1], objective
        assert "question hypothétique" not in prompts[-1], objective

    verdict.update(done=False, missing="La comptabilité n'est pas abordée dans la réponse.")
    assert await loop.verify(question, [], "Oui.", user["id"], memories=memories) == (False, verdict["missing"])


async def test_verify_prompt_forbids_schedule_demand_on_scheduled_runs(fake, user):
    """Tâches 439 & 440 : une exécution [Tâche planifiée #N] ne doit jamais exiger un appel schedule ; sur un blocage
    d'authentification tiers, le contrôleur ne doit pas relancer pour exiger ask_user."""
    from ely.agent import loop

    prompts = []

    def fn(model, system, messages, tools):
        prompts.append(last_user_text(messages))
        return '{"done": true, "missing": ""}'

    fake.script = fn
    history = [
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "name": "notify", "arguments": {"message": "Résumé"}}]},
        {"role": "tool", "tool_call_id": "c1", "name": "notify", "content": "Telegram : 1/1 partie(s) confirmée(s)"},
    ]
    await loop.verify("[Tâche planifiée #1] Chaque jour à 09h00, envoyer le résumé matinal via notify", history, "Envoyé.", user["id"])
    assert "ne JAMAIS exiger d'appeler l'outil schedule" in prompts[-1]
    assert "Modifier une routine" not in prompts[-1]
    assert "exiger ask_user" in prompts[-1]

    await loop.verify("Modifie ma routine matinale pour qu'elle passe à 8h30", history, "Modifiée.", user["id"])
    assert "Modifier une routine" in prompts[-1]
    assert "ne JAMAIS exiger d'appeler l'outil schedule" not in prompts[-1]


async def test_no_action_asked_covers_requiert_exige_necessite(fake, user):
    """Tâche 541 : le petit contrôleur refusait cinq fois avec « La demande ne requiert pas d'action » et
    « La demande n'exige pas d'action ». Ces formulations sont acceptées tant qu'aucun vrai manque n'est signalé."""
    from ely.agent import loop

    verdict = {}
    fake.script = lambda model, system, messages, tools: json.dumps({"done": False, **verdict}, ensure_ascii=False)

    for missing in (
        "La demande ne requiert pas d'action (envoyer, publier, créer). Les contrôles effectués ont été validés.",
        "La demande n'exige pas d'action, donc la tâche est entièrement satisfaite.",
        "La demande ne nécessite aucune action.",
        "Aucune action n'est exigée.",
    ):
        verdict["missing"] = missing
        assert await loop.verify("Nettoyer Gmail", [], "Terminé.", user["id"]) == (True, ""), missing

    for missing in (
        "La demande ne requiert pas de modification du site. Le rapport Markdown n'a pas été écrit.",
        "La demande ne requiert pas d'action : il faut quand même vérifier le dossier Spam.",
        "La demande requiert une action : envoyer le mail.",
    ):
        verdict["missing"] = missing
        assert await loop.verify("Génère un rapport .md", [], "Voici.", user["id"]) == (False, missing), missing


async def test_repeated_local_verifier_refusal_is_confirmed_by_remote_relay(fake, user, monkeypatch):
    """Tâche 544 : le petit contrôleur local refusait en boucle en exigeant un déploiement jamais demandé.
    Sur un premier refus, aucun relais distant n'est appelé ; dès le second (relay_on_refusal=True), le relais
    distant tranche une fois."""
    from ely.agent import loop
    from ely.llm import registry

    with_strong_model(fake)
    monkeypatch.setattr(loop, "LOCAL", ("fake",))
    monkeypatch.setattr(registry, "remote_relay", lambda role: "fake:fort")

    calls = []
    verdicts = {}

    def fn(model, system, messages, tools):
        calls.append(model)
        return json.dumps(verdicts[model], ensure_ascii=False)

    fake.script = fn
    verdicts["fast"] = {"done": False, "missing": "Déploiement du site non effectué."}
    verdicts["fort"] = {"done": True, "missing": ""}

    # 1er refus : le relais distant n'est pas interrogé
    assert await loop.verify("Génère un rapport .md", [], "Rapport écrit.", user["id"], relay_on_refusal=False) == (
        False, "Déploiement du site non effectué."
    )
    assert calls == ["fast"]

    # 2e refus : le relais distant valide la demande réellement satisfaite
    calls.clear()
    assert await loop.verify("Génère un rapport .md", [], "Rapport écrit.", user["id"], relay_on_refusal=True) == (True, "")
    assert calls == ["fast", "fort"]

    # si le relais distant confirme le manque, sa raison plus précise est renvoyée
    calls.clear()
    verdicts["fort"] = {"done": False, "missing": "Le fichier .md n'est pas encore créé."}
    assert await loop.verify("Génère un rapport .md", [], "Voici.", user["id"], relay_on_refusal=True) == (
        False, "Le fichier .md n'est pas encore créé."
    )
    assert calls == ["fast", "fort"]

    # si le relais distant échoue, le refus initial du contrôleur local est conservé
    calls.clear()

    def failing(model, system, messages, tools):
        calls.append(model)
        if model == "fort":
            raise RuntimeError("indisponible")
        return json.dumps({"done": False, "missing": "Rapport manquant."}, ensure_ascii=False)

    fake.script = failing
    assert await loop.verify("Génère un rapport .md", [], "Voici.", user["id"], relay_on_refusal=True) == (
        False, "Rapport manquant."
    )
    assert calls == ["fast", "fort"]


async def test_loop_relays_on_second_local_refusal(fake, user, monkeypatch):
    """Dans la boucle d'agent, le premier refus local déclenche l'escalade normale sans double-appel vérificateur ;
    si le contrôleur local refuse encore après la relance, le relais distant confirme et la tâche finit done."""
    from ely.agent import loop
    from ely.llm import registry

    with_strong_model(fake)
    monkeypatch.setattr(loop, "LOCAL", ("fake",))
    monkeypatch.setattr(registry, "remote_relay", lambda role: "fake:fort")

    verify_calls = []

    def fn(model, system, messages, tools):
        text = last_user_text(messages)
        if "contrôleur qualité" in text:
            verify_calls.append(model)
            if model == "fort":
                return '{"done": true, "missing": ""}'
            return '{"done": false, "missing": "Déploiement du site non effectué."}'
        return "Rapport Markdown généré."

    fake.script = fn
    cid = new_conversation(user)
    res = await runner.submit(user, cid, "Analyse la page tarifs et génère un rapport .md")
    await wait_idle(cid)
    assert db.val("SELECT status FROM runs WHERE id = ?", (res["run_id"],)) == "done"
    # 1er refus : fast seul ; 2e refus : fast puis confirmation par fort
    assert verify_calls == ["fast", "fast", "fort"], verify_calls
