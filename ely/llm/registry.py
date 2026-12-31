"""Catalogue des modèles, choix automatique par rôle et chaîne de repli.

Rôles :
  main   : l'agent (raisonnement + outils)
  strong : escalade quand l'agent piétine (optionnel)
  fast   : contrôles rapides (vérification d'objectif, compaction)
  local  : tâches de fond gratuites (mémoire, titres) — LM Studio de préférence
  embed  : vecteurs pour la mémoire
  selfdev: auto-amélioration (par défaut Claude Opus par l'Agent SDK si son jeton est présent, sinon le modèle
           d'escalade, sinon le principal) ; les modèles « claude:… » sont confiés à claude_agent, pas à chat()

Les choix de l'administrateur (base de données) priment sur le .env et sont relus
à chaque appel : un réglage enregistré s'applique immédiatement.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Awaitable, Callable

from .. import vault
from . import mask
from ..config import settings
from ..db import db, now
from . import claude_agent
from .anthropic_provider import AnthropicProvider
from .chatgpt_provider import ChatGPTProvider
from .base import DeltaCallback, LLMError, LLMResponse, ModelInfo
from .openai_compat import OpenAICompatProvider

log = logging.getLogger("ely.llm")

ROLES = ("main", "strong", "selfdev", "fast", "local", "embed")
# Effort de raisonnement des rôles qui agissent, réglable par l'admin : « medium » suffit aux demandes courantes
# (actualités, e-mails…), « high » réfléchit plus longtemps et consomme davantage (tokens, quota de l'abonnement)
EFFORT_DEFAULTS = {"main": "medium", "strong": "high", "selfdev": "high"}
EFFORTS = ("medium", "high")
# Durée maximale d'un appel de modèle, flux compris : au-delà (génération sans fin, serveur figé), on passe au suivant
CALL_DEADLINE = 20 * 60
# Un modèle qui vient de rester muet passe en fin de chaîne pendant ce temps : l'étape suivante ne l'attend pas encore
STALL_PENALTY = 10 * 60
# Modèle local qui ne fait que réfléchir depuis ce temps, sans écrire ni agir : le suivant de la chaîne prend le relais
# (gemma-4-12b a réfléchi 16 000 tokens sur une question fiscale, plus de 20 minutes, pour une réponse vide)
THINK_DEADLINE = 5 * 60
# Fournisseur local injoignable (LM Studio lancé après Ely, redémarré…) : revérifié au plus une fois par minute
LOCAL = ("lmstudio", "llamacpp", "ollama")
RECHECK = 60

# Préférences de choix automatique (motifs appliqués aux modèles découverts)
PREFS: dict[str, list[tuple[str, list[str]]]] = {
    "main": [
        ("anthropic", [r"^claude-opus-5$", r"^claude-opus-4-8$", r"^claude-sonnet-5$"]),
        ("chatgpt", [r"^gpt-5\.\d+$", r"gpt"]),
        ("openai", [r"^gpt-5\.\d+$", r"^gpt-5$", r"^gpt-4\.1$", r"^gpt-4o$"]),
        ("gemini", [r"^gemini-3(\.\d+)?-pro", r"^gemini-2\.5-pro$"]),
        ("openrouter", [r"^anthropic/claude-opus-5$", r"^anthropic/claude-sonnet", r"^openai/gpt-5"]),
        ("deepseek", [r"deepseek-v\d+-pro", r"^deepseek-chat$"]),
        ("mistral", [r"^mistral-large-latest$", r"^mistral-medium-latest$"]),
        ("xai", [r"^grok-4"]), ("moonshot", [r"kimi-k\d"]), ("qwen", [r"qwen3?-max"]), ("zhipu", [r"glm-4\.\d"]),
        ("groq", [r"kimi|gpt-oss-120b|llama-4"]), ("cerebras", [r".*"]), ("together", [r".*"]), ("custom", [r".*"]),
        ("lmstudio", [r"gemma-4-26b", r"qwen3\.5", r"qwen3-30b", r"gpt-oss", r"gemma-4-12b", r"ministral-3-14b"]),
        ("llamacpp", [r".*"]), ("ollama", [r".*"]),
    ],
    "fast": [
        ("anthropic", [r"^claude-haiku-4-5$"]),
        ("openai", [r"^gpt-5(\.\d+)?-mini$", r"^gpt-4\.1-mini$", r"^gpt-4o-mini$"]),
        ("gemini", [r"^gemini-\d(\.\d+)?-flash$", r"flash"]),
        ("deepseek", [r"deepseek-v\d+-flash", r"^deepseek-chat$"]),
        ("mistral", [r"^mistral-small-latest$"]),
        ("groq", [r"gpt-oss|llama"]), ("openrouter", [r"haiku|mini|flash"]),
        ("lmstudio", [r"gemma-4-26b", r"qwen3\.5", r"gemma-4-12b", r"gpt-oss", r"gemma-4-e4b"]),
    ],
    "local": [
        ("lmstudio", [r"gemma-4-26b", r"qwen3\.5", r"gemma-4-12b", r"qwen3", r"gpt-oss", r"gemma-4-e4b", r"ministral"]),
        ("llamacpp", [r".*"]), ("ollama", [r".*"]),
    ],
    "embed": [  # Qwen3-Embedding d'abord : multilingue, la mémoire d'Ely est en français (nomic v1.5 vise l'anglais)
        ("lmstudio", [r"qwen3-embedding", r"nomic-embed", r"embed"]),
        ("ollama", [r"qwen3-embedding", r"embed"]),
        ("openai", [r"^text-embedding-3-small$"]),
        ("gemini", [r"embedding"]),
        ("mistral", [r"^mistral-embed$"]),
    ],
}
STATIC_FALLBACK = {
    "anthropic": ["claude-opus-5", "claude-sonnet-5", "claude-haiku-4-5"],
    "openai": ["gpt-5", "gpt-5-mini", "text-embedding-3-small"],
    "gemini": ["gemini-2.5-pro", "gemini-2.5-flash", "gemini-embedding-001"],
    "mistral": ["mistral-large-latest", "mistral-small-latest", "mistral-embed"],
    "deepseek": ["deepseek-chat"],
    "openrouter": ["anthropic/claude-opus-5"],
}
# Sans coût au token : un repli automatique peut y aller même si personne ne les a choisis
FREE_PROVIDERS = ("chatgpt", "lmstudio", "llamacpp", "ollama")
# Prix indicatifs ($ / million de tokens entrée, sortie, relecture du cache) pour le tableau de bord ;
# le préfixe le plus précis d'abord (claude-fable-5-1 avant claude-fable-5)
PRICES = {
    "claude-fable-5-1": (10, 50, 0.25), "claude-fable-5": (10, 50, 1), "claude-opus-5-5": (4, 20, 0.2),
    "claude-opus-5": (5, 25, 0.5), "claude-opus-4": (5, 25, 0.5), "claude-sonnet-5": (2, 10, 0.2),
    "claude-sonnet-4": (3, 15, 0.3), "claude-haiku-4-5": (1, 5, 0.1),
}


def think_limit(on_delta: DeltaCallback) -> DeltaCallback:
    start, wrote = time.monotonic(), False

    async def guarded(kind: str, text: str) -> None:
        nonlocal wrote
        if kind == "progress":  # avancement seul : ni réflexion, ni réponse
            if on_delta:
                await on_delta(kind, text)
            return
        wrote = wrote or kind != "thinking"
        if not wrote and time.monotonic() - start > THINK_DEADLINE:
            raise LLMError(f"réflexion sans réponse depuis {THINK_DEADLINE / 60:.0f} min", retryable=True, kind="timeout")
        if on_delta:
            await on_delta(kind, text)
    return guarded


def cost_of(model_ref: str, input_tokens: int, output_tokens: int, cached_tokens: int) -> float:
    """Coût en $ ; `input_tokens` comprend le cache : relu au prix du cache, écrit au prix d'entrée."""
    mid = model_ref.split(":", 1)[-1]
    for prefix, (pi, po, pc) in PRICES.items():
        if mid.startswith(prefix):
            return ((input_tokens - cached_tokens) * pi + cached_tokens * pc + output_tokens * po) / 1e6
    return 0.0


class Registry:
    def __init__(self) -> None:
        self.providers: dict[str, AnthropicProvider | OpenAICompatProvider] = {}
        self.catalog: dict[str, list[ModelInfo]] = {}
        self.status: dict[str, str] = {}
        self.refreshed_at = 0.0
        self.checked_local = 0.0
        self.stalled: dict[str, float] = {}  # modèle -> fin de sa mise à l'écart
        self._lock = asyncio.Lock()
        self.build_providers()

    def build_providers(self) -> None:
        p: dict = {}
        if settings.anthropic_api_key:
            p["anthropic"] = AnthropicProvider(settings.anthropic_api_key)
        if db.get_setting("chatgpt_auth"):  # abonnement ChatGPT importé depuis le CLI Codex
            p["chatgpt"] = ChatGPTProvider()
        for name, (url, key) in settings.openai_compat_keys().items():
            p[name] = OpenAICompatProvider(name, url, key)
        if settings.lmstudio_url:
            p["lmstudio"] = OpenAICompatProvider("lmstudio", settings.lmstudio_url, "lm-studio", timeout=900)
        if settings.llamacpp_url:
            p["llamacpp"] = OpenAICompatProvider("llamacpp", settings.llamacpp_url, timeout=900)
        if settings.ollama_url:
            p["ollama"] = OpenAICompatProvider("ollama", settings.ollama_url, "ollama", timeout=900)
        self.providers = p

    async def refresh(self, names: list[str] | None = None) -> None:
        """Interroge chaque fournisseur (ou ceux nommés) pour connaître ses modèles, en parallèle."""
        async with self._lock:
            async def one(name, prov):
                try:
                    models = await asyncio.wait_for(prov.list_models(), 12)
                    self.catalog[name] = models
                    self.status[name] = f"ok ({len(models)} modèles)"
                    short = [m.id for m in models if name == "lmstudio" and m.loaded and m.kind == "llm" and m.context < 16000]
                    if short:
                        self.status[name] += (f" · ⚠️ contexte trop court pour {', '.join(short)} : "
                                              "règle au moins 32768 tokens dans LM Studio")
                except Exception as e:  # fournisseur éteint, clé invalide…
                    fallback = [ModelInfo(id=m, provider=name) for m in STATIC_FALLBACK.get(name, [])]
                    self.catalog[name] = fallback
                    prov.models = fallback
                    self.status[name] = f"injoignable : {str(e)[:120]}"
            await asyncio.gather(*(one(n, p) for n, p in self.providers.items() if names is None or n in names))
            if names is None:
                for gone in (set(self.catalog) | set(self.status)) - set(self.providers):  # clé retirée, abonnement coupé
                    self.catalog.pop(gone, None)
                    self.status.pop(gone, None)
                self.refreshed_at = time.time()

    async def ensure_catalog(self) -> None:
        if not self.refreshed_at or time.time() - self.refreshed_at > 1800:
            await self.refresh()
        elif (down := self.unreachable_local()) and time.time() - self.checked_local > RECHECK:
            self.checked_local = time.time()
            await self.refresh(down)

    def unreachable_local(self) -> list[str]:
        """Fournisseurs locaux configurés mais injoignables : écartés du choix automatique tant qu'ils le restent."""
        return [n for n in LOCAL if n in self.providers and not self.reachable(n)]

    def reachable(self, name: str) -> bool:
        return self.status.get(name, "").startswith("ok")

    def all_models(self) -> list[dict]:
        out = []
        for name, models in self.catalog.items():
            for m in models:
                out.append({"ref": m.ref, "provider": name, "id": m.id, "kind": m.kind, "vision": m.vision,
                            "loaded": m.loaded, "context": m.context, "reachable": self.reachable(name)})
        return out

    # ------------------------------------------------------------------ choix automatique
    def _pick(self, role: str, exclude_providers: set[str] = frozenset()) -> str | None:
        for prov, patterns in PREFS.get(role, []):
            if prov not in self.providers or prov in exclude_providers:
                continue
            if prov in LOCAL and not self.reachable(prov):
                continue
            kind = "embeddings" if role == "embed" else "llm"
            models = [m for m in self.catalog.get(prov, []) if m.kind == kind or (role == "embed" and "embed" in m.id)]
            if prov == "lmstudio" and role != "embed":
                models.sort(key=lambda m: not m.loaded)  # modèles déjà chargés d'abord
            for pat in patterns:
                for m in models:
                    if re.search(pat, m.id, re.I):
                        return m.ref
        return None

    def configured(self, role: str) -> str:
        """Choix explicite (admin > .env), ou '' si automatique."""
        v = (db.get_setting(f"model_{role}") or getattr(settings, f"model_{role}", "auto") or "auto").strip()
        return "" if v in ("auto", "") else v

    def effort(self, role: str) -> str:
        """Effort de raisonnement d'un rôle : choix de l'admin, sinon son défaut ; « high » hors des rôles réglables."""
        if role not in EFFORT_DEFAULTS:
            return "high"
        v = db.get_setting(f"effort_{role}")
        return v if v in EFFORTS else EFFORT_DEFAULTS[role]

    def resolve(self, role: str) -> str | None:
        explicit = self.configured(role)
        if explicit:
            return explicit
        if role == "strong":
            return None
        if role == "selfdev":  # le plus capable disponible : Claude Opus, l'escalade, sinon le principal
            return claude_agent.auto_model() or self.resolve("strong") or self.resolve("main")
        pick = self._pick(role)
        if pick:
            return pick
        if role in ("fast", "local"):
            return self._pick("fast") or self._pick("main")
        return None

    def fallbacks_configured(self) -> str:
        return (db.get_setting("model_fallbacks") or settings.model_fallbacks or "auto").strip() or "auto"

    def chain(self, role: str = "main", preferred: str | None = None) -> list[str]:
        """Modèle du rôle puis replis. En automatique : les modèles choisis pour les autres rôles, puis les
        gratuits (abonnement, local). Jamais un modèle payant que personne n'a choisi."""
        first = preferred or self.resolve(role) or self.resolve("main")
        out: list[str] = [first] if first else []
        fb = self.fallbacks_configured()
        if fb != "auto":
            out += [x.strip() for x in fb.split(",") if x.strip()]
        else:
            out += [ref for r in ("main", "strong", "fast") if (ref := self.resolve(r))]
            used = {r.split(":", 1)[0] for r in out}
            for prov in FREE_PROVIDERS:
                others = set(self.providers) - {prov}
                pick = prov not in used and (self._pick("main", exclude_providers=others) or self._pick("fast", exclude_providers=others))
                if pick:
                    out.append(pick)
        seen, uniq = set(), []
        for r in out:
            if r not in seen:
                seen.add(r)
                uniq.append(r)
        return uniq

    def remote_relay(self, role: str) -> str | None:
        """Premier modèle distant déjà choisi (chaîne du rôle, sinon strong/main) pour relayer des locaux bloqués."""
        candidates: list[str] = []
        for ref in [*self.chain(role), self.resolve("strong"), self.resolve("main")]:
            if ref and ref.partition(":")[0] not in LOCAL and ref not in candidates:
                candidates.append(ref)
        if not candidates:
            return None
        now_t = time.time()
        return next((r for r in candidates if self.stalled.get(r, 0) <= now_t), candidates[0])

    def provider_for(self, ref: str):
        prov, _, model = ref.partition(":")
        if prov not in self.providers:
            raise LLMError(f"fournisseur « {prov} » non configuré", kind="not_found")
        return self.providers[prov], model

    def info(self, ref: str) -> ModelInfo:
        prov, model = self.provider_for(ref)
        return prov.info(model)

    # ------------------------------------------------------------------ appels
    async def chat(self, *, role: str = "main", model: str | None = None, system: list[str], messages: list[dict],
                   tools: list[dict] | None = None, on_delta: DeltaCallback = None, max_tokens: int | None = None,
                   effort: str | None = None, user_id: int | None = None, purpose: str = "agent",
                   on_switch: Callable[[str, str], Awaitable[None]] | None = None) -> LLMResponse:
        effort = effort or self.effort(role)
        if user_id:
            hidden = vault.passwords(user_id)
            system = [vault.hide(s, hidden) for s in system]
            messages = vault.hide_messages(messages, hidden, keep_user=purpose == "agent")
        await self.ensure_catalog()
        chain = self.chain(role, model)
        if not chain:  # LM Studio pas encore prêt : réessayable, il sera revérifié à l'essai suivant
            raise LLMError("Aucun modèle disponible : configure une clé d'API ou lance LM Studio.", kind="not_found",
                           retryable=bool(self.unreachable_local()))
        t = time.time()
        chain = [r for r in chain if self.stalled.get(r, 0) <= t] + [r for r in chain if self.stalled.get(r, 0) > t]
        errors = []
        transient = False
        too_long = ""  # modèle de secours au contexte trop court : on passe au suivant
        for i, ref in enumerate(chain):
            failure = ""
            try:
                prov, mid = self.provider_for(ref)
            except LLMError as e:
                errors.append(str(e))
                continue
            for attempt in range(3):
                try:
                    mt = max_tokens or (32000 if prov.kind == "anthropic" else 16000)
                    delta = think_limit(on_delta) if ref.split(":", 1)[0] in LOCAL and i + 1 < len(chain) else on_delta
                    masked = bool(user_id) and mask.active(ref.split(":", 1)[0])
                    sent = (mask.mask(system, user_id), mask.mask_messages(messages, user_id)) if masked else (system, messages)
                    if masked and delta:
                        delta = mask.Unmasker(delta, user_id)
                    try:
                        resp = await asyncio.wait_for(prov.chat(mid, *sent, tools, delta, mt, effort), CALL_DEADLINE)
                    except TimeoutError:
                        raise LLMError(f"pas de réponse complète en {CALL_DEADLINE // 60} min", retryable=True, kind="timeout") from None
                    self.record_usage(user_id, resp, purpose)
                    self.stalled.pop(ref, None)
                    if masked:
                        if delta:
                            await delta.flush()
                        resp.text = mask.unmask(resp.text, user_id)
                        for tc in resp.tool_calls:
                            tc.arguments = mask.unmask(tc.arguments, user_id)
                    return resp
                except LLMError as e:
                    log.warning("modèle %s (essai %d) : %s", ref, attempt + 1, e)
                    errors.append(f"{ref}: {e}")
                    failure = str(e)
                    if e.kind == "context":
                        if i == 0:  # la boucle condense l'historique pour ce modèle et le réessaie, sans en changer
                            e.model = ref
                            raise
                        too_long = too_long or ref
                        break
                    transient = transient or e.retryable
                    if e.kind in ("timeout", "quota"):  # le même modèle ferait sans doute pareil : on passe au suivant
                        self.stalled[ref] = time.time() + STALL_PENALTY
                        break
                    if e.retryable and attempt < 2:
                        await asyncio.sleep(2 * (3 ** attempt))
                        if on_switch:
                            await on_switch(ref, f"nouvel essai après erreur : {str(e)[:120]}")
                        continue
                    break
            if failure and ref.split(":", 1)[0] in LOCAL and ref != too_long:
                # LM Studio relancé sans ses modèles (« Model is unloaded »), moteur en panne… : les appels suivants
                # (titres, vérifications, compactions) ne l'attendent plus à chaque fois
                self.stalled[ref] = time.time() + STALL_PENALTY
            if i + 1 < len(chain) and on_switch:
                why = f" ({failure[:160]})" if failure else ""
                await on_switch(chain[i + 1], f"{ref} indisponible{why}, bascule sur {chain[i + 1]}")
        if too_long:  # aucun autre n'a répondu : condenser pour le secours au contexte le plus court rencontré
            raise LLMError(f"contexte trop long pour {too_long}", kind="context", model=too_long)
        raise LLMError("Aucun modèle n'a pu répondre : " + " | ".join(errors[-4:]), retryable=transient)

    async def complete(self, prompt: str, *, role: str = "fast", system: str = "", max_tokens: int = 4000,
                       user_id: int | None = None, purpose: str = "background", model: str | None = None,
                       on_delta: DeltaCallback = None) -> str:
        chosen = model
        if not chosen:
            chain = self.chain(role)
            now_t = time.time()
            # Si tous les modèles locaux de la chaîne viennent d'échouer ou de répondre vide,
            # relayer directement au modèle distant déjà configuré au lieu de les retenter en boucle.
            if chain and all(r.partition(":")[0] in LOCAL and self.stalled.get(r, 0) > now_t for r in chain):
                chosen = self.remote_relay(role)
        args = dict(role=role, model=chosen, system=[system] if system else [], max_tokens=max_tokens,
                    messages=[{"role": "user", "content": prompt}], effort="low", user_id=user_id, purpose=purpose, on_delta=on_delta)
        resp = await self.chat(**args)
        if not resp.text:
            # petit modèle local qui épuise son budget à réfléchir sans rien écrire : un autre modèle disponible répond,
            # et il passe en fin de chaîne pour ne pas refaire attendre chaque compaction ou vérification suivante
            now_t = time.time()
            self.stalled[resp.model] = now_t + STALL_PENALTY
            chain = self.chain(role, chosen)
            fallback = next((r for r in chain if r != resp.model and self.stalled.get(r, 0) <= now_t), None)
            if not fallback and resp.model.partition(":")[0] in LOCAL:
                fallback = self.remote_relay(role)
            if fallback and fallback != resp.model:
                resp = await self.chat(**{**args, "model": fallback})
        return resp.text

    async def embed(self, texts: list[str]) -> tuple[str, list[list[float]]] | None:
        await self.ensure_catalog()
        ref = self.resolve("embed")
        if not ref:
            return None
        try:
            prov, mid = self.provider_for(ref)
            return ref, await prov.embed(mid, texts)
        except Exception as e:
            log.info("embeddings indisponibles (%s) : %s", ref, e)
            return None

    def record_usage(self, user_id: int | None, resp: LLMResponse, purpose: str) -> None:
        try:
            db.insert("usage", user_id=user_id, model=resp.model, input_tokens=resp.input_tokens,
                      output_tokens=resp.output_tokens, cached_tokens=resp.cached_tokens, purpose=purpose, created_at=now())
        except Exception:
            pass

    def roles_view(self) -> dict:
        view = {r: {"configured": self.configured(r) or "auto", "effective": self.resolve(r)} for r in ROLES}
        for r in EFFORT_DEFAULTS:
            view[r]["effort"] = self.effort(r)
        view["fallbacks"] = {"configured": self.fallbacks_configured(), "effective": ", ".join(self.chain("main")[1:])}
        return view


registry = Registry()
