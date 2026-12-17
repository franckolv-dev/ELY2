"""E-mails : envoi, brouillon, réponse, recherche, lecture (Gmail API ou IMAP/SMTP)."""
from __future__ import annotations

import json
import mimetypes
import re
from email.message import EmailMessage

from ..integrations import connected, get
from ..integrations import google as g
from ..integrations import mail
from . import ToolContext, ToolResult, tool


def _backend(ctx: ToolContext) -> str:
    if connected(ctx.user_id, "email"):
        return "imap"
    if connected(ctx.user_id, "google"):
        return "gmail"
    return ""


NO_MAIL = ("Aucune boîte mail connectée. Options : 1) propose à l'utilisateur de connecter Google ou son e-mail "
           "dans Réglages → Connexions ; 2) en attendant, utilise son webmail avec l'outil browser (session déjà ouverte ?).")


def _gmail_dates(query: str, tz: str) -> str:
    """Bornes de dates écrites par le modèle → formats compris par Gmail (AAAA/MM/JJ ou secondes epoch).
    newer_than/older_than n'acceptent que d/m/y, after/before une date à barres obliques ou un horodatage epoch :
    autrement Gmail ne renvoie rien, sans erreur (la routine matinale concluait « aucun nouveau message »)."""
    from .pim import parse_local

    query = re.sub(r"\bnewer_than:(\d{9,})\b", r"after:\1", query)
    query = re.sub(r"\bolder_than:(\d{9,})\b", r"before:\1", query)

    def iso(m: re.Match) -> str:
        value = m.group(2)
        try:
            d = parse_local(value, tz)
        except ValueError:
            return m.group(0)
        return f"{m.group(1)}:{int(d.timestamp())}" if "T" in value else f"{m.group(1)}:{d:%Y/%m/%d}"

    return re.sub(r"\b(after|before):(\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?)", iso, query)


def _build(ctx: ToolContext, to: str, subject: str, body: str, cc: str = "", bcc: str = "", attachments: list[str] | None = None,
           html: bool = False, in_reply_to: str = "") -> EmailMessage:
    msg = EmailMessage()
    backend = _backend(ctx)
    if backend == "imap":
        msg["From"] = mail.from_header(mail.config(ctx.user_id), ctx.user.get("name", ""))
    elif backend == "gmail":
        gdata = get(ctx.user_id, "google")
        msg["From"] = f"{gdata.get('name') or ctx.user.get('name', '')} <{gdata.get('email', '')}>"
    msg["To"] = to
    if cc:
        msg["Cc"] = cc
    if bcc:
        msg["Bcc"] = bcc
    msg["Subject"] = subject
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to
    if html:
        from bs4 import BeautifulSoup

        msg.set_content(BeautifulSoup(body, "html.parser").get_text("\n"))
        msg.add_alternative(body, subtype="html")
    else:
        msg.set_content(body)
    for a in attachments or []:
        path = ctx.resolve_path(a)
        if not path.exists():
            raise FileNotFoundError(f"pièce jointe introuvable : {a}")
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        main, sub = ctype.split("/", 1)
        msg.add_attachment(path.read_bytes(), maintype=main, subtype=sub, filename=path.name)
    return msg


async def _check_email_send(ctx: ToolContext, args: dict) -> str | None:
    if args.get("draft"):
        return None
    dest = args.get("to") or (f"l'expéditeur de l'e-mail {args['reply_to_id']}" if args.get("reply_to_id")
                              else "(destinataire non précisé)")
    out = f"envoyer un e-mail à {dest}"
    if args.get("cc"):
        out += f", copie à {args['cc']}"
    if args.get("bcc"):
        out += f", copie cachée à {args['bcc']}"
    out += f" (objet : « {args.get('subject') or ''} »)"
    if args.get("attachments"):
        out += f", avec {len(args['attachments'])} pièce(s) jointe(s)"
    return out


MANAGE_CHECK = {"trash": "mettre {n} e-mail(s) à la corbeille", "archive": "archiver {n} e-mail(s)",
                "label": "classer {n} e-mail(s) sous « {label} »", "read": "marquer {n} e-mail(s) comme lu(s)",
                "unread": "marquer {n} e-mail(s) comme non lu(s)"}


async def _check_email_manage(ctx: ToolContext, args: dict) -> str | None:
    out = MANAGE_CHECK.get(args.get("action"), "trier {n} e-mail(s)").format(n=len(args.get("ids") or []),
                                                                              label=args.get("label") or "")
    return out + (", messages de correspondants compris" if args.get("include_correspondents") else "")


@tool("email_send", """Envoie un e-mail depuis la boîte de l'utilisateur (ou l'enregistre en brouillon avec draft=true).
Pour répondre à un message, passe reply_to_id (id obtenu via email_search) : destinataire et sujet sont alors facultatifs.""",
      {"to": {"type": "string", "description": "Destinataire(s), séparés par des virgules"},
       "subject": {"type": "string"}, "body": {"type": "string", "description": "Corps du message"},
       "cc": {"type": "string"}, "bcc": {"type": "string"},
       "attachments": {"type": "array", "items": {"type": "string"}, "description": "Chemins de fichiers de l'espace de fichiers"},
       "html": {"type": "boolean", "description": "Corps en HTML"},
       "draft": {"type": "boolean", "description": "Enregistrer en brouillon au lieu d'envoyer"},
       "reply_to_id": {"type": "string"}},
      ["body"], label="E-mail", icon="✉️", timeout=90, check=_check_email_send)
async def email_send(ctx: ToolContext, body: str, to: str = "", subject: str = "", cc: str = "", bcc: str = "",
                     attachments: list[str] | None = None, html: bool = False, draft: bool = False, reply_to_id: str = "") -> ToolResult:
    backend = _backend(ctx)
    if not backend:
        return ToolResult(NO_MAIL, is_error=True)
    thread_id, in_reply_to = None, ""
    if reply_to_id:
        orig = await (g.gmail_read(ctx.user_id, reply_to_id) if backend == "gmail" else mail.read(ctx.user_id, reply_to_id))
        to = to or orig["from"]
        subject = subject or (orig["subject"] if orig["subject"].lower().startswith("re:") else f"Re: {orig['subject']}")
        in_reply_to = orig.get("message_id", "")
        thread_id = orig.get("thread_id")
    if not to:
        return ToolResult("Destinataire manquant (to).", is_error=True)
    msg = _build(ctx, to, subject or "(sans objet)", body, cc, bcc, attachments, html, in_reply_to)
    if backend == "gmail":
        await g.gmail_send(ctx.user_id, msg, draft=draft, thread_id=thread_id)
    else:
        await mail.send(ctx.user_id, msg, draft=draft)
    what = "Brouillon enregistré" if draft else "E-mail envoyé"
    return ToolResult(f"{what} à {to} — objet : « {subject} »" + (f" ({len(attachments)} pièce(s) jointe(s))" if attachments else ""))


GMAIL_BOXES = {"spam", "trash", "sent", "drafts", "starred", "important", "snoozed", "anywhere"}


@tool("email_search", """Cherche des e-mails dans la boîte de l'utilisateur. Sans requête : les plus récents.
Avec Gmail, la requête suit la syntaxe Gmail (from:, subject:, is:unread, newer_than:7d, has:attachment…).
Résultats paginés : reprendre le next_page_token avec les mêmes query/unread_only/limit dans page_token.
Pour un scan complet, borner les dates, collecter les pages et dédupliquer les IDs AVANT le tri ; une boîte peut évoluer.""",
      {"query": {"type": "string"}, "limit": {"type": "integer", "description": "défaut 15, maximum effectif 50 par page"},
       "unread_only": {"type": "boolean"}, "folder": {"type": "string", "description": "Dossier (défaut INBOX) ; Gmail : SPAM, TRASH, SENT ou un libellé"},
       "page_token": {"type": "string", "description": "Gmail seulement : next_page_token renvoyé par la page précédente"}},
      [], label="Recherche e-mail", icon="📬", timeout=90, untrusted=True, effects=False)
async def email_search(ctx: ToolContext, query: str = "", limit: int = 15, unread_only: bool = False,
                       folder: str = "INBOX", page_token: str = "") -> ToolResult:
    backend = _backend(ctx)
    if not backend:
        return ToolResult(NO_MAIL, is_error=True)
    limit = max(1, min(limit, 50))
    if backend == "gmail":
        from .pim import user_tz

        query = _gmail_dates(query, user_tz(ctx.user))
        box = folder.strip().lower()
        if box and box != "inbox" and "in:" not in query.lower() and "label:" not in query.lower():
            # Gmail ignorait folder : folder=SPAM cherchait partout sauf dans le spam (tâche 422)
            box = box.removeprefix("[gmail]/")
            query = (f"in:{box}" if box in GMAIL_BOXES else f'label:"{folder.strip()}"') + (f" {query}" if query else "")
        q = (query + (" is:unread" if unread_only else "")).strip() or "in:inbox"
        page = await g.gmail_search_page(ctx.user_id, q, limit, page_token)
        items = page["messages"]
        token = page.get("next_page_token")
        footer = (f"Résultats partiels : suite disponible. next_page_token={json.dumps(token)}"
                  if token else "Fin des résultats pour cette requête à cet instant.")
    else:
        if page_token:
            return ToolResult("page_token est disponible seulement avec Gmail ; aucun scan IMAP effectué.", is_error=True)
        items = await mail.search(ctx.user_id, query, limit, unread_only, folder)
        footer = "IMAP : résultat borné, exhaustivité non vérifiée ; affiner la période si nécessaire."
    if not items:
        return ToolResult("Aucun e-mail sur cette page.\n" + footer)
    lines = [f"[{m['id']}] {'● ' if m.get('unread') else ''}{m['date'][:25]} — {m['from']}"
             + (f" ({' · '.join(m['labels'])})" if m.get("labels") else "")
             + f"\n   {m['subject']}\n   {m['snippet'][:160]}" for m in items]
    return ToolResult(f"{len(items)} e-mail(s) sur cette page (limite effective : {limit}) :\n"
                      + "\n".join(lines) + "\n\n" + footer)


MANAGED = {"trash": "mis à la corbeille", "archive": "archivé(s)", "label": "classé(s) sous « {} »",
           "read": "marqué(s) comme lu(s)", "unread": "marqué(s) comme non lu(s)"}


@tool("email_manage", """Trie des e-mails à partir de leurs ids (email_search) : trash (corbeille, récupérable), archive,
label (déplace sous le libellé `label`, créé s'il manque, hors du spam ; INBOX = boîte de réception), read, unread. Traite tous les ids en un appel.
trash laisse en place les messages de correspondants (personnes à qui le compte a déjà écrit, ou lui-même).""",
      {"ids": {"type": "array", "items": {"type": "string"}},
       "action": {"type": "string", "enum": list(MANAGED)}, "label": {"type": "string"},
       "include_correspondents": {"type": "boolean",
                                  "description": "trash : true seulement si la personne a demandé de supprimer ces messages précis"}},
      ["ids", "action"], label="Tri e-mail", icon="🗂️", timeout=120, check=_check_email_manage)
async def email_manage(ctx: ToolContext, ids: list[str], action: str, label: str = "",
                       include_correspondents: bool = False) -> ToolResult:
    backend = _backend(ctx)
    if not backend:
        return ToolResult(NO_MAIL, is_error=True)
    if backend != "gmail":
        return ToolResult("Tri possible seulement avec la connexion Google : pour cette boîte, passe par le webmail avec browser.",
                          is_error=True)
    if action not in MANAGED or (action == "label" and not label.strip()) or not ids:
        return ToolResult(f"Indique des ids, une action parmi {', '.join(MANAGED)} et, pour label, le libellé.", is_error=True)
    if action == "trash" and not include_correspondents:
        # un petit modèle avait mis à la corbeille tous les ids d'une recherche, messages de proches compris
        kept = await g.gmail_correspondents(ctx.user_id, ids)
        ids = [i for i in ids if i not in kept]
        if ids:
            await g.gmail_manage(ctx.user_id, ids, action)
        note = (f"{len(kept)} e-mail(s) laissé(s) en place, expéditeur à qui la personne a déjà écrit : "
                + ", ".join(f"{i} ({a})" for i, a in kept.items())
                + ". Compte-les comme préservés ; seulement si elle a demandé de supprimer ces messages précis, "
                  "refais l'appel pour eux avec include_correspondents=true.") if kept else ""
        return ToolResult(f"{len(ids)} e-mail(s) {MANAGED[action]}." + (f"\n{note}" if note else ""))
    await g.gmail_manage(ctx.user_id, ids, action, label.strip())
    return ToolResult(f"{len(ids)} e-mail(s) {MANAGED[action].format(label.strip())}.")


@tool("email_read", "Lit un e-mail complet (expéditeur, destinataires, corps, pièces jointes) à partir de son id.",
      {"id": {"type": "string"}, "folder": {"type": "string"}}, ["id"], label="Lecture e-mail", icon="📨", timeout=60, untrusted=True, effects=False)
async def email_read(ctx: ToolContext, id: str, folder: str = "INBOX") -> ToolResult:
    backend = _backend(ctx)
    if not backend:
        return ToolResult(NO_MAIL, is_error=True)
    m = await (g.gmail_read(ctx.user_id, id) if backend == "gmail" else mail.read(ctx.user_id, id, folder))
    atts = f"\nPièces jointes : {', '.join(m['attachments'])}" if m["attachments"] else ""
    return ToolResult(f"De : {m['from']}\nÀ : {m['to']}\nCc : {m.get('cc', '')}\nDate : {m['date']}\nObjet : {m['subject']}{atts}\n\n{mail.tidy(m['body'])[:15000]}")
