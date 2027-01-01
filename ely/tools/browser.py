"""Outil `browser` : l'agent navigue, clique, remplit des formulaires comme un humain."""
from __future__ import annotations

import asyncio
import base64
import json
import re
from pathlib import Path
from urllib.parse import unquote_to_bytes, urlparse

from .. import vault
from ..browser import CONSENT_JS, manager
from ..chrome import FIND_JS, ChromeLost
from ..netguard import refusal
from . import ToolContext, ToolResult, tool, uncertain

# Champ secret : mêmes critères que le masquage des valeurs dans les instantanés de page (SNAPSHOT_JS)
SECRET_FIELD_JS = ("e => (e.type || '').toLowerCase() === 'password' || "
                   "/(current|new)-password/i.test(e.getAttribute('autocomplete') || '')")

ACTIONS = ["open", "snapshot", "click", "type", "select", "press", "scroll", "back", "screenshot", "wait",
           "text", "tabs", "switch_tab", "eval", "upload", "close_tab"]


ELEMENT_ACTIONS = {"click", "type", "select", "upload"}
ACTING = ELEMENT_ACTIONS | {"press", "eval", "back"}  # agissent sur la page : une coupure en plein vol rend l'issue incertaine
# Pages internes du navigateur : hors de portée de l'extension comme du navigateur interne (« https://chrome://downloads »
# finissait en ERR_NAME_NOT_RESOLVED après une tentative de lecture des téléchargements)
INTERNAL_SCHEMES = ("chrome:", "chrome-extension:", "devtools:", "edge:", "view-source:")
INTERNAL_REFUSED = ("Les pages internes du navigateur (chrome://…) ne sont pas accessibles. Pour récupérer un fichier "
                    "généré par la page (blob, bouton Télécharger), capture-le en JavaScript puis eval(js, text=chemin) : "
                    "la valeur renvoyée (data URL ou texte) est enregistrée dans l'espace de fichiers.")


def _eval_expr(js: str) -> str:
    """Code de l'action eval rendu évaluable ; un await hors fonction passe dans une fonction async."""
    code = js.strip()
    asy = "async " if re.search(r"\bawait\b", code) else ""
    if code.startswith(("(", "function", "async")):
        return code  # fonction complète
    if "return" in code or (asy and (";" in code or "\n" in code)):
        return f"{asy}() => {{ {code} }}"  # corps d'instructions
    if ";" in code or "\n" in code:
        # Bloc : la valeur de la dernière instruction est renvoyée (« el.click(); 'ok' » rendait None, tâche 317)
        # et ses const restent locales d'un appel à l'autre
        return f"{{\n{code}\n}}"
    if asy:
        return f"async () => ({code})"
    return code  # simple expression, ex. document.title


def _save_eval(ctx: ToolContext, val, path_text: str) -> ToolResult:
    """Valeur renvoyée par eval enregistrée en fichier : data URL décodé, texte tel quel, autre valeur en JSON."""
    if val is None:
        return ToolResult("Rien à enregistrer : le code n'a renvoyé aucune valeur (renvoie un data URL ou un texte).", is_error=True)
    if isinstance(val, str) and val.startswith("data:"):
        head, _, payload = val.partition(",")
        data = base64.b64decode(payload) if ";base64" in head else unquote_to_bytes(payload)
    elif isinstance(val, str):
        data = val.encode()
    else:
        data = json.dumps(val, ensure_ascii=False).encode()
    path = ctx.resolve_path(path_text)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return ToolResult(f"Enregistré : {ctx.rel(path)} ({len(data)} octets, début : {data[:8]!r})", files=[ctx.rel(path)])


async def _present(page, ref: int) -> bool:
    """L'élément numéroté est-il toujours dans la page ? (il disparaît quand la page change après la lecture)"""
    try:
        return bool(await page.evaluate(f"(n) => !!({FIND_JS})(n)", str(ref)))
    except Exception:
        return True  # dans le doute, l'action elle-même dira ce qu'il en est


async def _emit_frame(ctx: ToolContext, ub, page) -> None:
    try:
        frame = await ub.frame(page)
        await ctx.emit("browser_frame", {"image": frame, "url": page.url})
    except Exception:
        pass


def _page_key(ctx: ToolContext) -> str:
    """Page courante de la conversation (elle survit à une réponse utilisateur), jamais de toutes les routines d'un même
    compte ; les sous-agents gardent leur propre page, dans l'espace de leur conversation parente."""
    scope = f"conversation-{ctx.conversation_id}" if ctx.conversation_id else f"run-{ctx.run_id}"
    return f"{scope}:{ctx.extra.get('browser_key', 'main')}"


# Ce qu'un clic viserait, lu dans la page pour le dire à la personne (le libellé vient de la page : une donnée)
ELEMENT_INFO_JS = """e => {
  const submit = !!e.form && (e.type === 'submit' || e.type === 'image');
  const editable = e.isContentEditable || e.tagName === 'TEXTAREA' || (e.tagName === 'INPUT' &&
    !['button', 'submit', 'reset', 'checkbox', 'radio', 'image', 'file', 'range', 'color'].includes(e.type));
  const clean = s => (s || '').replace(/\\s+/g, ' ').trim();
  const own = clean(e.getAttribute('aria-label') || e.innerText || e.value || e.getAttribute('title'));
  // case sans nom (Gmail) : le texte de sa ligne dit ce qu'elle sélectionne
  const row = own && own !== 'on' ? null : (e.labels && e.labels[0]) || e.closest('tr, li, [role=row], [role=option], label');
  // fenêtre qui contient l'élément : « OK » ne dit rien, « OK » dans « Bienvenue » ou dans « Supprimer ce dossier ? » si
  const box = e.closest('dialog, [role=dialog], [role=alertdialog], [aria-modal=true]');
  const secret = e.type === 'password' || /password|one-time-code/.test(e.autocomplete || '');
  return {around: box && box !== e ? clean(box.getAttribute('aria-label') || '').slice(0, 80) + ' ' + clean(box.innerText).slice(0, 240) : '',
          secret, name: clean(e.getAttribute('aria-label') || (e.labels && e.labels[0] && e.labels[0].innerText) || e.placeholder || e.name).slice(0, 80),
          tag: e.tagName.toLowerCase(), role: e.getAttribute('role') || (e.type === 'checkbox' ? 'checkbox' : ''), editable,
          label: (row ? clean(row.innerText) || own : own).slice(0, 80),
          href: e.tagName === 'A' ? e.href : '',
          form_action: submit ? e.form.action : '', form_method: submit ? (e.form.method || 'get').toUpperCase() : ''};
}"""
# champ où l'on appuie sur Entrée, jusque dans un cadre ou un composant du même site
ACTIVE_JS = """() => {
  let e = document.activeElement;
  for (let n = 0; n < 5 && e; n++) {
    let inner = null;
    try { inner = (e.shadowRoot && e.shadowRoot.activeElement) || (e.contentDocument && e.contentDocument.activeElement); } catch { }
    if (!inner) break;
    e = inner;
  }
  return e && e !== document.body ? e : null;
}"""
SUBMIT_KEYS = {"", "enter", "return", "numpadenter"}
# Touches qui ne font que se déplacer dans la page : toutes les autres sont contrôlées (Espace active un bouton,
# Ctrl+Entrée envoie un e-mail, une lettre déclenche un raccourci du site)
NAV_KEYS = {"tab", "shift+tab", "escape", "arrowup", "arrowdown", "arrowleft", "arrowright", "pageup", "pagedown",
            "home", "end"}


async def _check_browser(ctx: ToolContext, args: dict) -> str | None:
    """Contrôle des actions : cliquer, envoyer un formulaire, téléverser, exécuter du JavaScript. Le reste ne fait que
    lire ou naviguer."""
    action = args.get("action")
    key = (args.get("key") or "").lower()
    if action not in ("click", "type", "press", "upload", "eval") or (action == "press" and key in NAV_KEYS):
        return None
    ref = args.get("ref")
    site, info, page = "(page illisible)", None, None
    try:
        ub = manager.current(ctx.user_id)  # sans en lancer un : sans navigateur ouvert, pas de page à décrire
        page = ub.pages.get(_page_key(ctx)) if ub else None
        if page is not None:
            site = urlparse(page.url).hostname or page.url
            if action in ("click", "type") and ref is not None:
                info = await page.evaluate(f"(n) => {{ const e = ({FIND_JS})(n); return e ? ({ELEMENT_INFO_JS})(e) : null; }}",
                                           str(ref))
            elif action == "press":
                info = await page.evaluate(f"() => {{ const e = ({ACTIVE_JS})(); return e ? {{...({ELEMENT_INFO_JS})(e), value: "
                                           "(e.value || '').slice(0, 120)} : null; }")
    except Exception:  # page illisible : l'appel reste contrôlé
        pass
    if action == "type" and not args.get("submit"):
        if page is None or (info and info.get("editable")):
            return None  # saisie dans un champ, ou sans page ouverte (l'élément n'existe pas) : rien ne part
        action = "click"  # sur un bouton ou un lien, la saisie retombe sur un clic (fill échoue, puis click)
    if action == "click":
        if not info:
            return f"cliquer sur l'élément [{ref}] (introuvable) sur {site}"
        label = re.sub(r"[«»\"]", "", info.get("label") or "")
        out = f"cliquer sur « {label} » ({info.get('role') or info.get('tag')}) sur {site}"
        if info.get("href"):
            out += f", lien vers {info['href']}"
        if info.get("form_action"):
            out += f", formulaire {info['form_method']} vers {info['form_action']}"
        return out + _window(info)
    if action == "upload":
        return f"envoyer le fichier {Path(args.get('text') or '').name} à {site}"
    if action == "eval":
        return f"exécuter du JavaScript sur {site}"
    if action == "press" and key not in SUBMIT_KEYS:
        return f"appuyer sur la touche {args.get('key')} sur {site}"
    if not info:
        return f"envoyer le formulaire de {site}"
    text = str(args.get("text") if action == "type" else info.get("value") or "")
    shown = "••••" if info.get("secret") else re.sub(r"[«»\"]", "", " ".join(text.split()))[:120]
    return f"valider « {shown} » dans le champ « {_plain(info.get('name'))} » sur {site}{_window(info)}"


def _plain(text: str | None) -> str:
    return re.sub(r"[«»\"]", "", text or "").strip()


def _window(info: dict) -> str:
    around = _plain(info.get("around"))
    return f", dans la fenêtre « {around} »" if around else ""


@tool(
    "browser",
    """Navigateur web réel. Extension connectée : le Chrome de l'utilisateur (toutes ses sessions : messagerie, Doctolib…),
dans une fenêtre dédiée ; sinon un navigateur interne à session persistante.
Pour agir sur n'importe quel site : rendez-vous, publication, formulaire, achat, connexion.
Après chaque action tu reçois l'état de la page : texte visible + éléments interactifs numérotés [N]. Agis avec ref=N.
Actions : open(url, new_tab?) · snapshot · click(ref) · type(ref, text, submit?) · select(ref, text) · press(key: Enter, Tab, Escape, ArrowDown…)
· scroll(direction: down|up) · back · screenshot (image de la page) · wait(seconds) · text (tout le texte de la page)
· tabs · switch_tab(tab) · eval(js, text?=chemin : enregistre la valeur renvoyée, data URL ou texte, dans ce fichier)
· upload(ref, text=chemin du fichier) · close_tab.
Identifiants : outil credentials. Code de vérification envoyé par e-mail : ouvre la messagerie web dans un nouvel onglet
(open new_tab, ex. outlook.office.com), lis le dernier message, puis switch_tab. Captcha ou code introuvable : ask_user.""",
    {
        "action": {"type": "string", "enum": ACTIONS},
        "url": {"type": "string"},
        "ref": {"type": "integer", "description": "Numéro de l'élément [N]"},
        "text": {"type": "string", "description": "Texte à saisir, option à choisir, ou chemin de fichier (upload, eval)"},
        "submit": {"type": "boolean", "description": "Appuyer sur Entrée après la saisie"},
        "new_tab": {"type": "boolean", "description": "open : dans un nouvel onglet (la page courante reste ouverte)"},
        "key": {"type": "string"},
        "direction": {"type": "string", "enum": ["down", "up"]},
        "seconds": {"type": "number"},
        "tab": {"type": "integer", "description": "Index d'onglet (switch_tab)"},
        "js": {"type": "string", "description": "Code JavaScript (eval), renvoie une valeur"},
    },
    ["action"], label="Navigateur", icon="🌐", timeout=150, untrusted=True, check=_check_browser,
)
async def browser(ctx: ToolContext, action: str, **kw) -> ToolResult:
    url = kw.get("url") or ""
    if action == "open" and url.lower().startswith(INTERNAL_SCHEMES):
        return ToolResult(INTERNAL_REFUSED, is_error=True)
    if action == "open" and url and url != "about:blank" and (why := await refusal(url, ctx.is_admin)):
        return ToolResult(f"Adresse refusée : {why}.", is_error=True)  # avant même d'ouvrir un navigateur
    try:
        return await _browser(ctx, action, **kw)
    except ChromeLost as e:
        if action in ACTING:
            return ToolResult(uncertain(f"{e} pendant l'action {action}"), is_error=True)
        raise


async def _browser(ctx: ToolContext, action: str, url: str = "", ref: int | None = None, text: str = "",
                   submit: bool = False, key: str = "", direction: str = "down", seconds: float = 2,
                   tab: int | None = None, js: str = "", new_tab: bool = False) -> ToolResult:
    ub = await manager.for_user(ctx.user_id)
    page_key = _page_key(ctx)
    # active_key et on_frame sont partagés par le navigateur : sérialiser l'action
    # entière, pas seulement les appels utilisant une même page. Le verrou est
    # libéré entre appels d'outils, y compris sur erreur ou annulation.
    async with ub.lock("tool-actions"):
        ub.on_frame = ctx.emit
        ub.active_key = page_key

        def same_page(a, b):
            return a is b or (a is not None and b is not None
                             and getattr(a, "tab_id", None) is not None
                             and a.tab_id == getattr(b, "tab_id", None))

        # Lister, choisir et fermer sont des opérations sans création de page.
        # page() crée un onglet si la conversation n'en a plus : ne pas l'appeler ici.
        if action in {"tabs", "switch_tab", "close_tab"}:
            pages = await ub.list_pages()
            current = ub.pages.get(page_key)
            page = next((p for p in pages if same_page(p, current)), None)
            if action == "tabs":
                lines = [f"{i}: {await p.title()} — {p.url}{' (actif)' if same_page(p, page) else ''}"
                         for i, p in enumerate(pages)]
                if not lines:
                    return ToolResult("aucun onglet")
                if ub.kind == "chrome":
                    lines.append("(onglets de la fenêtre d'Ely dans Chrome)")
                return ToolResult("\n".join(lines))
            if action == "switch_tab":
                if tab is None or not (0 <= tab < len(pages)):
                    return ToolResult("index d'onglet invalide (voir action=tabs)", is_error=True)
                page = pages[tab]
                await page.bring_to_front()
                ub.pages[page_key] = page
                snap = await ub.snapshot(page)
                await _emit_frame(ctx, ub, page)
                return ToolResult(snap)
            if page is None:
                ub.pages.pop(page_key, None)
                return ToolResult("Aucun onglet courant à fermer pour cette conversation ; aucun onglet créé ou fermé.")
            await page.close()
            remaining = await ub.list_pages()
            if any(same_page(p, page) for p in remaining):
                return ToolResult("Fermeture non confirmée : l'onglet est toujours présent. Aucun nouvel onglet créé.", is_error=True)
            for k, p in list(ub.pages.items()):
                if same_page(p, page):
                    ub.pages.pop(k, None)
            return ToolResult(f"Onglet fermé et absence vérifiée. {len(remaining)} onglet(s) restant(s). "
                              "Aucun onglet de remplacement créé ; utilise tabs puis switch_tab pour en choisir un.")

        if action == "open" and not url:
            return ToolResult("url manquante", is_error=True)
        page = await ub.new_page(page_key) if action == "open" and new_tab else await ub.page(page_key)

        def loc():
            if ref is None:
                raise ValueError("paramètre ref manquant")
            return page.locator(f'[data-ely-ref="{ref}"]').first

        # numéro périmé : la page a changé depuis la dernière lecture ; on rend la page à jour plutôt qu'une erreur
        if action in ELEMENT_ACTIONS and ref is not None and not await _present(page, ref):
            snap = await ub.snapshot(page)
            await _emit_frame(ctx, ub, page)
            return ToolResult(f"L'élément [{ref}] n'existe plus : la page a changé depuis la dernière lecture. "
                              f"Page actuelle, avec ses nouveaux numéros :\n\n{snap}", is_error=True)

        note = ""
        if action == "open":
            if not url.startswith(("http://", "https://", "file:", "about:")):
                url = "https://" + url
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=45000)
            except Exception as e:
                return ToolResult(f"Impossible d'ouvrir {url} : {e}", is_error=True)
            await ub.settle(page)
            try:
                clicked = await page.evaluate(CONSENT_JS)
                if clicked:
                    note = f"(bandeau cookies fermé : « {clicked} »)\n"
                    await asyncio.sleep(0.6)
            except Exception:
                pass
        elif action == "click":
            el = loc()
            try:
                await el.scroll_into_view_if_needed(timeout=5000)
                await el.click(timeout=8000)
            except ChromeLost:
                raise  # le clic est peut-être parti : surtout pas un second par JavaScript
            except Exception:
                await el.evaluate("e => e.click()")
            await ub.settle(page)
            page = await ub.page(page_key)  # un nouvel onglet a pu s'ouvrir
        elif action == "type":
            el = loc()
            if vault.TOKEN.search(text):
                try:
                    text = vault.fill(ctx.user_id, text, page.url, bool(await el.evaluate(SECRET_FIELD_JS)))
                except ValueError as e:
                    return ToolResult(f"Mot de passe non saisi : {e}.", is_error=True)
            try:
                await el.fill(text, timeout=8000)
            except Exception:
                await el.click(timeout=8000)
                await page.keyboard.press("ControlOrMeta+A")
                await page.keyboard.type(text, delay=15)
            if submit:
                await el.press("Enter")
                await ub.settle(page)
            else:
                await asyncio.sleep(0.4)  # laisse apparaître les suggestions d'autocomplétion
        elif action == "select":
            el = loc()
            try:
                await el.select_option(label=text, timeout=5000)
            except Exception:
                await el.select_option(value=text, timeout=5000)
            await ub.settle(page, 2000)
        elif action == "press":
            await page.keyboard.press(key or "Enter")
            await ub.settle(page, 3000)
        elif action == "scroll":
            await page.mouse.wheel(0, 700 if direction == "down" else -700)
            await asyncio.sleep(0.5)
        elif action == "back":
            await page.go_back(wait_until="domcontentloaded")
            await ub.settle(page)
        elif action == "wait":
            await asyncio.sleep(max(0.2, min(float(seconds), 30)))
        elif action == "screenshot":
            img = await ub.frame(page, quality=70)
            await ctx.emit("browser_frame", {"image": img, "url": page.url})
            return ToolResult(f"Capture de {page.url}", images=[{"media_type": "image/jpeg", "data": img}])
        elif action == "text":
            body = await page.evaluate("() => document.body ? document.body.innerText : ''")
            return ToolResult(f"URL : {page.url}\n\n{body}")
        elif action == "eval":
            val = await page.evaluate(_eval_expr(js))
            if text:
                return _save_eval(ctx, val, text)
            return ToolResult(f"Résultat : {val!r}"[:20000])
        elif action == "upload":
            path = ctx.resolve_path(text)
            if not path.exists():
                return ToolResult(f"Fichier introuvable : {text}", is_error=True)
            await loc().set_input_files(str(path))
        elif action != "snapshot":
            return ToolResult(f"action inconnue : {action}", is_error=True)

        snap = await ub.snapshot(page)
        await _emit_frame(ctx, ub, page)
        return ToolResult(note + snap)
