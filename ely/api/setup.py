"""Assistant de premier lancement : choisir le modèle sans ouvrir le .env.

Écrire une clé dans le .env exige le compte administrateur et la machine d'Ely elle-même (pas Internet, pas un proxy).
La clé est vérifiée auprès du fournisseur avant d'être écrite, et n'est jamais renvoyée.
"""
from __future__ import annotations

import asyncio
import os
import re

import anthropic
import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from .. import auth, config
from ..config import OPENAI_COMPAT_PROVIDERS, settings
from ..db import db
from ..llm import chatgpt_provider, registry
from ..llm.openai_compat import OpenAICompatProvider
from ..llm.registry import LOCAL
from .chat import from_this_machine

router = APIRouter()

VARS = {"anthropic": "ANTHROPIC_API_KEY", **{name: var for name, (var, _) in OPENAI_COMPAT_PROVIDERS.items()}}
KEY = re.compile(r"[!-~]{1,512}")  # ASCII imprimable, sans espace : un caractère invisible collé avec la clé est refusé
# Liste des modèles publique chez OpenRouter (acceptée avec n'importe quelle clé) : on vérifie la clé elle-même
KEY_CHECK = {"openrouter": "/key"}
TEST_TIMEOUT = 60
LOCAL_TEST_TIMEOUT = 600  # LM Studio charge le modèle au premier appel : plusieurs minutes pour un gros modèle
REFUSED = "Clé refusée par le fournisseur"
UNREACHABLE = "Fournisseur injoignable : réessayez dans un instant"


@router.get("/api/admin/setup")
async def setup_state(request: Request, user=Depends(auth.admin_user)):
    await registry.ensure_catalog()
    gpt = chatgpt_provider.status()
    return {
        "local": from_this_machine(request),
        "local_url": f"http://localhost:{settings.port}",
        "done": bool(db.val("SELECT 1 FROM usage LIMIT 1")),
        "model": registry.resolve("main") or "",
        "lmstudio": {"configured": "lmstudio" in registry.providers, "reachable": registry.reachable("lmstudio"),
                     "llms": [m.ref for m in registry.catalog.get("lmstudio", []) if m.kind == "llm"]},
        "chatgpt": {"connected": gpt["connected"], "codex_file": gpt["codex_file"]},
        "providers": [{"name": name, "var": var, "set": bool(os.environ.get(var, "").strip())} for name, var in VARS.items()],
    }


class KeyIn(BaseModel):
    provider: str
    key: str


async def verify(provider: str, key: str) -> None:
    """Lève HTTPException si le fournisseur refuse la clé (400) ou ne répond pas (502)."""
    try:
        if provider == "anthropic":
            client = anthropic.AsyncAnthropic(api_key=key, max_retries=0, timeout=15)
            await asyncio.wait_for(client.models.list(limit=1), 15)
        elif provider in KEY_CHECK:
            async with httpx.AsyncClient(timeout=15) as c:
                r = await c.get(config.compat_base_url(provider) + KEY_CHECK[provider], headers={"Authorization": f"Bearer {key}"})
                r.raise_for_status()
        else:
            prov = OpenAICompatProvider(provider, config.compat_base_url(provider), key)
            await asyncio.wait_for(prov.list_models(), 15)
    except (anthropic.AuthenticationError, anthropic.PermissionDeniedError):
        raise HTTPException(400, REFUSED) from None
    except httpx.HTTPStatusError as e:
        if e.response.status_code in (400, 401, 403):
            raise HTTPException(400, REFUSED) from None
        raise HTTPException(502, UNREACHABLE) from None
    except (anthropic.APIError, httpx.HTTPError, TimeoutError):
        raise HTTPException(502, UNREACHABLE) from None


@router.post("/api/admin/setup/key")
async def setup_key(body: KeyIn, request: Request, user=Depends(auth.admin_user)):
    if not from_this_machine(request):
        raise HTTPException(403, "La clé se saisit sur la machine où tourne Ely")
    var = VARS.get(body.provider)
    if not var:
        raise HTTPException(400, "Fournisseur inconnu")
    key = body.key.strip()
    if not KEY.fullmatch(key) or any(c in key for c in "#'\""):
        raise HTTPException(400, "Clé invalide : collez-la telle quelle, sans espace ni guillemets")
    if var in config._BOOT_ENV:
        raise HTTPException(409, "Cette clé est fixée dans l'environnement qui lance Ely : modifiez-la là-bas")
    await verify(body.provider, key)
    config.set_env_var(var, key)
    registry.build_providers()
    await registry.refresh()
    return {"provider": body.provider, "models": len(registry.catalog.get(body.provider, [])), "roles": registry.roles_view()}


@router.post("/api/admin/setup/test")
async def setup_test(user=Depends(auth.admin_user)):
    """Une vraie réponse du modèle principal, sans repli : un autre modèle qui répondrait cacherait une clé sans crédit."""
    await registry.ensure_catalog()
    ref = registry.resolve("main")
    if not ref:
        return {"ok": False, "error": "Aucun modèle principal disponible"}
    timeout = LOCAL_TEST_TIMEOUT if ref.partition(":")[0] in LOCAL else TEST_TIMEOUT
    try:
        prov, mid = registry.provider_for(ref)
        resp = await asyncio.wait_for(prov.chat(mid, [], [{"role": "user", "content": "Réponds OK."}], None, None, 256, "low"), timeout)
    except TimeoutError:
        return {"ok": False, "error": f"aucune réponse en {timeout:g} s"}
    except Exception as e:
        return {"ok": False, "error": str(e) or e.__class__.__name__}
    registry.record_usage(user["id"], resp, "setup")
    return {"ok": True, "model": ref}
