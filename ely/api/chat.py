"""Routes : authentification, conversations, flux temps réel, fichiers, navigateur, voix."""
from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import re
import shutil
import threading
import time
from pathlib import Path

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse, StreamingResponse
from starlette.datastructures import UploadFile as StarletteUpload
from pydantic import BaseModel

from .. import CODE_VERSION, auth, chrome, trust
from ..agent.runner import public_message, runner
from ..browser import manager
from ..config import settings
from ..db import db, now

router = APIRouter()
log = logging.getLogger("ely.api")


# ---------------------------------------------------------------------- comptes
class Credentials(BaseModel):
    email: str
    password: str
    name: str = ""
    invite: str = ""


def _login_response(user: dict, request: Request, response: Response) -> dict:
    token = auth.create_session(user["id"], request.headers.get("user-agent", ""))
    response.set_cookie("ely_token", token, max_age=365 * 86400, httponly=True, samesite="lax",
                        secure=request.url.scheme == "https")
    return {"token": token, "user": user}


@router.get("/api/setup")
def setup_state():
    return {"needs_setup": not db.val("SELECT COUNT(*) FROM users"), "open_registration": settings.open_registration,
            "version": CODE_VERSION}


_register_lock = threading.Lock()
LOOPBACK = {"127.0.0.1", "::1", "localhost"}
INVITE_DAYS = 7


def from_this_machine(request: Request) -> bool:
    """Requête faite sur la machine d'Ely elle-même, sans passer par un proxy (en-têtes de transfert absents)."""
    forwarded = any(request.headers.get(h) for h in ("x-forwarded-for", "forwarded", "x-real-ip"))
    return not forwarded and bool(request.client) and request.client.host in LOOPBACK


@router.post("/api/auth/register")
def register(body: Credentials, request: Request, response: Response):
    code = body.invite.strip()
    with _register_lock:  # deux inscriptions simultanées ne créent pas deux administrateurs ni deux comptes par invitation
        first = not db.val("SELECT COUNT(*) FROM users")
        if first and not from_this_machine(request):
            # Ely exposée sur Internet, base neuve : le premier venu deviendrait administrateur
            raise HTTPException(403, "Le premier compte (administrateur) se crée sur la machine où tourne Ely : "
                                     "ouvrez http://localhost:" + str(settings.port))
        invited = False
        if not first and not settings.open_registration:
            invited = db.run("UPDATE invites SET used_by = 0 WHERE code = ? AND used_by IS NULL AND created_at > ?",
                             (code, time.time() - INVITE_DAYS * 86400)) == 1
            if not invited:
                raise HTTPException(403, "Inscription sur invitation : demandez un code à l'administrateur "
                                         f"(un code sert une fois, pendant {INVITE_DAYS} jours)")
        try:
            user = auth.create_user(body.email, body.name, body.password)
        except Exception:
            if invited:
                db.run("UPDATE invites SET used_by = NULL WHERE code = ? AND used_by = 0", (code,))
            raise
        if invited:
            db.run("UPDATE invites SET used_by = ? WHERE code = ?", (user["id"], code))
    return _login_response(user, request, response)


# Essais de mot de passe : Ely est souvent joignable depuis Internet, où des robots essaient des mots de passe en boucle.
# Une adresse IP est bloquée après LOGIN_TRIES échecs sur un compte (LOGIN_TRIES_IP sur tous) ; un compte ne l'est
# jamais en entier : un inconnu ne doit pas pouvoir empêcher Franck de se connecter. La personne est prévenue.
LOGIN_TRIES, LOGIN_TRIES_IP, LOGIN_WINDOW = 5, 20, 15 * 60
ALERT_AFTER = 5  # échecs sur un compte (toutes adresses confondues) avant de prévenir la personne
FAIL_DELAY = 0.5  # secondes de pause après un mauvais mot de passe
_failures: dict[str, list[float]] = {}


def _recent_failures(key: str) -> list[float]:
    times = [t for t in _failures.get(key, []) if t > time.time() - LOGIN_WINDOW]
    if times:
        _failures[key] = times
    else:
        _failures.pop(key, None)
    return times


def _forget_old_failures() -> None:
    for key in list(_failures):
        _recent_failures(key)


def _fail(keys: tuple[str, ...], row: dict | None, ip: str) -> None:
    for k in keys:
        _failures.setdefault(k, []).append(time.time())
    n = len(_recent_failures(keys[0]))
    if row and n >= ALERT_AFTER and (n - ALERT_AFTER) % 10 == 0:  # au 5e échec, puis tous les 10
        from ..notify import notify

        asyncio.get_running_loop().create_task(notify(
            row["id"], "Ely · tentatives de connexion",
            f"{n} mots de passe incorrects sur votre compte en {LOGIN_WINDOW // 60} min (dernier essai depuis {ip}). "
            "Si ce n'est pas vous, changez votre mot de passe (Réglages → Profil).", tag="login-failures"))


_untrusted_proxies: set[str] = set()


def client_ip(request: Request) -> str:
    """Adresse du visiteur. Relayée par un proxy qui n'est pas déclaré de confiance, c'est celle du proxy : tous les
    visiteurs partageraient alors la même limite d'essais. Ely le signale une fois dans son journal."""
    ip = request.client.host if request.client else "?"
    relayed = request.client and request.client.port != 0  # port 0 : adresse déjà tirée de l'en-tête d'un proxy de confiance
    if request.headers.get("x-forwarded-for") and relayed and ip not in _untrusted_proxies and ip not in LOOPBACK:
        _untrusted_proxies.add(ip)
        log.warning("requêtes relayées par %s, absent de ELY_TRUSTED_PROXIES (%s) : ajoutez-le dans .env si c'est "
                    "votre proxy", ip, settings.trusted_proxies)
    return ip


@router.post("/api/auth/login")
async def login(body: Credentials, request: Request, response: Response):
    _forget_old_failures()
    email = body.email.strip().lower()
    ip = client_ip(request)
    keys = (f"email:{email}", f"email-ip:{email}|{ip}", f"ip:{ip}")
    limits = {keys[1]: LOGIN_TRIES, keys[2]: LOGIN_TRIES_IP}
    blocked = [_recent_failures(k) for k, n in limits.items() if len(_recent_failures(k)) >= n]
    if blocked:
        wait = int(min(times[0] for times in blocked) + LOGIN_WINDOW - time.time()) // 60 + 1
        raise HTTPException(429, f"Trop d'essais de mot de passe : réessayez dans {wait} min")
    row = db.one("SELECT id, password_hash FROM users WHERE email = ?", (email,))
    # un e-mail inconnu coûte le même calcul qu'un compte existant : le temps de réponse ne dit pas qui a un compte
    ok = await asyncio.to_thread(auth.verify_password, body.password, row["password_hash"] if row else auth.DUMMY_HASH)
    if not row or not ok:
        _fail(keys, row, ip)
        await asyncio.sleep(FAIL_DELAY)
        raise HTTPException(401, "E-mail ou mot de passe incorrect")
    for k in keys[1:]:
        _failures.pop(k, None)
    return _login_response(auth.get_user(row["id"]), request, response)


@router.post("/api/auth/logout")
def logout(request: Request, response: Response):
    token = auth.token_from_request(request)
    if token:
        db.run("DELETE FROM sessions WHERE token = ?", (token,))
    response.delete_cookie("ely_token")
    return {"ok": True}


@router.get("/api/me")
def me(user=Depends(auth.current_user)):
    return user


class MeUpdate(BaseModel):
    name: str | None = None
    password: str | None = None
    current_password: str | None = None
    settings: dict | None = None


@router.patch("/api/me")
async def update_me(body: MeUpdate, request: Request, user=Depends(auth.current_user)):
    if body.name:
        db.run("UPDATE users SET name = ? WHERE id = ?", (body.name.strip(), user["id"]))
    if body.password:
        row = db.one("SELECT password_hash FROM users WHERE id = ?", (user["id"],))
        if not auth.verify_password(body.current_password or "", row["password_hash"]):
            raise HTTPException(403, "Mot de passe actuel incorrect")
        token = auth.token_from_request(request)
        auth.set_password(user["id"], body.password, keep_token=token)  # cette session reste ouverte, les autres non
        await chrome.disconnect(user["id"], keep_token=token)
    if body.settings is not None:
        from ..tools.pim import known_tz

        tz = body.settings.get("timezone")
        if tz is not None and not (isinstance(tz, str) and known_tz(tz)):
            raise HTTPException(400, f"Fuseau horaire inconnu : {tz}")
        if body.settings.get("autonomy", "balanced") not in trust.MODES:
            raise HTTPException(400, "Degré d'autonomie inconnu.")
        always = body.settings.get("always")
        if always is not None and not (isinstance(always, list) and set(map(str, always)) <= set(user["settings"].get("always") or [])):
            raise HTTPException(400, "Une autorisation permanente se donne depuis une question d'Ely ; ici, elle se retire seulement.")
        auth.update_user_settings(user["id"], **body.settings)
    return auth.get_user(user["id"])


# ---------------------------------------------------------------------- conversations
def _own(conv_id: int, user: dict) -> dict:
    c = db.one("SELECT * FROM conversations WHERE id = ? AND user_id = ?", (conv_id, user["id"]))
    if not c:
        raise HTTPException(404, "Conversation introuvable")
    return c


@router.get("/api/conversations")
def list_conversations(q: str = "", user=Depends(auth.current_user)):
    if q:
        from ..memory.store import search_history

        ids = {h["conversation_id"] for h in search_history(user["id"], q, 50)}
        rows = db.all("SELECT id, title, channel, pinned, model, updated_at FROM conversations WHERE user_id = ? AND "
                      "(title LIKE ? OR id IN (" + ",".join(str(i) for i in ids or [0]) + ")) ORDER BY updated_at DESC",
                      (user["id"], f"%{q}%"))
    else:
        # une limite pour chaque liste : des routines fréquentes ne chassent pas les anciennes conversations
        rows = [r for op in ("!=", "=") for r in
                db.all("SELECT id, title, channel, pinned, model, updated_at FROM conversations WHERE user_id = ? "
                       f"AND channel {op} 'schedule' ORDER BY pinned DESC, updated_at DESC LIMIT 300", (user["id"],))]
        rows.sort(key=lambda r: (r["pinned"], r["updated_at"]), reverse=True)
    for r in rows:
        st = runner.states.get(r["id"])
        r["status"] = st.status if st else "idle"
    return rows


class ConvCreate(BaseModel):
    title: str = "Nouvelle conversation"
    model: str = ""


@router.post("/api/conversations")
def create_conversation(body: ConvCreate, user=Depends(auth.current_user)):
    cid = db.insert("conversations", user_id=user["id"], title=body.title or "Nouvelle conversation", model=body.model,
                    created_at=now(), updated_at=now())
    return db.one("SELECT * FROM conversations WHERE id = ?", (cid,))


class ConvUpdate(BaseModel):
    title: str | None = None
    pinned: bool | None = None
    model: str | None = None


@router.patch("/api/conversations/{cid}")
def update_conversation(cid: int, body: ConvUpdate, user=Depends(auth.current_user)):
    _own(cid, user)
    fields = {k: (int(v) if isinstance(v, bool) else v) for k, v in body.model_dump().items() if v is not None}
    if fields:
        db.update("conversations", "id = ?", (cid,), **fields)
    return db.one("SELECT * FROM conversations WHERE id = ?", (cid,))


@router.delete("/api/conversations/{cid}")
async def delete_conversation(cid: int, user=Depends(auth.current_user)):
    _own(cid, user)
    await runner.stop(cid)  # sa note « Tâche arrêtée » est écrite avant la suppression, pas dans le vide
    db.run("DELETE FROM messages_fts WHERE conversation_id = ?", (cid,))
    db.run("UPDATE schedules SET conversation_id = NULL WHERE conversation_id = ?", (cid,))  # numéro repris plus tard
    db.run("DELETE FROM conversations WHERE id = ?", (cid,))
    return {"ok": True}


PAGE = 200  # messages par chargement : une longue conversation (Telegram) ne se charge pas d'un bloc


@router.get("/api/conversations/{cid}/messages")
def get_messages(cid: int, before: int = 0, limit: int = PAGE, user=Depends(auth.current_user)):
    """Les derniers messages (ou ceux d'avant `before`), du plus ancien au plus récent ; `more` : il y en a d'autres."""
    conv = _own(cid, user)
    limit = max(1, min(limit, 500))
    rows = db.all("SELECT * FROM messages WHERE conversation_id = ? AND id < ? ORDER BY id DESC LIMIT ?",
                  (cid, before or 2**62, limit + 1))
    more = len(rows) > limit
    rows = rows[:limit][::-1]
    if more:  # résultats d'outils en tête de page : ils viennent avec leur appel, au chargement suivant
        while len(rows) > 1 and rows[0]["role"] == "tool":
            rows.pop(0)
    st = runner.states.get(cid)
    return {"conversation": conv, "messages": [public_message(r) for r in rows], "more": more,
            "state": st.snapshot() if st else None}


class ChatIn(BaseModel):
    text: str = ""
    conversation_id: int | None = None
    attachments: list[str] = []
    model: str | None = None


async def build_content(user: dict, text: str, attachments: list[str]):
    """Texte + pièces jointes : les images vont directement au modèle, les documents sont signalés à l'agent."""
    from ..tools.files import jpeg_for_model

    if not attachments:
        return text
    root = settings.user_dir(user["id"]) / "files"
    parts: list[dict] = []
    notes = []
    for a in attachments:
        p = (root / a).resolve()
        if not p.is_relative_to(root.resolve()) or not p.exists():
            continue
        ctype = mimetypes.guess_type(p.name)[0] or ""
        if ctype.startswith("image/"):
            data, _, _ = await asyncio.to_thread(jpeg_for_model, p)
            parts.append({"type": "image", "media_type": "image/jpeg", "data": data, "src": f"/files/{a}"})
        notes.append(f"[Fichier joint : {a}]")
    parts.insert(0, {"type": "text", "text": (text + "\n\n" if text else "") + "\n".join(notes)})
    return parts


@router.post("/api/chat")
async def chat(body: ChatIn, user=Depends(auth.current_user)):
    if not body.text.strip() and not body.attachments:
        raise HTTPException(400, "Message vide")
    cid = body.conversation_id
    if cid:
        _own(cid, user)
    else:
        cid = db.insert("conversations", user_id=user["id"], title="Nouvelle conversation", model=body.model or "",
                        created_at=now(), updated_at=now())
    if body.model is not None and body.conversation_id:
        db.update("conversations", "id = ?", (cid,), model=body.model)
    res = await runner.submit(user, cid, await build_content(user, body.text.strip(), body.attachments))
    return {"conversation_id": cid, **res}


@router.post("/api/conversations/{cid}/cancel")
async def cancel(cid: int, user=Depends(auth.current_user)):
    _own(cid, user)
    return {"cancelled": await runner.cancel(cid)}


@router.get("/api/events")
async def events(request: Request, user=Depends(auth.current_user)):
    q = runner.subscribe(user["id"])

    async def stream():
        try:
            hello = {"type": "hello", "states": runner.snapshots(user["id"]), "code": CODE_VERSION}
            yield f"data: {json.dumps(hello, ensure_ascii=False)}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    ev = await asyncio.wait_for(q.get(), timeout=15)
                    yield f"data: {json.dumps(ev, ensure_ascii=False, default=str)}\n\n"
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
        finally:
            runner.unsubscribe(user["id"], q)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"})


# ---------------------------------------------------------------------- navigateur en direct
@router.get("/api/browser/frame")
async def browser_frame(conversation_id: int | None = None, fresh: bool = False, user=Depends(auth.current_user)):
    ub = manager.current(user["id"])

    async def live():
        page = await ub.page(ub.active_key)
        try:
            return {"image": await ub.frame(page), "url": page.url}
        except Exception:  # Chrome peut refuser la capture d'une fenêtre masquée
            return {"image": None, "url": page.url}

    if ub and (fresh or not conversation_id):
        return await live()
    st = runner.states.get(conversation_id or 0)
    if st and st.last_frame and st.user_id == user["id"]:
        return st.last_frame
    if ub:
        return await live()
    return {"image": None, "url": ""}


class BrowserAction(BaseModel):
    action: str  # click | type | key | scroll | goto | back
    x: float = 0
    y: float = 0
    text: str = ""


@router.post("/api/browser/action")
async def browser_action(body: BrowserAction, user=Depends(auth.current_user)):
    """Prise de main : l'utilisateur agit lui-même dans le navigateur d'Ely (connexion, captcha…)."""
    url = ""
    if body.action == "goto":
        from ..netguard import refusal

        url = body.text if "://" in body.text else f"https://{body.text}"
        if why := await refusal(url, user["role"] == "admin"):
            raise HTTPException(403, f"Adresse refusée : {why}")
    ub = await manager.for_user(user["id"])
    page = await ub.page(ub.active_key)
    vp = page.viewport_size or {"width": 1280, "height": 860}
    if body.action == "click":
        await page.mouse.click(body.x * vp["width"], body.y * vp["height"])
    elif body.action == "type":
        await page.keyboard.type(body.text, delay=20)
    elif body.action == "key":
        await page.keyboard.press(body.text or "Enter")
    elif body.action == "scroll":
        await page.mouse.wheel(0, 600 if body.y >= 0 else -600)
    elif body.action == "goto":
        await page.goto(url, wait_until="domcontentloaded", timeout=45000)
    elif body.action == "back":
        await page.go_back()
    await asyncio.sleep(0.8)
    try:
        return {"image": await ub.frame(page), "url": page.url}
    except Exception:
        return {"image": None, "url": page.url}


# ---------------------------------------------------------------------- fichiers
def _ws(user: dict) -> Path:
    return (settings.user_dir(user["id"]) / "files").resolve()


def _safe(user: dict, path: str) -> Path:
    root = _ws(user)
    p = (root / path).resolve()
    if not p.is_relative_to(root):
        raise HTTPException(400, "Chemin invalide")
    return p


@router.get("/api/files")
def list_files(user=Depends(auth.current_user)):
    root = _ws(user)
    out = []
    for p in sorted(root.rglob("*"), key=lambda p: -p.stat().st_mtime):
        rel = p.relative_to(root)
        if p.is_file() and not any(part.startswith(".") for part in rel.parts):
            out.append({"path": str(rel), "size": p.stat().st_size, "mtime": p.stat().st_mtime,
                        "type": mimetypes.guess_type(p.name)[0] or ""})
    return out[:1000]


UPLOAD_MAX = 200 << 20  # octets par envoi
DISK_RESERVE = 2 << 30  # place gardée libre sur le disque : base de données, sauvegardes, système


async def _bounded_form(request: Request, limit: int, where: Path):
    """Formulaire d'envoi, taille vérifiée avant de lire le corps : un envoi démesuré ne remplit ni le disque ni le
    dossier temporaire (uvicorn ne lit jamais au-delà de la longueur annoncée)."""
    size = int(request.headers.get("content-length") or 0)
    if not size:
        raise HTTPException(411, "Taille de l'envoi inconnue")
    if size > limit:
        raise HTTPException(413, f"Fichier trop volumineux : {limit >> 20} Mo au plus")
    if shutil.disk_usage(where).free - size < DISK_RESERVE:
        raise HTTPException(507, "Plus assez de place sur le disque du serveur d'Ely")
    return await request.form(max_files=1)


@router.post("/api/files/upload")
async def upload(request: Request, user=Depends(auth.current_user)):
    from ..tools.files import received_path

    ws = _ws(user)
    form = await _bounded_form(request, UPLOAD_MAX, ws)
    try:
        file = form.get("file")
        if not isinstance(file, StarletteUpload):
            raise HTTPException(400, "Aucun fichier envoyé")
        dest = received_path(ws, file.filename or "fichier")
        try:
            with open(dest, "wb") as f:
                while chunk := await file.read(1 << 20):
                    f.write(chunk)
        except BaseException:
            dest.unlink(missing_ok=True)
            raise
    finally:
        await form.close()
    return {"path": str(dest.relative_to(ws)), "size": dest.stat().st_size}


@router.delete("/api/files")
def delete_file(path: str, user=Depends(auth.current_user)):
    p = _safe(user, path)
    if p.is_file():
        p.unlink()
    return {"ok": True}


# Affichés dans la page : formats inertes. Le reste (HTML, SVG, XML…) se télécharge : une page déposée dans l'espace de
# fichiers (document Telegram, téléchargement, fichier écrit par l'agent) ne s'exécute jamais avec la session d'Ely.
INLINE = re.compile(r"^(image/(png|jpeg|gif|webp|avif|bmp)|application/pdf|text/plain|audio/.+|video/.+)$")
FILE_CSP = "sandbox; default-src 'none'; img-src 'self' data:; media-src 'self'; style-src 'unsafe-inline'"


@router.get("/files/{path:path}")
def serve_file(path: str, download: bool = False, user=Depends(auth.current_user)):
    p = _safe(user, path)
    if not p.is_file():
        raise HTTPException(404, "Fichier introuvable")
    media = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
    if (media.startswith("text/") and media not in ("text/html", "text/xml")) or media == "application/json":
        media = "text/plain; charset=utf-8"  # markdown, CSV, code… lisibles, jamais interprétés
    inline = not download and bool(INLINE.match(media.split(";")[0]))
    headers = {"X-Content-Type-Options": "nosniff"}
    if media != "application/pdf":  # le lecteur PDF du navigateur ne fonctionne pas dans un bac à sable
        headers["Content-Security-Policy"] = FILE_CSP
    return FileResponse(p, media_type=media, filename=p.name, headers=headers,
                        content_disposition_type="inline" if inline else "attachment")


# ---------------------------------------------------------------------- voix
# Voix enregistrées : le service vocal XTTS du Mac (voix clonée), relayé par Ely pour que la page n'ait
# qu'une adresse à connaître, en local comme par l'adresse publique.
@router.get("/api/tts/voices")
async def tts_voices(user=Depends(auth.current_user)):
    try:
        async with httpx.AsyncClient(timeout=3) as c:
            r = await c.get(f"{settings.xtts_url}/voices")
        r.raise_for_status()
        data = r.json()
        return {"voices": data.get("voices") or [], "default": data.get("default_voice") or ""}
    except (httpx.HTTPError, ValueError):
        return {"voices": [], "default": ""}  # service arrêté ou absent : on lit avec les voix du navigateur


class SpeakRequest(BaseModel):
    text: str
    voice: str = ""
    language: str = "fr"


@router.post("/api/tts")
async def tts(body: SpeakRequest, user=Depends(auth.current_user)):
    text = " ".join(body.text.split())[:1000]
    if not text:
        raise HTTPException(400, "Texte vide")
    try:
        async with httpx.AsyncClient(timeout=120) as c:
            r = await c.post(f"{settings.xtts_url}/speak", json={"text": text, "voice": body.voice or None,
                                                                   "language": body.language[:5] or "fr"})
        r.raise_for_status()
    except httpx.HTTPError as e:
        raise HTTPException(502, f"Service vocal injoignable ({settings.xtts_url}) : {e}") from e
    return Response(r.content, media_type="audio/wav", headers={"Cache-Control": "no-store"})


@router.post("/api/transcribe")
async def transcribe(request: Request, user=Depends(auth.current_user)):
    import os

    form = await _bounded_form(request, 25 << 20, _ws(user))  # limite des services de transcription
    file = form.get("file")
    if not isinstance(file, StarletteUpload):
        raise HTTPException(400, "Aucun fichier envoyé")
    audio = await file.read()
    await form.close()
    for url, key, model in (("https://api.groq.com/openai/v1/audio/transcriptions", os.environ.get("GROQ_API_KEY"), "whisper-large-v3-turbo"),
                            ("https://api.openai.com/v1/audio/transcriptions", os.environ.get("OPENAI_API_KEY"), "gpt-4o-mini-transcribe")):
        if not key:
            continue
        async with httpx.AsyncClient(timeout=120) as c:
            r = await c.post(url, headers={"Authorization": f"Bearer {key}"}, data={"model": model, "language": "fr"},
                             files={"file": (file.filename or "audio.webm", audio, file.content_type or "audio/webm")})
        if r.status_code < 400:
            return {"text": r.json().get("text", "")}
    raise HTTPException(501, "Aucun service de transcription configuré (GROQ_API_KEY ou OPENAI_API_KEY)")
