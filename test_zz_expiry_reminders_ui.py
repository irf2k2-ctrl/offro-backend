"""Headless-Chrome test of Notifications > Expiry Reminders: real partial + JS, every call goes to the real FastAPI app (mongomock)."""
import os
import shutil
import sys
from datetime import datetime

import pytest

pw = pytest.importorskip("playwright.sync_api")
CHROME = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chromium-browser")
if not CHROME:
    pytest.skip("no Chrome/Chromium available", allow_module_level=True)

from fastapi.testclient import TestClient

import server
from services import expiry_reminders as ER
from test_zz_expiry_reminders import _world, merchant, product, Sender  # noqa: F401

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
        pg._token, pg._me = "sa", None

        def route(r):
            req = r.request
            if req.url == ORIGIN + "/h":
                me = "" if pg._me is None else "window._rbacMe=%s;" % pg._me
                return r.fulfill(status=200, content_type="text/html",
                                 body="<!doctype html><html><body><script>%s</script>%s</body></html>" % (me, read("templates", "partials", "expiry_reminders.html")))
            kw = {"headers": {"Authorization": "Bearer " + pg._token}}
            if req.post_data:
                kw["content"] = req.post_data
                kw["headers"]["Content-Type"] = "application/json"
            resp = c.request(req.method, req.url[len(ORIGIN):], **kw)
            r.fulfill(status=resp.status_code, content_type="application/json", body=resp.text)

        ctx.route(ORIGIN + "/**", route)

        def load():
            pg.goto(ORIGIN + "/h")
            pg.add_script_tag(content=read("static", "js", "expiry_reminders.js"))
            pg.evaluate("ExpiryReminders.open()")
            pg.wait_for_function("document.getElementById('er_first').value !== ''")
        pg.load = load
        pg.errors = errors
        yield pg
        b.close()
    assert not errors, errors


def test_settings_load_edit_save_and_persist(page):
    page.load()
    assert page.input_value("#er_first") == "4" and page.input_value("#er_final") == "1" and page.input_value("#er_hour") == "10"
    page.fill("#er_first", "6"); page.fill("#er_final", "2")
    page.uncheck("#er_types input[data-type=deal]")
    page.click("#er_save")
    page.wait_for_function("document.getElementById('er_msg').textContent === 'Saved.'")
    s = ER.get_settings()
    assert s["first_days"] == 6 and s["final_days"] == 2 and s["types"]["deal"] is False and s["types"]["product"] is True


def test_server_validation_message_is_shown(page):
    page.load()
    page.fill("#er_first", "1"); page.fill("#er_final", "3")
    page.click("#er_save")
    page.wait_for_function("document.getElementById('er_msg').className.indexOf('err') >= 0")
    assert "earlier" in page.inner_text("#er_msg")
    assert ER.get_settings()["first_days"] == 4


def test_history_and_failures_render_escaped(page):
    merchant("m<b>1", token="t"); product("m<b>1", title="<img src=x onerror=alert(1)>")
    ER.run_once(datetime(2026, 12, 15, 5, 0), send=Sender([{"ok": False, "error_class": "UNAVAILABLE", "permanent": False}]))
    page.load()
    page.wait_for_function("document.querySelector('#er_hist tr td') && document.querySelector('#er_hist').innerText.indexOf('failed') >= 0")
    assert page.query_selector("#er_hist img") is None and page.query_selector("#er_fail img") is None
    assert "UNAVAILABLE" in page.inner_text("#er_fail")
    assert "m<b>1" in page.inner_text("#er_hist")


def test_viewer_without_edit_sees_read_only(page):
    page._token = "low"
    page._me = '{"role":"Viewer","permissions":{"Notifications":{"view":true}}}'
    page.load()
    assert page.is_hidden("#er_save") and page.is_disabled("#er_first")


def test_no_permission_shows_denied_box(page):
    page._token = "nobody-token"
    page.goto(ORIGIN + "/h")
    page.add_script_tag(content=read("static", "js", "expiry_reminders.js"))
    page.evaluate("ExpiryReminders.open()")
    page.wait_for_function("!document.getElementById('er_denied').hidden")
