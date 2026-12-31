"""Identifiants directs remplacés par des alias dans ce qui part vers un modèle distant, rétablis au retour."""
from __future__ import annotations

import json

import pytest
from conftest import call, last_user_text, new_conversation, wait_idle

from ely.agent.runner import runner
from ely.config import settings
from ely.db import db
from ely.llm import mask, registry

TEXT = ("Écris à paul.martin@exemple.fr (06 12 34 56 78, +32 470 12 34 56), IBAN FR76 3000 6000 0112 3456 7890 189, "
        "carte 4111 1111 1111 1111, sécu 1 85 05 78 006 084 36.")
SECRETS = ("paul.martin", "06 12 34 56 78", "470 12", "3000 6000", "4111 1111", "006 084")


def test_round_trip_is_exact_and_stable(user):
    hidden = mask.mask(TEXT, user["id"])
    assert not any(s in hidden for s in SECRETS), hidden
    assert mask.unmask(hidden, user["id"]) == TEXT
    assert mask.mask(TEXT, user["id"]) == hidden  # mêmes alias : le cache du prompt reste valable
    assert mask.mask(hidden, user["id"]) == hidden  # un alias n'est jamais masqué à son tour


@pytest.mark.parametrize("text", ["Rendez-vous le 27/01/2027 à 15h00", "commande 1234 5678 9012 3456", "Réf. 20261230221537",
                                  "version 8.1.2 (c) 2000-2026", "https://www.amazon.fr/dp/B0HLY1QLGF", "ISBN-13: 979-8178883730",
                                  "1 200 000,00 euros HT", "contact99999@masque.invalid"])
def test_ordinary_numbers_are_left_alone(user, text):
    assert mask.mask(text, user["id"]) == text


def test_one_account_never_reads_the_aliases_of_another(user):
    from ely import auth

    hidden = mask.mask("a@b.fr", user["id"])
    other = auth.create_user("autre-masque@x.fr", "Autre", "motdepasse")
    assert mask.unmask(hidden, other["id"]) == hidden


async def test_an_alias_cut_in_two_while_streaming_is_restored(user):
    got = []

    async def on_delta(kind, text):
        got.append(text)

    hidden = mask.mask("Envoyé à paul@exemple.fr et au 06 12 34 56 78, voilà [note] fin.", user["id"])
    for size in (1, 3, 7):
        got.clear()
        u = mask.Unmasker(on_delta, user["id"])
        for i in range(0, len(hidden), size):
            await u("text", hidden[i:i + size])
        await u.flush()
        assert "".join(got) == "Envoyé à paul@exemple.fr et au 06 12 34 56 78, voilà [note] fin."


@pytest.mark.parametrize("on", [True, False])
async def test_the_remote_model_sees_aliases_and_the_tool_gets_the_real_value(fake, user, monkeypatch, on):
    monkeypatch.setattr(settings, "mask_identifiers", on)

    def fn(model, system, messages, tools):
        if "contrôleur qualité" in last_user_text(messages):
            return '{"done": true}'
        if not tools:
            return "Titre"
        if not any(m["role"] == "tool" for m in messages):
            mail = last_user_text(messages).split()[-1]
            return call("contacts_save", name="Paul", email=mail)
        return f"C'est fait : {[m for m in messages if m['role'] == 'user'][0]['content'].split()[-1]} ajouté."

    fake.script = fn
    cid = new_conversation(user)
    await runner.submit(user, cid, "Ajoute Paul à mes contacts : paul@exemple.fr")
    await wait_idle(cid)
    assert db.val("SELECT email FROM contacts WHERE user_id = ? AND name = 'Paul'", (user["id"],)) == "paul@exemple.fr"
    last = json.loads(db.val("SELECT data FROM messages WHERE conversation_id = ? AND role = 'assistant' ORDER BY id DESC LIMIT 1", (cid,)))
    assert "paul@exemple.fr" in last["content"]
    sent = json.dumps([[c["system"], c["messages"]] for c in fake.calls], ensure_ascii=False)
    assert ("paul@exemple.fr" in sent) is (not on)


def test_a_local_model_receives_everything(monkeypatch):
    monkeypatch.setattr(settings, "mask_identifiers", True)
    assert mask.active("chatgpt") and not mask.active("llamacpp") and not mask.active("lmstudio")
    assert registry
