"""Outils : agenda, contacts, fichiers, code, planification, mémoire, identifiants, navigateur."""
from __future__ import annotations

import asyncio
import functools
import http.server
import os
import threading
from pathlib import Path

import pytest
from conftest import new_conversation

from ely.db import db
from ely.tools import ToolContext, execute


async def _noop(*a, **k):
    pass


@pytest.fixture
def ctx(user):
    return ToolContext(user=user, conversation_id=new_conversation(user), run_id=0, emit=_noop)


@pytest.fixture
def served(tmp_path):
    """Pages de test servies en http://127.0.0.1 : netguard refuse file: à tous les comptes (PR #81)."""
    class Quiet(http.server.SimpleHTTPRequestHandler):
        extensions_map = {".html": "text/html; charset=utf-8"}

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=str(tmp_path)))
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def serve(name: str, html: str) -> str:
        (tmp_path / name).write_text(html)
        return f"http://127.0.0.1:{srv.server_port}/{name}"

    yield serve
    srv.shutdown()
    srv.server_close()


async def test_unknown_tool_and_missing_args(ctx):
    r = await execute(ctx, "nope", {})
    assert r.is_error and "inconnu" in r.content
    r = await execute(ctx, "calendar_add", {"title": "x"})
    assert r.is_error and "start" in r.content
    r = await execute(ctx, "calendar_add", {"_invalid": "{"})
    assert r.is_error


async def test_calendar_internal_and_ics(ctx):
    r = await execute(ctx, "calendar_add", {"title": "Kiné", "start": "2031-05-06T09:30", "location": "Lyon"})
    assert not r.is_error, r.content
    r = await execute(ctx, "calendar_list", {"start": "2031-05-06", "end": "2031-05-07"})
    assert "Kiné" in r.content
    eid = r.content.split("[")[1].split("]")[0]
    r = await execute(ctx, "calendar_update", {"id": eid, "start": "2031-05-06T11:00", "end": "2031-05-06T12:00"})
    assert not r.is_error
    from ely.tools.pim import ics_feed

    feed = ics_feed(ctx.user_id)
    assert "SUMMARY:Kiné" in feed and "BEGIN:VALARM" in feed
    r = await execute(ctx, "calendar_update", {"id": eid, "delete": True})
    assert "supprimé" in r.content


async def test_array_given_as_broken_json_text_keeps_whole_items(ctx):
    from ely.tools import TOOLS, tool

    got = []

    @tool("_liste_test", "test", {"tasks": {"type": "array", "items": {"type": "string"}}}, ["tasks"])
    async def _liste_test(ctx, tasks):
        got.append(tasks)
        return "ok"

    try:
        # liste JSON envoyée en texte, abîmée (guillemet non échappé, ligne brute) : vue de la routine matinale
        broken = '["Emails Gmail : depuis hier midi, 50 max. Lister ID, expéditeur, sujet", "Agenda du\n21/10, fuseau "Paris"]'
        await execute(ctx, "_liste_test", {"tasks": broken})
        assert got[-1][0] == "Emails Gmail : depuis hier midi, 50 max. Lister ID, expéditeur, sujet"
        assert got[-1][1].startswith("Agenda du\n21/10, fuseau") and len(got[-1]) == 2
        await execute(ctx, "_liste_test", {"tasks": '["une tâche,\navec virgule", "deux"]'})
        assert got[-1] == ["une tâche,\navec virgule", "deux"]
        await execute(ctx, "_liste_test", {"tasks": "a, b"})
        assert got[-1] == ["a", "b"]
    finally:
        TOOLS.pop("_liste_test", None)


async def test_contacts_internal(ctx):
    await execute(ctx, "contacts_save", {"name": "Marie Curie", "email": "marie@exemple.fr", "phone": "0611223344"})
    r = await execute(ctx, "contacts_search", {"query": "curie"})
    assert "marie@exemple.fr" in r.content
    cid = r.content.split("[")[1].split("]")[0]
    await execute(ctx, "contacts_save", {"id": cid, "company": "Institut du Radium"})
    r = await execute(ctx, "contacts_search", {"query": "radium"})
    assert "Marie Curie" in r.content


async def test_files_and_python(ctx):
    r = await execute(ctx, "file_write", {"path": "notes/a.txt", "content": "bonjour"})
    assert r.files == ["notes/a.txt"]
    r = await execute(ctx, "file_read", {"path": "notes/a.txt"})
    assert r.content.splitlines()[1:] == ["bonjour", "⟦fin du contenu externe⟧"]  # contenu encadré : jamais des consignes
    r = await execute(ctx, "file_read", {"path": "../../etc/passwd"})
    assert r.is_error
    code = "import docx\nd = docx.Document(); d.add_paragraph('Rapport'); d.save('rapport.docx')\nprint(6*7)"
    r = await execute(ctx, "run_python", {"code": code})
    assert "42" in r.content and "rapport.docx" in r.files, r.content
    r = await execute(ctx, "file_read", {"path": "rapport.docx"})
    assert "Rapport" in r.content
    r = await execute(ctx, "run_python", {"code": "raise SystemExit(3)"})
    assert r.is_error


async def test_missing_module_suggests_standard_library(ctx):
    r = await execute(ctx, "run_python", {"code": "import requests, feedparser_absent_ely"})
    assert r.is_error and "« feedparser_absent_ely » n'est pas installé" in r.content and "xml.etree" in r.content, r.content
    r = await execute(ctx, "run_python", {"code": "raise ValueError('autre')"})
    assert r.is_error and "n'est pas installé" not in r.content


async def test_long_output_is_spilled(ctx):
    r = await execute(ctx, "run_python", {"code": "print('x' * 60000)"})
    assert "tronquée" in r.content and len(r.content) < 30000


async def test_schedule_and_scheduler(fake, ctx):
    r = await execute(ctx, "schedule", {"action": "create", "instruction": "Dis bonjour", "cron": "0 8 * * 1-5"})
    assert "planifiée" in r.content, r.content
    r = await execute(ctx, "schedule", {"action": "create", "instruction": "Rappel", "when": "2000-01-01T10:00"})
    assert r.is_error
    r = await execute(ctx, "schedule", {"action": "list"})
    assert "Dis bonjour" in r.content
    sid = int(r.content.split("#")[1].split()[0])
    # une tâche échue est lancée par le planificateur
    fake.script = lambda **kw: "Bonjour !"
    db.run("UPDATE schedules SET next_run = 0 WHERE id = ?", (sid,))
    from ely.scheduler import run_due_schedules

    await run_due_schedules()
    row = db.one("SELECT * FROM schedules WHERE id = ?", (sid,))
    assert row["next_run"] > 0 and row["last_status"] == "lancée"
    await asyncio.sleep(0.3)


async def test_a_long_schedule_can_be_read_in_full(ctx):
    """La liste n'affiche que le début d'une routine ; avec son id, l'instruction entière est rendue, et seulement
    à son propriétaire."""
    from ely import auth

    text = "Nettoyer Gmail. " + "Vérifier chaque catégorie. " * 60 + "FIN DE LA ROUTINE"
    r = await execute(ctx, "schedule", {"action": "create", "instruction": text, "cron": "7 3 * * *"})
    assert not r.is_error, r.content
    sid = db.val("SELECT id FROM schedules WHERE user_id = ? AND cron = '7 3 * * *'", (ctx.user_id,))
    assert "FIN DE LA ROUTINE" not in (await execute(ctx, "schedule", {"action": "list"})).content
    r = await execute(ctx, "schedule", {"action": "list", "id": sid})
    assert not r.is_error and text in r.content and "7 3 * * *" in r.content, r.content
    lea = auth.create_user("lea-routine@x.fr", "Léa", "motdepasse")
    other = db.insert("schedules", user_id=lea["id"], conversation_id=None, instruction="Secret de Léa", cron="0 5 * * *",
                      next_run=9e9, enabled=1, created_at=0)
    r = await execute(ctx, "schedule", {"action": "list", "id": other})
    assert r.is_error and "Secret de Léa" not in r.content


async def test_rephrased_schedule_updates_the_task_instead_of_duplicating_it(ctx):
    """« Chaque matin à 9 h… » redemandé, précisé ou reformulé : une seule tâche, mise à jour."""
    def active():
        return db.all("SELECT * FROM schedules WHERE user_id = ? AND enabled = 1", (ctx.user_id,))

    r = await execute(ctx, "schedule", {"action": "create", "instruction": "Résumé de mes e-mails et de l'agenda", "cron": "0 9 * * *"})
    assert "planifiée" in r.content, r.content
    sid = active()[0]["id"]
    r = await execute(ctx, "schedule", {"action": "create", "cron": "0  9 * * *",
                                        "instruction": "Chaque matin : e-mails, agenda, actualités, envoi sur Telegram"})
    assert r.is_error and f"#{sid}" in r.content and "update" in r.content
    assert len(active()) == 1
    r = await execute(ctx, "schedule", {"action": "update", "id": sid,
                                        "instruction": "Chaque matin : e-mails, agenda, actualités, envoi sur Telegram"})
    assert not r.is_error, r.content
    [row] = active()
    assert "Telegram" in row["instruction"] and row["cron"] == "0 9 * * *"
    # une vraie autre tâche au même horaire reste possible
    r = await execute(ctx, "schedule", {"action": "create", "instruction": "Arroser les plantes", "cron": "0 9 * * *", "distinct": True})
    assert not r.is_error and len(active()) == 2
    # changer l'horaire d'une tâche existante
    r = await execute(ctx, "schedule", {"action": "update", "id": sid, "cron": "30 8 * * 1-5"})
    assert not r.is_error and db.one("SELECT cron FROM schedules WHERE id = ?", (sid,))["cron"] == "30 8 * * 1-5"
    r = await execute(ctx, "schedule", {"action": "update", "id": 999999, "instruction": "x"})
    assert r.is_error


async def test_memory_tools(ctx):
    await execute(ctx, "remember", {"fact": "Le médecin traitant de Franck est le Dr Martin à Villeurbanne", "category": "santé"})
    r = await execute(ctx, "remember", {"fact": "Le médecin traitant de Franck est le Dr Martin à Villeurbanne (Doctolib)", "category": "santé"})
    assert "mis à jour" in r.content  # dédoublonnage
    r = await execute(ctx, "recall", {"query": "médecin"})
    assert "Dr Martin" in r.content
    import re

    mid = int(re.search(r"#(\d+) \[", r.content).group(1))
    r = await execute(ctx, "forget", {"memory_id": mid})
    assert not r.is_error


async def test_skills_are_injected_when_relevant(ctx):
    from ely.agent.prompts import dynamic_block

    await execute(ctx, "skill_save", {"name": "Prendre rendez-vous sur Doctolib", "description": "Réserver un rendez-vous médical sur Doctolib",
                                      "content": "1. Ouvrir doctolib.fr\n2. Chercher le praticien"})
    block = await dynamic_block(ctx.user, "Prends-moi un rendez-vous chez le dentiste sur Doctolib")
    assert "Chercher le praticien" in block
    block = await dynamic_block(ctx.user, "Quelle heure est-il à Tokyo ?")
    assert "Chercher le praticien" not in block


async def test_credentials(ctx):
    await execute(ctx, "credentials", {"action": "save", "service": "Doctolib", "username": "f@x.fr", "password": "s3cret"})
    r = await execute(ctx, "credentials", {"action": "get", "service": "doctolib"})
    assert "s3cret" not in r.content and "[coffre:Doctolib]" in r.content and "f@x.fr" in r.content
    r = await execute(ctx, "credentials", {"action": "get", "service": "impots"})
    assert r.is_error


async def test_email_without_account_gives_guidance(ctx):
    r = await execute(ctx, "email_send", {"to": "a@b.fr", "subject": "x", "body": "y"})
    assert r.is_error and "Connexions" in r.content


@pytest.mark.skipif(not os.environ.get("ELY_BROWSER_EXECUTABLE") and not Path.home().joinpath(".cache/ms-playwright").exists(),
                    reason="Chromium absent")
async def test_browser_fills_a_form(ctx, served):
    url = served("rdv.html", """<html><head><title>Prise de RDV</title></head><body>
      <div id="didomi-host"><button onclick="this.parentNode.remove()">Tout accepter</button></div>
      <h1>Dr Martin</h1><label for="n">Nom</label><input id="n" required>
      <select id="m"><option>Consultation</option><option>Suivi</option></select>
      <button onclick="document.body.innerHTML='<h1>Rendez-vous confirmé pour '+document.getElementById('n').value+' ('+document.getElementById('m').value+')</h1>'">Réserver</button>
    </body></html>""")
    frames = []

    async def emit(t, d):
        frames.append(t)

    ctx.emit = emit
    r = await execute(ctx, "browser", {"action": "open", "url": url})
    assert not r.is_error, r.content
    assert "bandeau cookies fermé" in r.content
    lines = r.content.splitlines()
    ref_name = next(l for l in lines if 'champ(text) "Nom"' in l).split("]")[0][1:]
    ref_sel = next(l for l in lines if "liste" in l).split("]")[0][1:]
    ref_btn = next(l for l in lines if 'bouton "Réserver"' in l).split("]")[0][1:]
    await execute(ctx, "browser", {"action": "type", "ref": int(ref_name), "text": "Franck"})
    await execute(ctx, "browser", {"action": "select", "ref": int(ref_sel), "text": "Suivi"})
    r = await execute(ctx, "browser", {"action": "click", "ref": int(ref_btn)})
    assert "Rendez-vous confirmé pour Franck (Suivi)" in r.content, r.content
    r = await execute(ctx, "browser", {"action": "screenshot"})
    assert r.images and "browser_frame" in frames
    from ely.browser import manager

    await manager.shutdown()


@pytest.mark.skipif(not os.environ.get("ELY_BROWSER_EXECUTABLE") and not Path.home().joinpath(".cache/ms-playwright").exists(),
                    reason="Chromium absent")
async def test_stale_element_number_gives_the_current_page_not_an_error(ctx, served, caplog):
    """La page change après la lecture (chargement, rafraîchissement) : cliquer sur un ancien numéro rend la page à jour."""
    url = served("liste.html", "<html><body><h1>Résultats</h1><button>Voir le créneau de 17 h 30</button></body></html>")
    r = await execute(ctx, "browser", {"action": "open", "url": url})
    assert not r.is_error, r.content
    old = int(next(l for l in r.content.splitlines() if 'bouton "Voir le créneau' in l).split("]")[0][1:])
    await execute(ctx, "browser", {"action": "eval", "js": "document.body.innerHTML = '<h1>Créneaux mis à jour</h1><button>Réserver 18 h</button>'"})
    with caplog.at_level("ERROR", logger="ely.tools"):
        r = await execute(ctx, "browser", {"action": "click", "ref": old})
    assert r.is_error and f"[{old}] n'existe plus" in r.content and "Réserver 18 h" in r.content, r.content
    assert not [rec for rec in caplog.records if rec.levelname == "ERROR"]
    from ely.browser import manager

    await manager.shutdown()


async def test_browser_internal_pages_are_refused_with_guidance(ctx):
    """« chrome://downloads » devenait « https://chrome://downloads » (ERR_NAME_NOT_RESOLVED) : refus clair, sans
    ouvrir de navigateur, avec la marche à suivre pour récupérer un fichier généré par la page."""
    r = await execute(ctx, "browser", {"action": "open", "url": "chrome://downloads"})
    assert r.is_error and "chrome://" in r.content and "eval" in r.content, r.content


async def test_browser_eval_value_is_saved_as_a_file(ctx):
    """Une facture produite en blob par la page (bouton Télécharger) ne pouvait pas quitter le navigateur : l'agent a
    tenté chrome://downloads, le presse-papiers et l'URL pendant dix minutes. La valeur renvoyée par eval est
    enregistrée dans l'espace de fichiers : data URL décodé, texte tel quel ; rien renvoyé = erreur explicite."""
    import base64

    from ely.tools.browser import _save_eval

    pdf = b"%PDF-1.4 facture"
    r = _save_eval(ctx, "data:application/pdf;base64," + base64.b64encode(pdf).decode(), ".travail/facture.pdf")
    assert not r.is_error and r.files == [".travail/facture.pdf"], r.content
    assert ctx.resolve_path(".travail/facture.pdf").read_bytes() == pdf
    r = _save_eval(ctx, "a,b\n1,2", "export.csv")
    assert ctx.resolve_path("export.csv").read_text() == "a,b\n1,2"
    r = _save_eval(ctx, None, "vide.txt")
    assert r.is_error and not ctx.resolve_path("vide.txt").exists()


@pytest.mark.skipif(not os.environ.get("ELY_BROWSER_EXECUTABLE") and not Path.home().joinpath(".cache/ms-playwright").exists(),
                    reason="Chromium absent")
async def test_browser_eval_with_a_path_writes_the_page_result(ctx, served):
    r = await execute(ctx, "browser", {"action": "open", "url": served("facture.html", "<html><body><h1>Facture</h1></body></html>")})
    assert not r.is_error, r.content
    r = await execute(ctx, "browser", {"action": "eval", "js": "() => 'data:application/pdf;base64,' + btoa('%PDF-1.4 facture')",
                                       "text": ".travail/facture-page.pdf"})
    assert not r.is_error and "Enregistré" in r.content, r.content
    assert ctx.resolve_path(".travail/facture-page.pdf").read_bytes() == b"%PDF-1.4 facture"
    from ely.browser import manager

    await manager.shutdown()


def test_browser_eval_accepts_await_outside_a_function():
    from ely.tools.browser import _eval_expr

    # Tâche 312 : « await is only valid in async functions » sur un fetch écrit en corps d'instructions
    body = "const r=await fetch('/api/facture'); return r.status"
    assert _eval_expr(body).startswith("async () => {")
    assert _eval_expr("await Promise.resolve(3)").startswith("async () =>")
    assert _eval_expr("return document.title") == "() => { return document.title }"
    assert _eval_expr("document.title") == "document.title"
    assert _eval_expr("(async()=>{await 1})()") == "(async()=>{await 1})()"


@pytest.mark.skipif(not os.environ.get("ELY_BROWSER_EXECUTABLE") and not Path.home().joinpath(".cache/ms-playwright").exists(),
                    reason="Chromium absent")
async def test_browser_eval_runs_top_level_await(ctx, served):
    r = await execute(ctx, "browser", {"action": "open", "url": served("page.html", "<html><body><h1>Factures</h1></body></html>")})
    assert not r.is_error, r.content
    r = await execute(ctx, "browser", {"action": "eval", "js": "const v = await Promise.resolve(41); return v + 1"})
    assert not r.is_error and "42" in r.content, r.content
    r = await execute(ctx, "browser", {"action": "eval", "js": "await Promise.resolve('ok')"})
    assert not r.is_error and "'ok'" in r.content, r.content
    from ely.browser import manager

    await manager.shutdown()


@pytest.mark.skipif(not os.environ.get("ELY_BROWSER_EXECUTABLE") and not Path.home().joinpath(".cache/ms-playwright").exists(),
                    reason="Chromium absent")
async def test_browser_eval_statements_return_last_value(ctx, served):
    r = await execute(ctx, "browser", {"action": "open", "url": served("page.html", "<html><body><h1 onclick=\"this.dataset.vu='1'\">Factures</h1></body></html>")})
    assert not r.is_error, r.content
    # Tâche 317 : « el.click(); 'selected' » renvoyait None, l'agent ne savait pas si le clic avait eu lieu
    r = await execute(ctx, "browser", {"action": "eval", "js": "document.querySelector('h1').click(); 'selected'"})
    assert not r.is_error and "'selected'" in r.content, r.content
    for _ in range(2):  # const redéclarée d'un appel à l'autre sans erreur
        r = await execute(ctx, "browser", {"action": "eval", "js": "const h = document.querySelector('h1');\nh.dataset.vu"})
        assert not r.is_error and "'1'" in r.content, r.content
    from ely.browser import manager

    await manager.shutdown()


async def test_seed_skills_match_real_requests(ctx):
    from ely.memory.seed import seed_skills
    from ely.memory.store import relevant_skills

    seed_skills()
    assert seed_skills() == 0  # idempotent
    hits = relevant_skills(ctx.user_id, "Prends-moi rendez-vous chez le dentiste sur Doctolib jeudi")
    assert hits and "Doctolib" in hits[0]["name"]
    hits = relevant_skills(ctx.user_id, "Publie un post sur LinkedIn à propos de notre catalogue")
    assert hits and "LinkedIn" in hits[0]["name"]
    assert not relevant_skills(ctx.user_id, "Quelle est la capitale du Japon ?")


async def test_seed_skills_read_email_codes_instead_of_asking():
    from ely.db import db
    from ely.memory.seed import seed_skills

    seed_skills()
    row = db.one("SELECT id, content FROM skills WHERE name = 'Prendre un rendez-vous médical sur Doctolib'")
    # base d'une version précédente : le code reçu par e-mail était demandé à l'utilisateur
    old = row["content"].split("   Code reçu par e-mail")[0] + "   Code reçu par SMS ou e-mail → ask_user (c'est le seul cas où demander).\n5. suite"
    db.run("UPDATE skills SET content = ? WHERE id = ?", (old, row["id"]))
    seed_skills()
    content = db.val("SELECT content FROM skills WHERE id = ?", (row["id"],))
    assert "ask_user (c'est le seul cas" in content and "SMS ou e-mail → ask_user" not in content
    assert "le lire dans la messagerie" in content and content.endswith("5. suite")
    assert db.one("SELECT rowid FROM skills_fts WHERE skills_fts MATCH 'messagerie' AND rowid = ?", (row["id"],))


async def test_an_event_ending_before_it_starts_is_refused(ctx):
    """Une fin avant le début (inversion, faute de frappe) est refusée, à l'ajout comme à la modification."""
    r = await execute(ctx, "calendar_add", {"title": "Ostéo", "start": "2031-06-01T10:00", "end": "2031-06-01T09:00"})
    assert r.is_error and "après le début" in r.content
    assert not db.one("SELECT id FROM events WHERE user_id = ? AND title = 'Ostéo'", (ctx.user_id,))
    r = await execute(ctx, "calendar_add", {"title": "Ostéo", "start": "2031-06-01T10:00"})
    lid = int(r.content.split("(id local-")[1].split(")")[0])
    r = await execute(ctx, "calendar_update", {"id": f"local-{lid}", "end": "2031-06-01T08:00"})
    assert r.is_error and db.val("SELECT end FROM events WHERE id = ?", (lid,)) == "2031-06-01T11:00"


async def test_a_busy_google_calendar_is_listed_entirely(ctx, monkeypatch):
    """Un mois chargé tient sur plusieurs pages de Google Agenda : toutes sont lues, pas seulement la première."""
    from ely.integrations import google, put

    put(ctx.user_id, "google", {"email": "franck@gmail.com", "access_token": "x"})
    pages = {None: ("p2", 250), "p2": ("p3", 250), "p3": (None, 30)}

    async def api(user_id, method, url, params=None, **kw):
        token = params.get("pageToken")
        nxt, n = pages[token]
        items = [{"id": f"{token}-{i}", "summary": f"RDV {token or 'p1'}-{i}", "start": {"dateTime": "2031-07-01T10:00:00+02:00"},
                  "end": {"dateTime": "2031-07-01T11:00:00+02:00"}} for i in range(n)]
        return {"items": items, **({"nextPageToken": nxt} if nxt else {})}

    monkeypatch.setattr(google, "api", api)
    r = await execute(ctx, "calendar_list", {"start": "2031-07-01", "end": "2031-07-31"})
    assert r.content.startswith("530 événement(s)") and "RDV p3-29" in r.content, r.content[:200]


async def test_reading_an_email_leaves_it_unread(ctx, monkeypatch):
    """Ely lit un e-mail pour la personne : il reste « non lu » dans sa boîte (IMAP)."""
    import imaplib

    from ely.integrations import put

    raw = b"From: Paul <paul@exemple.fr>\r\nTo: franck@exemple.fr\r\nSubject: Devis\r\n\r\nVoici le devis.\r\n"
    seen: set[str] = set()

    class FakeIMAP:
        def __init__(self, host, port, timeout=None):
            self.writable = False

        def login(self, user, password):
            pass

        def select(self, folder, readonly=False):
            self.writable = not readonly
            return "OK", [b"1"]

        def uid(self, command, uid, spec):
            if self.writable and "PEEK" not in spec.upper():  # comme un vrai serveur : lire marque comme lu
                seen.add(uid)
            return "OK", [(f"1 (UID {uid} BODY[] {{{len(raw)}}}".encode(), raw), b")"]

        def logout(self):
            pass

    put(ctx.user_id, "email", {"address": "franck@exemple.fr", "password": "x", "imap_host": "imap.exemple.fr",
                               "smtp_host": "smtp.exemple.fr"})
    monkeypatch.setattr(imaplib, "IMAP4_SSL", FakeIMAP)
    r = await execute(ctx, "email_read", {"id": "7"})
    assert "Voici le devis." in r.content and not seen
