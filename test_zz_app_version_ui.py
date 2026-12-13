"""Headless-Chrome test of Settings > App Version Management: the real partial + JS run in the browser, every API call goes to the real
FastAPI app (mongomock). Skipped when Playwright / Chrome is missing."""
import os
import shutil
import sys

import pytest

pw = pytest.importorskip("playwright.sync_api")
CHROME = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chromium-browser")
if not CHROME:
    pytest.skip("no Chrome/Chromium available", allow_module_level=True)

from fastapi.testclient import TestClient

import server
from services import app_version_policy as AV
from test_zz_app_version_policy import PLAY, STORE, _world  # noqa: F401  (autouse fixture: users, roles, clean collections)

fake = sys.modules["database"].db
c = TestClient(server.app)
ROOT = os.path.dirname(os.path.abspath(__file__))
ORIGIN = "http://offro.test"


def read(*p):
    return open(os.path.join(ROOT, *p), encoding="utf-8").read()


@pytest.fixture
def page(_world):
    with pw.sync_playwright() as p:
        b = p.chromium.launch(executable_path=CHROME, args=["--no-sandbox"], headless=True)
        ctx = b.new_context()
        pg = ctx.new_page()
        errors = []
        pg.on("pageerror", lambda e: errors.append(str(e)))
        pg._token = "sa"
        pg._me = None

        def route(r):
            req = r.request
            if req.url == ORIGIN + "/h":
                me = "" if pg._me is None else "window._rbacMe=%s;" % pg._me
                html = "<!doctype html><html><body><script>%s</script>%s</body></html>" % (me, read("templates", "partials", "app_versions.html"))
                return r.fulfill(status=200, content_type="text/html", body=html)
            kw = {"headers": {"Authorization": "Bearer " + pg._token}}
            if req.post_data:
                kw["content"] = req.post_data
                kw["headers"]["Content-Type"] = "application/json"
            resp = c.request(req.method, req.url[len(ORIGIN):], **kw)
            r.fulfill(status=resp.status_code, content_type="application/json", body=resp.text)

        ctx.route(ORIGIN + "/**", route)

        def load():
            pg.goto(ORIGIN + "/h")
            pg.add_script_tag(content=read("static", "js", "app_versions.js"))
            pg.evaluate("AppVersions.open()")
            pg.wait_for_selector(".av-card")
        pg.load = load
        yield pg
        b.close()
    assert errors == [], errors


def card(pg, plat):
    return pg.locator('.av-card[data-platform="%s"]' % plat)


def fill_android(pg, **v):
    box = card(pg, "android")
    for k, val in v.items():
        el = box.locator('[data-f="%s"]' % k)
        if k in ("enforce", "store_confirmed"):
            el.set_checked(bool(val))
        else:
            el.fill(str(val))


def test_two_independent_cards_and_all_fields(page):
    page.load()
    assert page.locator(".av-card").count() == 2
    txt = page.inner_text("#av_cards").lower()
    for w in ("Latest published version", "Latest build number", "Minimum supported version", "Minimum supported build",
              "Play Store URL", "App Store URL", "Mandatory update message", "Enforce mandatory update"):
        assert w.lower() in txt, w
    assert "optional" not in txt.lower().replace("no optional", "")


def test_save_android_only_then_history_shows_it(page):
    page.load()
    fill_android(page, latest_version="1.1.7", latest_build="76", min_version="1.1.6", min_build="75", store_url=PLAY,
                 message="Please update.", enforce=True, store_confirmed=True)
    card(page, "android").locator("[data-save]").click()
    page.wait_for_function("document.querySelector('.av-card[data-platform=android] [data-msg]').textContent === 'Saved.'")
    assert fake[AV.POLICY].find_one({"_id": "android"})["min_version"] == "1.1.6"
    assert fake[AV.POLICY].find_one({"_id": "ios"}) is None                       # iOS untouched
    page.wait_for_function("document.getElementById('av_hist').innerText.includes('Asha Admin')")
    hist = page.inner_text("#av_hist")
    assert "Android" in hist and "1.1.6 (75)" in hist and "Off → On" in hist


def test_server_messages_are_shown(page):
    page.load()
    fill_android(page, latest_version="1.1.7", latest_build="76", min_version="1.1.9", min_build="1", store_url=PLAY, enforce=True,
                 store_confirmed=True)
    card(page, "android").locator("[data-save]").click()
    page.wait_for_function("document.querySelector('.av-card[data-platform=android] [data-msg]').textContent.length > 0")
    assert "cannot be higher than the latest" in card(page, "android").locator("[data-msg]").inner_text()
    assert fake[AV.POLICY].count_documents({}) == 0
    fill_android(page, min_version="1.1.6", store_confirmed=False)
    card(page, "android").locator("[data-save]").click()
    page.wait_for_function("document.querySelector('.av-card[data-platform=android] [data-msg]').textContent.includes('live in the store')")


def test_ios_saves_with_app_store_link(page):
    page.load()
    box = card(page, "ios")
    for k, v in (("latest_version", "1.1.7"), ("latest_build", "76"), ("min_version", "1.1.2"), ("min_build", "70"), ("store_url", STORE)):
        box.locator('[data-f="%s"]' % k).fill(v)
    box.locator('[data-f="enforce"]').check()
    box.locator('[data-f="store_confirmed"]').check()
    box.locator("[data-save]").click()
    page.wait_for_function("document.querySelector('.av-card[data-platform=ios] [data-msg]').textContent === 'Saved.'")
    assert fake[AV.POLICY].find_one({"_id": "ios"})["store_url"] == STORE


def test_view_only_user_cannot_save(page):
    page._token = "low"
    page._me = '{role:"Viewer",permissions:{Settings:{view:true}}}'
    page.load()
    assert page.locator("[data-save]").count() == 0
    assert "View only" in page.inner_text("#av_cards")
    assert card(page, "android").locator('[data-f="min_version"]').is_disabled()


def test_user_without_permission_sees_denied(page):
    page._token = "none"
    page.goto(ORIGIN + "/h")
    page.add_script_tag(content=read("static", "js", "app_versions.js"))
    page.evaluate("AppVersions.open()")
    page.wait_for_function("!document.getElementById('av_denied').hidden")
    assert page.locator(".av-card").count() == 0
