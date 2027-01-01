"""Adaptateurs de modèles, testés contre de faux serveurs HTTP (format OpenAI et API Anthropic)."""
from __future__ import annotations

import json
import socket
import threading
import time

import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from ely.llm.anthropic_provider import AnthropicProvider
from ely.llm.base import LLMError, parse_json_loose
from ely.llm.openai_compat import OpenAICompatProvider, ThinkFilter

received: dict = {}


def sse(events):
    async def gen():
        for e in events:
            yield e
    return StreamingResponse(gen(), media_type="text/event-stream")


mock = FastAPI()


@mock.post("/v1/chat/completions")
@mock.post("/llamacpp/v1/chat/completions")
async def openai_chat(request: Request):
    body = await request.json()
    received["openai"] = body
    if body["model"] == "rate-limited":
        return JSONResponse({"error": "slow down"}, status_code=429)
    if body["model"] == "plafond":  # Gemini : plafond de dépenses mensuel atteint
        received["plafond"] = received.get("plafond", 0) + 1
        return JSONResponse({"error": {"code": 429, "message": "Your project has exceeded its monthly spending cap.",
                                       "status": "RESOURCE_EXHAUSTED"}}, status_code=429)
    if body["model"] == "trop-court":  # LM Studio : l'erreur arrive dans le flux, après un HTTP 200
        err = {"error": {"message": "Input does not fit in context length. The input has 87573 tokens"}}
        return sse([f"data: {json.dumps(err)}\n\n"])
    if body["model"] == "qwen4-trop-long":  # réponse réelle de llama-server
        return JSONResponse({"error": {"code": 400, "type": "exceed_context_size_error", "n_prompt_tokens": 70000, "n_ctx": 65536,
                                       "message": "request (70000 tokens) exceeds the available context size (65536 tokens), "
                                                  "try increasing it"}}, status_code=400)
    if body["model"] == "muet":  # LM Studio figé : la requête est acceptée, puis plus rien
        import asyncio

        await asyncio.sleep(30)
    if body["model"] == "sans-fin":  # modèle local qui boucle : il génère sans jamais s'arrêter
        async def endless():
            import asyncio

            while True:
                yield f"data: {json.dumps({'choices': [{'delta': {'content': 'encore '}}]})}\n\n"
                await asyncio.sleep(0.02)
        return StreamingResponse(endless(), media_type="text/event-stream")
    if body["model"] == "qwen4-35b-a3b":  # flux réel de llama-server : lecture de la demande, puis écriture
        speed = {"prompt_n": 2000, "predicted_per_second": 41.02}
        qchunks = [{"choices": [{"delta": {"content": None}}], "timings": {"predicted_n": 0, "predicted_per_second": 0.0},
                    "prompt_progress": {"total": 10000, "cache": 8000, "processed": n, "time_ms": 1}} for n in (8000, 9000, 10000)]
        qchunks += [{"choices": [{"delta": {"reasoning_content": "a"}}], "timings": {**speed, "predicted_n": n}} for n in range(1, 40)]
        qchunks += [{"choices": [{"delta": {"content": "Voilà."}, "finish_reason": "stop"}], "timings": {**speed, "predicted_n": 40}}]
        return sse([f"data: {json.dumps(c)}\n\n" for c in qchunks] + ["data: [DONE]\n\n"])
    if body["model"] == "gemini-multi-usage":  # Gemini renvoie usage sur chaque chunk (parfois 0 en fin de flux)
        gchunks = [
            {"choices": [{"delta": {"content": "Salut"}}], "usage": {"prompt_tokens": 100, "completion_tokens": 1}},
            {"choices": [{"delta": {"content": " !"}, "finish_reason": "stop"}],
             "usage": {"prompt_tokens": 100, "completion_tokens": 5, "prompt_tokens_details": {"cached_tokens": 60}}},
            {"choices": [], "usage": {"prompt_tokens": 0, "completion_tokens": 0}},
        ]
        return sse([f"data: {json.dumps(c)}\n\n" for c in gchunks] + ["data: [DONE]\n\n"])
    chunks = [
        {"choices": [{"delta": {"content": "<thi"}}]},
        {"choices": [{"delta": {"content": "nk>je réfléchis</think>Voici "}}]},
        {"choices": [{"delta": {"content": "la météo."}}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "weather", "arguments": '{"loca'}}]}}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": 'tion": "Lyon"}'}}]}}]},
        {"choices": [{"delta": {}, "finish_reason": "tool_calls"}], "usage": {"prompt_tokens": 12, "completion_tokens": 7}},
    ]
    return sse([f"data: {json.dumps(c)}\n\n" for c in chunks] + ["data: [DONE]\n\n"])


@mock.get("/v1/models")
async def models():
    return {"data": [{"id": "qwen3"}, {"id": "text-embedding-nomic"}]}


@mock.get("/llamacpp/v1/models")
async def llamacpp_models():  # réponse réelle de llama-server, champs inutiles en moins
    return {"object": "list", "data": [{"id": "qwen4-35b-a3b", "object": "model", "owned_by": "llamacpp",
                                        "meta": {"n_ctx": 65536, "n_ctx_train": 262144}}]}


@mock.get("/vision/v1/models")
async def vision_models():  # llama-server avec puis sans projecteur d'images, et un service qui n'annonce rien
    return {"object": "list", "data": [
        {"id": "muse", "architecture": {"input_modalities": ["text", "image", "video"], "output_modalities": ["text"]}},
        {"id": "gemma-4-sans-projecteur", "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]}},
        {"id": "gpt-4o"}]}


@mock.post("/v1/embeddings")
async def embeddings(request: Request):
    body = await request.json()
    return {"data": [{"index": i, "embedding": [0.1, 0.2, float(i)]} for i, _ in enumerate(body["input"])]}


@mock.post("/v1/messages")
async def anthropic_messages(request: Request):
    body = await request.json()
    received["anthropic"] = body
    received["anthropic_headers"] = dict(request.headers)

    def ev(name, data):
        return f"event: {name}\ndata: {json.dumps(data)}\n\n"

    msg = {"id": "msg_1", "type": "message", "role": "assistant", "model": body["model"], "content": [],
           "stop_reason": None, "stop_sequence": None,
           "usage": {"input_tokens": 50, "output_tokens": 1, "cache_read_input_tokens": 30, "cache_creation_input_tokens": 0}}
    events = [
        ev("message_start", {"type": "message_start", "message": msg}),
        ev("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": "", "signature": ""}}),
        ev("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "Il faut la météo."}}),
        ev("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "sig123"}}),
        ev("content_block_stop", {"type": "content_block_stop", "index": 0}),
        ev("content_block_start", {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}}),
        ev("content_block_delta", {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "Je regarde."}}),
        ev("content_block_stop", {"type": "content_block_stop", "index": 1}),
        ev("content_block_start", {"type": "content_block_start", "index": 2, "content_block": {"type": "tool_use", "id": "toolu_1", "name": "weather", "input": {}}}),
        ev("content_block_delta", {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": '{"location": '}}),
        ev("content_block_delta", {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": '"Paris"}'}}),
        ev("content_block_stop", {"type": "content_block_stop", "index": 2}),
        ev("message_delta", {"type": "message_delta", "delta": {"stop_reason": "tool_use", "stop_sequence": None}, "usage": {"output_tokens": 25}}),
        ev("message_stop", {"type": "message_stop"}),
    ]
    return sse(events)


@pytest.fixture(scope="module")
def server():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    srv = uvicorn.Server(uvicorn.Config(mock, host="127.0.0.1", port=port, log_level="error"))
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    srv.should_exit = True


HISTORY = [
    {"role": "user", "content": "Météo à Lyon ?"},
    {"role": "assistant", "content": "", "tool_calls": [{"id": "old1", "name": "web_search", "arguments": {"query": "x"}}],
     "thinking": [{"type": "thinking", "thinking": "t", "signature": "s"}], "model": "anthropic:claude-opus-5"},
    {"role": "tool", "tool_call_id": "old1", "name": "web_search", "content": "résultats",
     "images": [{"media_type": "image/jpeg", "data": "QUJD"}]},
    {"role": "user", "content": "et demain ?", "kind": "control"},
]


async def test_openai_compat_stream_with_think_tags_and_tools(server):
    p = OpenAICompatProvider("lmstudio", f"{server}/v1", "k")
    deltas = []

    async def on_delta(kind, text):
        deltas.append((kind, text))

    tools = [{"name": "weather", "description": "d", "parameters": {"type": "object", "properties": {}}}]
    r = await p.chat("gemma-4-26b", ["système"], HISTORY, tools, on_delta)
    assert r.text == "Voici la météo."
    assert r.tool_calls[0].name == "weather" and r.tool_calls[0].arguments == {"location": "Lyon"}
    assert ("thinking", "je réfléchis") in deltas
    assert r.input_tokens == 12 and r.model == "lmstudio:gemma-4-26b"
    body = received["openai"]
    assert body["messages"][0] == {"role": "system", "content": "système"}
    roles = [m["role"] for m in body["messages"]]
    assert roles == ["system", "user", "assistant", "tool", "user", "user"]  # image d'outil → message utilisateur
    assert body["messages"][2]["tool_calls"][0]["function"]["arguments"] == '{"query": "x"}'


async def test_openai_compat_errors_and_models(server):
    p = OpenAICompatProvider("groq", f"{server}/v1", "k")
    with pytest.raises(LLMError) as e:
        await p.chat("rate-limited", [], [{"role": "user", "content": "x"}])
    assert e.value.retryable
    models = await p.list_models()
    assert {m.id for m in models} == {"qwen3", "text-embedding-nomic"}
    assert [m.kind for m in models if m.id.startswith("text")] == ["embeddings"]
    vecs = await p.embed("text-embedding-nomic", ["a", "b"])
    assert len(vecs) == 2


def test_mistral_tool_ids_are_normalized():
    p = OpenAICompatProvider("mistral", "http://x", "k")
    msgs = p.convert_messages([], HISTORY, vision=True)
    tid = msgs[1]["tool_calls"][0]["id"]
    assert len(tid) == 9 and msgs[2]["tool_call_id"] == tid


async def test_gemini_requests_stream_usage_and_keeps_final_nonzero_usage(server):
    """En 24 h, les 96 appels gemini:gemini-4-helium enregistraient 0 token car « gemini » était dans
    NO_STREAM_OPTIONS : stream_options est désormais envoyé, le dernier usage non nul est conservé (sans somme ni
    remise à zéro), tandis que Mistral reste exclu."""
    gem = OpenAICompatProvider("gemini", f"{server}/v1", "k")
    r = await gem.chat("gemini-multi-usage", ["s"], [{"role": "user", "content": "x"}])
    assert received["openai"]["stream_options"] == {"include_usage": True}
    assert r.input_tokens == 100 and r.output_tokens == 5 and r.cached_tokens == 60

    mis = OpenAICompatProvider("mistral", f"{server}/v1", "k")
    await mis.chat("mistral-small", ["s"], [{"role": "user", "content": "x"}])
    assert "stream_options" not in received["openai"]


def test_anthropic_conversion():
    out = AnthropicProvider.convert_messages(HISTORY, "anthropic:claude-opus-5")
    assert [m["role"] for m in out] == ["user", "assistant", "user"]
    assert out[1]["content"][0]["type"] == "thinking"  # même modèle : réflexion conservée
    user_blocks = out[2]["content"]
    assert user_blocks[0]["type"] == "tool_result" and user_blocks[-1]["type"] == "text"
    assert user_blocks[0]["content"][1]["type"] == "image"
    other = AnthropicProvider.convert_messages(HISTORY, "anthropic:claude-sonnet-5")
    assert other[1]["content"][0]["type"] == "tool_use"  # autre modèle : réflexion retirée


async def test_anthropic_stream_via_sdk(server):
    p = AnthropicProvider("sk-test", base_url=server)
    deltas = []

    async def on_delta(kind, text):
        deltas.append((kind, text))

    tools = [{"name": "weather", "description": "Météo", "parameters": {"type": "object", "properties": {"location": {"type": "string"}}}}]
    r = await p.chat("claude-opus-5", ["stable", "dynamique"], HISTORY, tools, on_delta)
    assert r.text == "Je regarde."
    assert r.tool_calls[0].arguments == {"location": "Paris"}
    assert r.thinking and r.thinking[0]["signature"] == "sig123"
    assert ("thinking", "Il faut la météo.") in deltas and ("text", "Je regarde.") in deltas
    assert r.cached_tokens == 30 and r.input_tokens == 80
    body = received["anthropic"]
    assert body["cache_control"] == {"type": "ephemeral"}
    assert body["thinking"]["type"] == "adaptive" and body["output_config"]["effort"] == "high"
    assert body["fallbacks"] == "default"
    assert "server-side-fallback-2026-07-01" in received["anthropic_headers"].get("anthropic-beta", "")
    assert body["tools"][0]["input_schema"]["properties"]["location"]["type"] == "string"
    assert len(body["system"]) == 2
    # Haiku : ni réflexion adaptative ni effort, API non bêta
    await p.chat("claude-haiku-4-5", ["s"], [{"role": "user", "content": "x"}], None)
    body = received["anthropic"]
    assert "thinking" not in body and "output_config" not in body and "fallbacks" not in body
    await p.client.close()  # sinon le ramasse-miettes le ferme pendant un autre test, sur une boucle déjà fermée


def test_think_filter_split_tags():
    f = ThinkFilter()
    out = []
    for chunk in ["Bon", "jour <th", "ink>secret</th", "ink> fin"]:
        out += f.feed(chunk)
    out += f.flush()
    text = "".join(t for k, t in out if k == "text")
    think = "".join(t for k, t in out if k == "thinking")
    assert text == "Bonjour  fin" and think == "secret"


def test_parse_json_loose():
    assert parse_json_loose('Voici : ```json\n{"done": false, "missing": "a : b"}\n```') == {"done": False, "missing": "a : b"}
    assert parse_json_loose('<think>hmm</think> {"a": {"b": "}"}} fin') == {"a": {"b": "}"}}


async def test_anthropic_drops_rejected_optional_features(server):
    """Si l'API refuse une option récente, Ely la retire et réessaie au lieu d'abandonner Claude."""
    import anthropic

    p = AnthropicProvider("sk-test", base_url=server)
    calls = []
    real = p._chat

    async def flaky(model, ref, system, messages, tools, on_delta, max_tokens, effort, keep_thinking):
        calls.append(set(p.disabled))
        if "fallbacks" not in p.disabled:
            raise LLMError("anthropic: requête refusée (Unexpected beta header server-side-fallback)", status=400)
        return await real(model, ref, system, messages, tools, on_delta, max_tokens, effort, keep_thinking)

    p._chat = flaky
    r = await p.chat("claude-opus-5", ["s"], [{"role": "user", "content": "x"}], None)
    assert r.text == "Je regarde." and "fallbacks" in p.disabled and len(calls) == 2
    assert anthropic  # le SDK reste la voie d'appel
    await p.client.close()


async def test_a_model_that_never_stops_is_capped_then_replaced(server, fake, monkeypatch):
    """Un modèle local peut boucler sans fin (la routine du 30/09 est restée dix heures sur un seul appel) : Ely lui
    impose une longueur maximale de réponse et, passé le délai d'un appel, bascule sur le modèle suivant en le disant."""
    import sys

    from ely.db import db
    from ely.llm import registry

    registry_module = sys.modules["ely.llm.registry"]  # le paquet expose l'instance sous le même nom que le module

    lm = OpenAICompatProvider("lmstudio", server + "/v1", "lm-studio")
    await lm.chat("qwen3", ["s"], [{"role": "user", "content": "x"}])
    assert received["openai"]["max_tokens"] == 16000  # plafond envoyé aussi aux modèles locaux

    monkeypatch.setattr(registry_module, "CALL_DEADLINE", 1)
    registry.providers["lmstudio"] = lm
    db.set_setting("model_main", "lmstudio:sans-fin")
    db.set_setting("model_fallbacks", "fake:agent")
    fake.script = lambda **kw: "Réponse du modèle de secours."
    switches = []

    async def on_switch(ref, reason):
        switches.append((ref, reason))

    started = time.monotonic()
    resp = await registry.chat(role="main", system=["s"], messages=[{"role": "user", "content": "Routine du matin"}],
                               on_switch=on_switch)
    assert resp.text == "Réponse du modèle de secours." and resp.model == "fake:agent"
    assert time.monotonic() - started < 10  # un seul essai sur le modèle bloqué, pas trois
    assert any(ref == "fake:agent" and "lmstudio:sans-fin indisponible (pas de réponse complète" in why for ref, why in switches), switches


async def test_a_silent_local_model_is_skipped_at_once(server, fake):
    """LM Studio figé n'envoie plus rien : au premier délai réseau, Ely passe au modèle suivant, sans trois essais de
    15 minutes sur le même modèle (45 min perdues à chaque étape)."""
    from ely.db import db
    from ely.llm import registry

    registry.providers["lmstudio"] = OpenAICompatProvider("lmstudio", server + "/v1", "lm-studio", timeout=1)
    db.set_setting("model_main", "lmstudio:muet")
    db.set_setting("model_fallbacks", "fake:agent")
    fake.script = lambda **kw: "Réponse du modèle de secours."
    switches = []

    async def on_switch(ref, reason):
        switches.append(reason)

    started = time.monotonic()
    resp = await registry.chat(role="main", system=["s"], messages=[{"role": "user", "content": "x"}], on_switch=on_switch)
    assert resp.model == "fake:agent" and time.monotonic() - started < 5
    assert any("lmstudio:muet indisponible" in why and "aucune réponse" in why for why in switches), switches


async def test_spending_cap_is_not_retried_and_streamed_overflow_asks_to_condense(server, fake):
    """Tâche 563 : Gemini au plafond de dépenses était réessayé à chaque étape, puis LM Studio refusait un historique
    trop long par une erreur dans le flux, prise pour une panne : la routine échouait au lieu de condenser."""
    from ely.db import db
    from ely.llm import registry

    registry.providers["gemini"] = OpenAICompatProvider("gemini", server + "/v1", "k")
    registry.providers["lmstudio"] = OpenAICompatProvider("lmstudio", server + "/v1", "lm-studio")
    db.set_setting("model_main", "gemini:plafond")
    db.set_setting("model_fallbacks", "lmstudio:trop-court")
    received["plafond"] = 0
    with pytest.raises(LLMError) as e:
        await registry.chat(role="main", system=["s"], messages=[{"role": "user", "content": "x"}])
    assert e.value.kind == "context" and e.value.model == "lmstudio:trop-court"
    assert received["plafond"] == 1 and registry.stalled.get("gemini:plafond", 0) > time.time()

    with pytest.raises(LLMError) as e:  # une simple limite de débit reste réessayable
        await registry.providers["gemini"].chat("rate-limited", [], [{"role": "user", "content": "x"}])
    assert e.value.retryable and e.value.kind == "error"


async def test_a_removed_provider_is_no_longer_offered(fake):
    """Clé retirée du .env, abonnement déconnecté : après « Actualiser les modèles », ses modèles ne sont plus proposés
    et il n'apparaît plus « ok » parmi les fournisseurs."""
    from ely.llm import registry
    from ely.llm.base import ModelInfo

    registry.catalog["geminicli"] = [ModelInfo(id="gemini-3.8-flash", provider="geminicli")]
    registry.status["geminicli"] = "ok (1 modèles)"
    await registry.refresh()
    refs = [m["ref"] for m in registry.all_models()]
    assert not any(r.startswith("geminicli:") for r in refs) and "geminicli" not in registry.status
    assert refs and all(r.startswith("fake:") for r in refs) and registry.reachable("fake")


def test_memory_prefers_a_multilingual_embedding_model(fake):
    """La mémoire d'Ely est en français : en choix automatique, Qwen3-Embedding passe avant nomic-embed (surtout
    entraîné sur l'anglais) quand LM Studio a les deux ; sans lui, nomic-embed reste pris."""
    from conftest import FakeProvider

    from ely.llm import registry
    from ely.llm.base import ModelInfo

    local = FakeProvider("lmstudio")
    nomic = ModelInfo(id="text-embedding-nomic-embed-text-v1.5@q8_0", provider="lmstudio", kind="embeddings")
    qwen = ModelInfo(id="text-embedding-qwen3-embedding-0.6b", provider="lmstudio", kind="embeddings")
    registry.providers["lmstudio"] = local
    registry.status["lmstudio"] = "ok (3 modèles)"
    registry.catalog["lmstudio"] = [ModelInfo(id="qwen/qwen3.5-9b", provider="lmstudio"), nomic, qwen]
    assert registry.resolve("embed") == "lmstudio:text-embedding-qwen3-embedding-0.6b"
    registry.catalog["lmstudio"] = [ModelInfo(id="qwen/qwen3.5-9b", provider="lmstudio"), nomic]
    assert registry.resolve("embed") == "lmstudio:text-embedding-nomic-embed-text-v1.5@q8_0"


async def test_llamacpp_reports_the_context_it_was_started_with(server):
    """llama-server annonce le contexte réellement chargé (meta.n_ctx) : en croyant disposer de 128 000 tokens, Ely ne
    condenserait l'historique qu'après des refus."""
    p = OpenAICompatProvider("llamacpp", f"{server}/llamacpp/v1", "")
    assert [m.context for m in await p.list_models()] == [65536]


async def test_a_model_sees_images_when_its_server_says_so(server):
    """Modèle au nom inconnu (servi par Colab, llama.cpp…) : Ely retirait ses images alors que le serveur les accepte."""
    p = OpenAICompatProvider("custom", f"{server}/vision/v1", "")
    assert {m.id: m.vision for m in await p.list_models()} == {"muse": True, "gemma-4-sans-projecteur": False, "gpt-4o": True}
    assert p.info("muse").vision


async def _progress(server, name, path="/v1"):
    seen = []

    async def on_delta(kind, data):
        if kind == "progress":
            seen.append(data)

    p = OpenAICompatProvider(name, f"{server}{path}", "")
    await p.list_models()
    resp = await p.chat("qwen4-35b-a3b", ["s"], [{"role": "user", "content": "?"}], on_delta=on_delta)
    assert resp.text == "Voilà."
    return seen


async def test_llamacpp_tells_how_far_it_is(server):
    """La part lue ne compte pas ce que le cache avait déjà ; l'écriture n'est pas transmise à chaque token."""
    seen = await _progress(server, "llamacpp")
    assert received["openai"]["return_progress"] and received["openai"]["timings_per_token"]
    assert [(p["percent"], p["tokens"]) for p in seen if p["phase"] == "read"] == [(0, 2000), (50, 2000), (100, 2000)]
    written = [p for p in seen if p["phase"] == "write"]
    assert written[0] == {"phase": "write", "tokens": 1, "speed": 41} and len(written) < 5


async def test_a_remote_llamacpp_tells_how_far_it_is(server):
    """Serveur Colab, déclaré comme fournisseur « custom » : il s'annonce lui-même comme llama.cpp."""
    assert {p["phase"] for p in await _progress(server, "custom", "/llamacpp/v1")} == {"read", "write"}
    assert await _progress(server, "custom") == [] and "return_progress" not in received["openai"]


async def test_other_providers_are_not_asked_for_progress(server):
    assert await _progress(server, "lmstudio") == []
    assert "return_progress" not in received["openai"] and "timings_per_token" not in received["openai"]


async def test_llamacpp_context_overflow_is_recognized(server):
    """Son message (« exceeds the available context size ») doit faire condenser l'historique, pas abandonner le modèle."""
    p = OpenAICompatProvider("llamacpp", f"{server}/v1", "")
    with pytest.raises(LLMError) as e:
        await p.chat("qwen4-trop-long", [], [{"role": "user", "content": "x"}])
    assert e.value.kind == "context"


async def test_llamacpp_is_configured_by_its_address_and_counts_as_local(server, fake, monkeypatch):
    """Local et gratuit : choisi d'office quand il est seul, écarté tant qu'il ne répond pas, et jamais pris pour un
    relais distant quand un modèle local est bloqué."""
    from ely import config
    from ely.db import db
    from ely.llm import registry

    monkeypatch.setenv("LLAMACPP_BASE_URL", f"{server}/llamacpp/v1/")
    monkeypatch.setattr(config.settings, "llamacpp_url", config.Settings().llamacpp_url)
    monkeypatch.setattr(config.settings, "lmstudio_url", "")
    registry.build_providers()
    await registry.refresh()
    db.set_setting("model_main", "auto")
    db.set_setting("model_fast", "auto")
    db.set_setting("model_local", "auto")
    assert registry.resolve("main") == registry.resolve("local") == "llamacpp:qwen4-35b-a3b"
    assert registry.remote_relay("main") is None
    registry.status["llamacpp"] = "injoignable : éteint"
    assert registry.resolve("main") is None and registry.unreachable_local() == ["llamacpp"]


async def test_a_scheduled_task_starts_on_llamacpp(fake, user):
    """Le modèle local commence aussi les routines ; celle-ci n'agit pas, l'escalade prend le relais."""
    from conftest import FakeProvider, new_conversation, wait_idle

    from ely.agent.runner import runner
    from ely.db import db
    from ely.llm import registry

    local = FakeProvider("llamacpp")
    local.script = fake.script = lambda **k: '{"done": true, "missing": ""}'
    registry.providers["llamacpp"], registry.catalog["llamacpp"], registry.status["llamacpp"] = local, local.models, "ok"
    db.set_setting("model_main", "llamacpp:agent")
    db.set_setting("model_strong", "fake:agent")
    cid = new_conversation(user)
    await runner.submit(user, cid, "[Tâche planifiée #1] Relève les actualités", kind="scheduled")
    await wait_idle(cid)
    assert local.calls and any(c["model"] == "agent" and c["tools"] for c in fake.calls)
