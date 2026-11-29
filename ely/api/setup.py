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
from .chat import from_this_machine

router = APIRouter()

VARS = {"anthropic": "ANTHROPIC_API_KEY", **{name: var for name, (var, _) in OPENAI_COMPAT_PROVIDERS.items()}}
BAD_KEY = re.compile(r"[\s\x00-\x1f\x7f#'\"]")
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
    if not key or len(key) > 512 or BAD_KEY.search(key):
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
    try:
        prov, mid = registry.provider_for(ref)
        resp = await asyncio.wait_for(prov.chat(mid, [], [{"role": "user", "content": "Réponds OK."}], None, None, 256, "low"), 60)
    except Exception as e:
        return {"ok": False, "error": str(e) or e.__class__.__name__}
    registry.record_usage(user["id"], resp, "setup")
    return {"ok": True, "model": ref}
