"""Browser (headless Chrome) tests of the WhatsApp Campaigns admin enhancements: rename list, Bulk Record Consent, campaign delete.
The real dashboard partial + CSS + JS run in the browser; every API call is forwarded to the real FastAPI app (mongomock database), so
the full chain UI -> API -> consent / campaign data is exercised. Skipped automatically when Playwright or Chrome is not installed.
Run:  python -m pytest test_wa_admin_enhancements_ui.py -q -W ignore"""
import os
import shutil
from datetime import datetime, timedelta

import pytest

pw = pytest.importorskip("playwright.sync_api")
CHROME = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chromium-browser")
if not CHROME:
    pytest.skip("no Chrome/Chromium available", allow_module_level=True)

import services.wa_audience as AU
import services.wa_campaign_manager as M
import services.wa_consent as C
import test_wa_campaign_lifecycle as L
from test_wa_campaign_lifecycle import _env, admin, client, H, mk, ready_campaign, start, stop, meta, sender  # noqa: F401
from test_wa_admin_enhancements import mk_import, Q1, Q2, Q3

D = L._DB
ROOT = os.path.dirname(os.path.abspath(__file__))
ORIGIN = "http://offro.test"


def read(*p):
    return open(os.path.join(ROOT, *p), encoding="utf-8").read()


def harness(perms=None):
    css = read("static", "css", "wa_campaigns.css")
    partial = read("templates", "partials", "wa_campaigns.html")
    perm_js = "" if perms is None else "window._rbacCanDo=function(s,a){return %s.indexOf(a)>=0};window._rbacCanView=function(){return true};" % list(perms)
    return ("<!doctype html><html><head><meta charset='utf-8'><style>%s</style></head><body><script>%s</script>%s</body></html>" % (css, perm_js, partial))


@pytest.fixture
def browser_page(admin):
    with pw.sync_playwright() as p:
        b = p.chromium.launch(executable_path=CHROME, args=["--no-sandbox"], headless=True)
        ctx = b.new_context()
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        calls = []

        def route(r):
            req = r.request
            if req.url == ORIGIN + "/h":
                return r.fulfill(status=200, content_type="text/html", body=harness(page._perms))
            path = req.url[len(ORIGIN):]
            calls.append((req.method, path))
            kw = {"headers": {"Authorization": "Bearer adm"}}
            if req.post_data and "json" in (req.headers.get("content-type") or ""):
                kw["content"] = req.post_data
                kw["headers"]["Content-Type"] = "application/json"
            resp = client.request(req.method, path, **kw)
            r.fulfill(status=resp.status_code, content_type="application/json", body=resp.text)

        page._perms = None
        ctx.route(ORIGIN + "/**", route)
        page.calls, page.errors = calls, errors

        def load(perms=None):
            page._perms = perms
            page.goto(ORIGIN + "/h")
            for f in ("wa_campaigns", "wa_campaigns_audience", "wa_campaigns_templates", "wa_campaigns_editor", "wa_campaigns_admin"):
                page.add_script_tag(content=read("static", "js", f + ".js"))
            page.evaluate("WaCampaigns.open()")
        page.load = load
        yield page
        b.close()
    assert errors == [], errors


def tab(page, name):
    page.click("[data-act='tab'][data-tab='%s']" % name)


def test_rename_a_list_in_the_audience_tab(browser_page):
    page = browser_page
    iid = mk_import([Q1, Q2])
    page.load()
    tab(page, "audience")
    page.wait_for_selector("[data-act='imp-rename']")
    assert "Manual list" in page.inner_text("#wac_imp_rows")
    page.click("[data-act='imp-rename']")
    page.fill("#wac_dlg_input", "December Merchant Contacts")
    page.click("#wac_dlg_yes")
    page.wait_for_function("document.getElementById('wac_imp_rows').innerText.includes('December Merchant Contacts')")
    doc = D[AU.IMPORTS].find_one({"_id": AU.ObjectId(iid)})
    assert doc["name"] == "December Merchant Contacts" and len(doc["recipients"]) == 2
    # empty name cannot be saved
    page.click("[data-act='imp-rename']")
    page.fill("#wac_dlg_input", "   ")
    assert page.is_disabled("#wac_dlg_yes")
    page.click("#wac_dlg_no")
    assert D[AU.IMPORTS].find_one({})["name"] == "December Merchant Contacts"


def test_bulk_consent_flow_end_to_end(browser_page):
    page = browser_page
    mk_import([Q1, Q2, Q3])
    stop(Q3)
    start(Q2)
    page.load()
    tab(page, "consent")
    page.wait_for_function("document.querySelectorAll('#wac_b_list option').length > 1")
    assert "3 contacts" in page.inner_text("#wac_b_list")
    page.select_option("#wac_b_list", index=1)
    page.wait_for_selector("#wac_b_contacts input[type=checkbox]")
    text = page.inner_text("#wac_b_contacts")
    assert "***1111" in text and "***2222" in text and "***3333" in text
    assert Q1 not in page.content() and Q2 not in page.content()
    boxes = page.query_selector_all("#wac_b_contacts input[type=checkbox]")
    assert [b.is_disabled() for b in boxes] == [False, True, True]            # STOP and already-opted-in rows cannot be picked
    assert page.inner_text("#wac_b_n") == "0 selected"
    page.click("[data-act='bk-all']")
    assert page.inner_text("#wac_b_n") == "1 selected"
    page.click("[data-act='bk-none']")
    assert page.inner_text("#wac_b_n") == "0 selected"
    # validation messages
    page.click("#wac_b_go")
    assert "Select at least one contact" in page.inner_text("#wac_b_msg")
    page.click("[data-act='bk-all']")
    page.click("#wac_b_go")
    assert "evidence reference" in page.inner_text("#wac_b_msg")
    assert D[C.EVENTS].count_documents({"event": "admin_opt_in"}) == 0
    page.select_option("#wac_b_src", "signup_form")
    page.fill("#wac_b_ref", "FORM-2026-001")
    page.fill("#wac_b_when", (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M"))
    page.click("#wac_b_go")
    # confirmation dialog: count, list, method, reference, date; confirm disabled until attested
    page.wait_for_selector("#wac_dlg_yes")
    dlg = page.inner_text(".wac-dialog")
    assert "Selected contacts" in dlg and "Sign-up form" in dlg and "FORM-2026-001" in dlg and "Manual list" in dlg
    assert page.is_disabled("#wac_dlg_yes")
    page.click("#wac_dlg_no")
    assert D[C.EVENTS].count_documents({"event": "admin_opt_in"}) == 0          # cancelling records nothing
    page.click("#wac_b_go")
    page.wait_for_selector("#wac_dlg_ck")
    page.check("#wac_dlg_ck")
    page.click("#wac_dlg_yes")
    page.wait_for_selector("#wac_b_result table")
    res = page.inner_text("#wac_b_result")
    assert "Successfully recorded" in res and "Already opted in" in res and "Skipped" in res and "Failed" in res
    assert C.consent_status(Q1) == "opted_in" and C.consent_status(Q3) == "opted_out"
    assert D[C.EVENTS].count_documents({"event": "admin_opt_in"}) == 1


def test_bulk_consent_panel_hidden_without_approve_permission(browser_page):
    page = browser_page
    page.load(perms=("view", "add", "edit", "delete"))
    tab(page, "consent")
    page.wait_for_selector("#wac_pane_consent .wac-panel")
    assert page.query_selector("#wac_b_panel") is None


def test_delete_campaign_from_the_list(browser_page):
    page = browser_page
    cid, _ = ready_campaign()
    keep = mk(name="Keep this one")
    page.load()
    tab(page, "campaigns")
    page.wait_for_selector("[data-act='camp-delete']")
    assert page.locator("[data-act='camp-delete']").count() == 2
    page.click("[data-act='camp-delete'][data-id='%s']" % cid)
    page.wait_for_selector("#wac_dlg_ck")
    dlg = page.inner_text(".wac-dialog")
    assert "permanently deleted" in dlg and "Diwali offer" in dlg
    assert page.is_disabled("#wac_dlg_yes")
    page.click("#wac_dlg_no")
    assert D[M.CAMPAIGNS].count_documents({}) == 2                              # cancel keeps it
    page.click("[data-act='camp-delete'][data-id='%s']" % cid)
    page.check("#wac_dlg_ck")
    page.click("#wac_dlg_yes")
    page.wait_for_function("document.querySelectorAll(\"[data-act='camp-delete']\").length === 1")
    assert D[M.CAMPAIGNS].count_documents({}) == 1 and D[M.RECIPIENTS].count_documents({}) == 0
    assert D[M.CAMPAIGNS].find_one({})["name"] == "Keep this one" and keep


def test_scheduled_campaign_explains_it_must_be_cancelled_first(browser_page):
    page = browser_page
    cid, _ = ready_campaign()
    D[M.CAMPAIGNS].update_one({"_id": M.ObjectId(cid)}, {"$set": {"status": "scheduled"}})
    page.load()
    tab(page, "campaigns")
    page.wait_for_selector("[data-act='camp-delete']")
    page.click("[data-act='camp-delete']")
    page.wait_for_selector(".wac-toast.show")
    assert "must be cancelled" in page.inner_text(".wac-toast")
    assert page.query_selector(".wac-dialog") is None and D[M.CAMPAIGNS].count_documents({}) == 1


def test_delete_button_hidden_without_delete_permission(browser_page):
    page = browser_page
    mk(name="Some draft")
    page.load(perms=("view", "add", "edit", "approve"))
    tab(page, "campaigns")
    page.wait_for_selector("#wac_list .wac-name")
    assert page.query_selector("[data-act='camp-delete']") is None
