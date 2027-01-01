"""Publication sur les réseaux sociaux."""
from __future__ import annotations

from ..integrations import connected, get
from ..integrations import social as s
from . import ToolContext, ToolResult, tool

BROWSER_HINT = {
    "linkedin": "https://www.linkedin.com/feed/ → bouton « Commencer un post »",
    "facebook": "https://www.facebook.com/ → zone « Que voulez-vous dire ? »",
    "tiktok": "https://www.tiktok.com/tiktokstudio/upload (vidéo obligatoire, via upload)",
    "instagram": "https://www.instagram.com/ → « Créer » (image obligatoire, via upload)",
    "x": "https://x.com/compose/post",
    "threads": "https://www.threads.net/",
    "bluesky": "https://bsky.app/",
}


async def _check_social_post(ctx: ToolContext, args: dict) -> str | None:
    if args.get("prepare"):
        return None  # rien n'est publié : la personne partage elle-même
    return f"publier sur {args.get('platform')} : « {' '.join((args.get('text') or '').split())[:120]} »"


@tool("social_post", """Publie un message sur un réseau social (linkedin, facebook, instagram, tiktok, x, threads, bluesky).
prepare=true ne publie rien : la conversation affiche le texte et un bouton « Partager » qui ouvre l'application du
téléphone, où la personne est déjà connectée ; à préférer pour instagram et tiktok, sauf si elle demande que tu publies.
Utilise l'API si le compte est connecté ; sinon la réponse t'indique comment publier avec l'outil browser
(la session de l'utilisateur y est persistante). Rédige un texte adapté au réseau (ton, longueur, hashtags).""",
      {"platform": {"type": "string", "enum": list(BROWSER_HINT)}, "text": {"type": "string"},
       "image": {"type": "string", "description": "Chemin d'une image, ou d'une vidéo, de l'espace de fichiers (facultatif)"},
       "link": {"type": "string"}, "prepare": {"type": "boolean"}},
      ["platform", "text"], label="Publication", icon="📣", timeout=120, check=_check_social_post)
async def social_post(ctx: ToolContext, platform: str, text: str, image: str = "", link: str = "", prepare: bool = False) -> ToolResult:
    img = ctx.resolve_path(image) if image else None
    if img and not img.exists():
        return ToolResult(f"Image introuvable : {image}", is_error=True)
    if prepare:
        if img and not img.is_relative_to(ctx.workspace.resolve()):
            return ToolResult("Copie d'abord ce fichier dans l'espace de fichiers : la conversation n'affiche que ceux-là.", is_error=True)
        return ToolResult(f"Publication {platform} prête : texte et bouton « Partager » affichés dans la conversation. Rien n'est "
                          "publié : c'est la personne qui partage depuis son téléphone. Dis-le-lui sans répéter le texte.",
                          files=[ctx.rel(img)] if img else [])
    body = text + (f"\n\n{link}" if link and platform == "linkedin" else "")
    try:
        if platform == "linkedin" and connected(ctx.user_id, "linkedin"):
            pid = await s.linkedin_post(ctx.user_id, body, img)
            return ToolResult(f"Publié sur LinkedIn (id {pid}).")
        if platform == "facebook" and get(ctx.user_id, "facebook").get("page_token"):
            pid = await s.facebook_post(ctx.user_id, text, img, link or None)
            return ToolResult(f"Publié sur la page Facebook (id {pid}).")
    except Exception as e:
        return ToolResult(f"Échec de la publication par API ({e}). Publie avec l'outil browser : {BROWSER_HINT[platform]}", is_error=True)
    return ToolResult(
        f"Pas d'API connectée pour {platform} : publie avec l'outil browser. Ouvre {BROWSER_HINT[platform]}, "
        "vérifie que l'utilisateur est connecté (sinon identifiants via l'outil credentials, ou ask_user), colle le texte, "
        f"{'joins l image avec action=upload, ' if img else ''}publie, puis vérifie que la publication apparaît. "
        f"Texte à publier :\n---\n{body}\n---")
