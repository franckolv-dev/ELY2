"""Lecture de pages : un site qui bloque les robots oriente vers le navigateur au lieu d'une erreur brute."""
from __future__ import annotations

import http.server
import socket
import threading

import pytest
from conftest import new_conversation

from ely.tools import ToolContext, execute


async def _noop(*a, **k):
    pass


@pytest.fixture
def site(monkeypatch):
    """Un marchand protégé : la fiche produit répond 403 aux lectures automatiques, le reste 404 ou 200. Il tourne
    sur le Mac pour le test : l'administrateur l'ouvre comme il ouvrirait un hôte de son réseau."""
    from ely.config import settings

    monkeypatch.setattr(settings, "admin_internal_hosts", ["localhost", "127.0.0.1"])
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            status = {"/fiche": 403, "/page": 200}.get(self.path, 404)
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            body = b"<p>Contenu lisible de la page.</p>" * 20 if status == 200 else b"<p>Access denied</p>"
            self.wfile.write(b"<html><title>Page</title><body>" + body + b"</body></html>")

        def log_message(self, *a):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://localhost:{port}"
    server.shutdown()


async def test_web_fetch_names_the_bot_block_and_points_to_the_browser(site, user):
    """Darty, Fnac… répondent 403 à web_fetch : le modèle doit comprendre qu'insister est vain et ouvrir la page avec
    browser, plutôt que de lire une exception HTTP avec un lien vers la documentation Mozilla."""
    ctx = ToolContext(user=user, conversation_id=new_conversation(user), run_id=0, emit=_noop)
    r = await execute(ctx, "web_fetch", {"url": f"{site}/fiche"})
    assert r.is_error
    assert "HTTP 403" in r.content and "browser action=open" in r.content and "inutile de réessayer" in r.content
    assert "HTTPStatusError" not in r.content and "mozilla" not in r.content.lower()

    r = await execute(ctx, "web_fetch", {"url": f"{site}/absente"})
    assert r.is_error and "HTTP 404" in r.content and "web_search" in r.content and "HTTPStatusError" not in r.content

    r = await execute(ctx, "web_fetch", {"url": f"{site}/page"})
    assert not r.is_error and "Contenu lisible" in r.content


@pytest.fixture
def pages(monkeypatch):
    """Sert des pages choisies par le test : chemin -> (type, corps). Sans navigateur : la lecture directe suffit."""
    from ely import browser
    from ely.config import settings

    async def no_browser(*a, **k):
        raise RuntimeError("pas de navigateur dans ce test")

    monkeypatch.setattr(browser, "render_page", no_browser)
    monkeypatch.setattr(settings, "admin_internal_hosts", ["localhost", "127.0.0.1"])
    served: dict[str, tuple[str, str]] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            ctype, body = served[self.path]
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, *a):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://localhost:{server.server_address[1]}", served
    server.shutdown()


async def _fetch(user, url: str, **args) -> str:
    ctx = ToolContext(user=user, conversation_id=new_conversation(user), run_id=0, emit=_noop)
    r = await execute(ctx, "web_fetch", {"url": url, **args})
    assert not r.is_error, r.content
    return r.content


async def test_a_sitemap_keeps_each_address_apart_from_its_date(pages, user):
    """La date collée à l'adresse (« …/s-envoler/2026-12-18 ») faisait annoncer un sitemap cassé qui ne l'était pas."""
    base, served = pages
    served["/sitemap.xml"] = ("application/xml", """<?xml version="1.0" encoding="UTF-8"?>
<!-- produit par une extension --><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" xmlns:image="http://www.google.com/schemas/sitemap-image/1.1">
<url><loc>https://exemple.fr/livres/s-envoler/</loc><lastmod>2026-12-18</lastmod>
<image:image><image:loc>https://exemple.fr/couverture.jpg</image:loc></image:image></url>
<!-- pages --><url><loc>https://exemple.fr/?a=1&amp;b=2</loc></url></urlset>""")
    lines = (await _fetch(user, f"{base}/sitemap.xml")).splitlines()
    assert "- https://exemple.fr/livres/s-envoler/ (modifié : 2026-12-18)" in lines
    assert "- https://exemple.fr/?a=1&b=2" in lines
    assert any("2 adresses" in line for line in lines)
    assert not any("couverture.jpg" in line for line in lines)


async def test_a_sitemap_index_lists_its_sitemaps(pages, user):
    base, served = pages
    served["/index.xml"] = ("text/xml", """<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
<sitemap><loc>https://exemple.fr/pages.xml</loc><lastmod>2026-12-01</lastmod></sitemap></sitemapindex>""")
    assert "- https://exemple.fr/pages.xml (modifié : 2026-12-01)" in await _fetch(user, f"{base}/index.xml")


PARAGRAPHS = "<p>Un roman sur le départ et le retour, lu par des milliers de lecteurs.</p>" * 400


async def test_structured_data_is_reported_even_on_a_long_page(pages, user):
    """Sans elles, le modèle conclut que la page n'a aucun balisage schema.org."""
    base, served = pages
    served["/livre"] = ("text/html", """<html><head><title>Livre</title>
<script type="application/ld+json">{"@context":"https://schema.org","@graph":[{"@type":"Book","name":"S'envoler",
"author":{"@type":"Person","name":"Olivia"}},{"@type":["BreadcrumbList"]}]}</script>
<script type="application/ld+json">{ceci n'est pas du JSON}</script></head><body>""" + PARAGRAPHS + "</body></html>")
    text = await _fetch(user, f"{base}/livre", max_chars=4000)
    assert "Données structurées" in text and "Book, Person, BreadcrumbList" in text and "S'envoler" in text
    assert "Un roman sur le départ" in text
    assert len(text) < 4200  # la limite demandée comprend les données structurées


async def test_a_page_without_structured_data_says_nothing_about_it(pages, user):
    base, served = pages
    served["/simple"] = ("text/html", f"<html><title>Simple</title><body>{PARAGRAPHS}</body></html>")
    assert "Données structurées" not in await _fetch(user, f"{base}/simple")


async def test_absurdly_nested_structured_data_does_not_hide_the_page(pages, user):
    base, served = pages
    nested = '{"@type":"Book","x":' + "[" * 200_000 + "]" * 200_000 + "}"
    served["/piege"] = ("text/html", f'<html><title>P</title><script type="application/ld+json">{nested}</script>{PARAGRAPHS}</html>')
    assert "Un roman sur le départ" in await _fetch(user, f"{base}/piege")
