"""Assistant de premier lancement, dans un vrai navigateur : choisir le modèle sans ouvrir le .env."""
from __future__ import annotations

import os
from contextlib import asynccontextmanager

import pytest
from test_interface import ely_url, until  # noqa: F401 (fixture)

from ely import auth
from ely.db import db, now

pytestmark = pytest.mark.skipif(not os.environ.get("ELY_BROWSER_EXECUTABLE"), reason="Chromium absent")


@asynccontextmanager
async def page_of(url, user):
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        browser = await p.chromium.launch(executable_path=os.environ["ELY_BROWSER_EXECUTABLE"])
        ctx = await browser.new_context(locale="fr-FR")
        await ctx.add_cookies([{"name": "ely_token", "value": auth.create_session(user["id"]), "url": url}])
        page = await ctx.new_page()
        await page.goto(url)
        try:
            yield page
        finally:
            await browser.close()


async def enter_key(page, key):
    await until(page, "!!document.querySelector('.onboarding select[name=provider]')")
    await page.select_option(".onboarding select[name=provider]", "openai")
    await page.fill(".onboarding input[name=key]", key)
    await page.click(".onboarding .key-save")


async def test_wizard_shows_then_leaves_after_a_working_key(ely_url, setup_env, fake_vendor, user):  # noqa: F811
    async with page_of(ely_url, user) as page:
        await enter_key(page, "good-key")
        await until(page, "document.querySelector('.onboarding') === null")
        await until(page, "[...document.querySelectorAll('.toast')].some((e) => e.textContent.includes('Ely est prête'))")
        await until(page, "!!document.querySelector('.welcome') && !document.querySelector('.banner.warn')")
    assert setup_env.read_text() == "OPENAI_API_KEY=good-key\n"


async def test_refused_key_shows_the_error_and_keeps_the_wizard(ely_url, setup_env, fake_vendor, user):  # noqa: F811
    async with page_of(ely_url, user) as page:
        await enter_key(page, "bad")
        await until(page, "(document.querySelector('.key-error')?.textContent || '').includes('Clé refusée')")
        assert await page.locator(".onboarding").count() == 1
    assert not setup_env.exists()


async def test_key_without_credit_shows_the_provider_message(ely_url, setup_env, fake_vendor, user):  # noqa: F811
    fake_vendor.state["quota"] = True
    async with page_of(ely_url, user) as page:
        await enter_key(page, "good-key")
        await until(page, "(document.querySelector('.onb-error')?.textContent || '').includes('quota')")
        assert await page.locator(".onboarding").count() == 1


async def test_after_a_first_answer_an_outage_shows_only_the_banner(ely_url, setup_env, user):  # noqa: F811
    db.insert("usage", user_id=user["id"], model="lmstudio:gemma", purpose="agent", created_at=now())
    async with page_of(ely_url, user) as page:
        await until(page, "!!document.querySelector('.banner.warn')")
        await page.wait_for_load_state("networkidle")
        assert await page.locator(".onboarding").count() == 0
        await page.click(".banner.warn button")
        await until(page, "!!document.querySelector('.onboarding')")
