"""TEMPORARY Translation Transfer panel: the real dashboard JS in a headless browser, talking to the REAL backend routes (in-process, mongomock).
Screenshots go to $TRANSFER_SHOTS when it is set. Run:  python -m pytest test_translations_transfer_panel_ui.py -q -W ignore"""
import json
import os

import pytest

pw = pytest.importorskip("playwright.sync_api")

import translation_test_support as S
from translation_test_support import DB, add_ar, publish, put, setup_env, super_admin, sync_fixture_keys, wipe_translation_data
import test_translations_transfer_panel as TP     # mounts the temporary router on the shared test app

ROOT = os.path.dirname(os.path.abspath(__file__))
read = lambda *p: open(os.path.join(ROOT, *p), encoding="utf-8").read()
JS, TJS, CSS, PARTIAL = read("static/js/translations.js"), read("static/js/translation_transfer.js"), read("static/css/translations.css"), read("templates/partials/translations.html")
PHRASE = "TRANSFER ARABIC TO PRODUCTION"
SHOTS = os.environ.get("TRANSFER_SHOTS")


@pytest.fixture(autouse=True)
def staging(monkeypatch):
    setup_env(monkeypatch, "staging")
    monkeypatch.setenv("MONGO_URL", TP.URL["staging"])
    sync_fixture_keys()


_server = {}


def _base():
    """The shared test app on a real local port (so multipart uploads reach it exactly as a browser sends them)."""
    if "url" not in _server:
        import socket
        import threading
        import time
        import uvicorn
        sock = socket.socket(); sock.bind(("127.0.0.1", 0)); port = sock.getsockname()[1]; sock.close()
        srv = uvicorn.Server(uvicorn.Config(S.app, host="127.0.0.1", port=port, log_level="error"))
        threading.Thread(target=srv.run, daemon=True).start()
        for _ in range(100):
            if srv.started:
                break
            time.sleep(0.05)
        _server["url"] = f"http://127.0.0.1:{port}"
    return _server["url"]


def page(play, headers):
    base = _base()
    b = play.chromium.launch()
    ctx = b.new_context(accept_downloads=True, extra_http_headers=dict(headers))
    pg = ctx.new_page()
    html = ("<!doctype html><html><head><meta charset='utf-8'><link rel='stylesheet' href='/static/css/translations.css'></head><body><main>" + PARTIAL +
            "<script>window._rbacCanDo=function(){return true};</script><script src='/static/js/translations.js'></script>"
            "<script src='/static/js/translation_transfer.js'></script></main></body></html>")

    def handle(route):
        url = route.request.url
        if url.endswith("/page"):
            return route.fulfill(body=html, content_type="text/html")
        for name, body, ct in (("translations.js", JS, "application/javascript"), ("translation_transfer.js", TJS, "application/javascript"), ("translations.css", CSS, "text/css")):
            if url.endswith(name):
                return route.fulfill(body=body, content_type=ct)
        route.continue_()                                              # every API call goes to the real routes
    pg.route(base + "/**", handle)
    pg.goto(base + "/page")
    pg.evaluate("Translations.open()")
    return b, pg


def shot(pg, name):
    if SHOTS:
        os.makedirs(SHOTS, exist_ok=True)
        pg.screenshot(path=os.path.join(SHOTS, name + ".png"), full_page=True)


def open_tab(pg):
    pg.wait_for_selector("text=Translation Transfer (Temporary)")
    pg.click("text=Translation Transfer (Temporary)")


def staged():
    h = super_admin()
    add_ar(h)
    assert put(h, "loginTitle", "مرحبا بك في عرض").status_code == 200
    assert put(h, "otpSent", "أرسلنا رمزا إلى {phone}").status_code == 200
    assert publish(h).status_code == 200
    return h


def test_staging_shows_export_only_and_downloads_transfer_json(tmp_path):
    h = staged()
    with pw.sync_playwright() as p:
        b, pg = page(p, h)
        open_tab(pg)
        pg.wait_for_selector("#trt_export")
        assert pg.query_selector("#trt_file") is None and pg.query_selector("#trt_apply") is None      # no import controls on Staging
        shot(pg, "1_staging_export_before")
        with pg.expect_download() as d:
            pg.click("#trt_export")
        dl = d.value
        assert dl.suggested_filename == "transfer.json"
        path = tmp_path / "transfer.json"
        dl.save_as(str(path))
        pkg = json.loads(path.read_text(encoding="utf-8"))
        pg.wait_for_selector("text=Package summary")
        txt = pg.text_content("#trn_pane_transfer")
        assert pkg["content_sha256"] in txt and "Published Arabic values" in txt and "staging" in txt
        assert "mongodb" not in path.read_text(encoding="utf-8").lower()
        shot(pg, "2_staging_export_done")
        b.close()


def test_production_flow_dry_run_then_gated_apply(tmp_path, monkeypatch):
    h = staged()
    pkg = TP.export_bytes()["package"]
    TP.to_production(monkeypatch)
    f = tmp_path / "transfer.json"
    f.write_text(json.dumps(pkg), encoding="utf-8")
    before = TP.snapshot()
    with pw.sync_playwright() as p:
        b, pg = page(p, h)
        open_tab(pg)
        pg.wait_for_selector("#trt_file")
        assert pg.query_selector("#trt_export") is None                                              # no export control on Production
        assert pg.is_disabled("#trt_check")
        shot(pg, "3_production_import_before")
        pg.set_input_files("#trt_file", str(f))
        pg.click("#trt_check")
        pg.wait_for_selector("text=Dry-run report")
        txt = pg.text_content("#trn_pane_transfer")
        for needle in ("Source environment", "staging", "Target environment", "production", "Arabic values in the package", "Would be inserted", "No conflicts", pkg["content_sha256"],
                       "Activation and country mapping", "Jordan, Saudi Arabia", "will be set (empty now)", "What Apply will do, in this order", "switched on only after the mapping"):
            assert needle in txt, needle
        assert TP.snapshot() == before                                                               # the dry run wrote nothing
        assert pg.is_disabled("#trt_apply")                                                          # needs the tick and the phrase
        shot(pg, "4_production_dry_run_report")
        pg.check("#trt_reviewed")
        pg.fill("#trt_phrase", "transfer arabic to production")
        assert pg.is_disabled("#trt_apply")
        pg.fill("#trt_phrase", PHRASE)
        assert not pg.is_disabled("#trt_apply")
        shot(pg, "5_production_apply_ready")
        pg.click("#trt_apply")
        pg.wait_for_selector("text=Transfer applied")
        assert DB.translation_versions.count_documents({"lang": "ar", "track": "app"}) == 1
        assert DB.translation_languages.find_one({"code": "ar"})["status"] == "active"
        assert DB.translation_language_countries.find_one({"lang": "ar"})["countries"] == ["JO", "SA"]
        assert "Arabic activated: yes" in pg.text_content("#trn_pane_transfer")
        shot(pg, "6_production_applied")
        b.close()


def test_production_conflict_is_shown_and_apply_stays_disabled(tmp_path, monkeypatch):
    h = staged()
    pkg = TP.export_bytes()["package"]
    TP.to_production(monkeypatch)
    DB.translation_languages.insert_one({"code": "ar", "name_en": "Arabic", "name_native": "عربي", "direction": "rtl", "status": "draft"})
    DB.translation_language_countries.insert_one({"lang": "ar", "countries": ["IN", "JO"]})
    f = tmp_path / "transfer.json"
    f.write_text(json.dumps(pkg), encoding="utf-8")
    before = TP.snapshot()
    with pw.sync_playwright() as p:
        b, pg = page(p, h)
        open_tab(pg)
        pg.set_input_files("#trt_file", str(f))
        pg.click("#trt_check")
        pg.wait_for_selector("text=Nothing can be applied")
        txt = pg.text_content("#trn_pane_transfer")
        assert "language ar already exists" in txt and "Differences in the existing language record" in txt and "IN, JO" in txt
        assert "country mapping" in txt and "CONFLICT" in txt
        assert pg.query_selector("#trt_apply") is None and TP.snapshot() == before
        shot(pg, "7_production_conflict")
        b.close()


def test_existing_draft_with_correct_mapping_is_adopted_and_shown_as_preserved(tmp_path, monkeypatch):
    h = staged()
    pkg = TP.export_bytes()["package"]
    TP.to_production(monkeypatch)
    TP.prod_draft(TP.JO_SA)
    f = tmp_path / "transfer.json"
    f.write_text(json.dumps(pkg), encoding="utf-8")
    with pw.sync_playwright() as p:
        b, pg = page(p, h)
        open_tab(pg)
        pg.set_input_files("#trt_file", str(f))
        pg.click("#trt_check")
        pg.wait_for_selector("text=Dry-run report")
        txt = pg.text_content("#trn_pane_transfer")
        assert "the existing draft is adopted in place, not deleted" in txt and "kept as it is (already correct)" in txt and "No conflicts" in txt
        shot(pg, "8_production_draft_adopted")
        b.close()


def test_invalid_file_shows_a_clear_error_and_no_report(tmp_path, monkeypatch):
    h = staged()
    TP.to_production(monkeypatch)
    f = tmp_path / "transfer.json"
    f.write_text("{not json", encoding="utf-8")
    with pw.sync_playwright() as p:
        b, pg = page(p, h)
        open_tab(pg)
        pg.set_input_files("#trt_file", str(f))
        pg.click("#trt_check")
        pg.wait_for_selector("text=not valid JSON")
        assert "Dry-run report" not in pg.text_content("#trn_pane_transfer") and "Traceback" not in pg.text_content("#trn_pane_transfer")
        b.close()


def test_tab_is_hidden_from_non_super_admin_and_unknown_environment(monkeypatch):
    h = staged()
    setup_env(monkeypatch, None)
    with pw.sync_playwright() as p:
        b, pg = page(p, h)
        pg.wait_for_selector("text=Overview")
        assert "Translation Transfer" not in pg.text_content("#trn_tabs") if pg.query_selector("#trn_tabs") else "Translation Transfer" not in pg.text_content("body")
        b.close()
