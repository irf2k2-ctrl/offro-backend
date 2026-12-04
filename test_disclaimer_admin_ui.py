"""Feature 1 (UI): the Disclaimer tab in a headless browser against mocked API responses.
Run:  python -m pytest test_disclaimer_admin_ui.py -q -W ignore"""
import json

import pytest

from test_dashboard_country_ui import html, open_page, pw  # noqa: F401  (fixture + helpers of the sibling UI test)

LANGS = {"languages": [{"code": "ar", "name_en": "Arabic", "name_native": "العربية", "status": "active"},
                       {"code": "xx", "name_en": "Off", "name_native": "Off", "status": "disabled"}]}


def make_handler(state):
    def h(req, path):
        js = lambda o, status=200: {"status": status, "body": json.dumps(o), "content_type": "application/json"}
        if path == "/admin/translations/languages":
            return js(LANGS)
        if path.startswith("/legal/disclaimer"):
            return js({"content": state["en"]}) if state["en"] else js({"detail": "not_available"}, 404)
        if path.startswith("/admin/translations/documents/disclaimer?lang=ar"):
            return js({"english": state["en"], "value": state.get("ar"), "status": "modified", "max_length": 20000})
        if path.startswith("/admin/translations/documents") and req.method in ("POST", "PUT"):
            return js({"slug": "disclaimer"})
        if path.startswith("/admin/translations/strings/ar/doc_disclaimer"):
            return js({"status": "modified"})
        if path == "/admin/translations/publish":
            return js({"version": 1})
    return h


def test_english_first_save_creates_then_update_and_languages_are_listed(html):
    state = {"en": ""}
    with pw.sync_playwright() as p:
        b, pg, calls = open_page(p, html, make_handler(state))
        pg.evaluate("document.getElementById('section-disclaimer').classList.add('active'); DisclaimerAdmin.open()")
        pg.wait_for_function("document.querySelectorAll('#dsc_lang option').length === 2")
        assert pg.eval_on_selector_all("#dsc_lang option", "e => e.map(x => x.value)") == ["en", "ar"]      # disabled language not offered
        assert pg.is_hidden("#dsc_publish") and pg.text_content("#dsc_save") == "Save Disclaimer"
        pg.fill("#dsc_text", "English disclaimer text")
        pg.click("#dsc_save")
        pg.wait_for_function("document.getElementById('dsc_msg').textContent.startsWith('Saved')")
        post = next(c for c in calls if c[0] == "POST" and c[1] == "/admin/translations/documents")
        assert json.loads(post[2]) == {"slug": "disclaimer", "title": "Disclaimer", "content": "English disclaimer text", "audience": "customer"}
        pg.fill("#dsc_text", "English disclaimer text 2"); pg.click("#dsc_save")
        pg.wait_for_function("document.getElementById('dsc_msg').textContent.startsWith('Saved')")
        assert any(c[0] == "PUT" and c[1] == "/admin/translations/documents/disclaimer/english" for c in calls)
        b.close()


def test_language_switch_saves_draft_and_publishes_only_that_language(html):
    state = {"en": "Source English", "ar": "مسودة"}
    with pw.sync_playwright() as p:
        b, pg, calls = open_page(p, html, make_handler(state))
        pg.evaluate("document.getElementById('section-disclaimer').classList.add('active'); DisclaimerAdmin.open()")
        pg.wait_for_function("document.getElementById('dsc_text').value === 'Source English'")
        pg.select_option("#dsc_lang", "ar")
        pg.wait_for_function("document.getElementById('dsc_text').value === 'مسودة'")
        assert pg.text_content("#dsc_ref") == "Source English" and pg.is_visible("#dsc_publish") and pg.text_content("#dsc_save") == "Save Translation"
        pg.fill("#dsc_text", "نص جديد"); pg.click("#dsc_save")
        pg.wait_for_function("document.getElementById('dsc_msg').textContent.includes('draft')")
        put = next(c for c in calls if c[0] == "PUT" and c[1] == "/admin/translations/strings/ar/doc_disclaimer")
        assert json.loads(put[2]) == {"value": "نص جديد"}
        pg.once("dialog", lambda d: d.accept())
        pg.click("#dsc_publish")
        pg.wait_for_function("document.getElementById('dsc_msg').textContent.startsWith('Published')")
        pub = next(c for c in calls if c[1] == "/admin/translations/publish")
        assert json.loads(pub[2]) == {"lang": "ar", "track": "documents", "note": "Disclaimer"}
        assert not any(c[0] == "PUT" and c[1].endswith("/english") for c in calls)                       # English never touched
        b.close()


def test_a_refused_save_shows_a_clear_message(html):
    def h(req, path):
        base = make_handler({"en": "x"})(req, path)
        if req.method == "PUT" and path.endswith("/english"):
            return {"status": 403, "body": json.dumps({"detail": {"code": "forbidden"}}), "content_type": "application/json"}
        return base
    with pw.sync_playwright() as p:
        b, pg, calls = open_page(p, html, h)
        pg.evaluate("document.getElementById('section-disclaimer').classList.add('active'); DisclaimerAdmin.open()")
        pg.wait_for_function("document.getElementById('dsc_text').value === 'x'")
        pg.click("#dsc_save")
        pg.wait_for_function("document.getElementById('dsc_msg').textContent.includes('Super Admin')")
        b.close()
