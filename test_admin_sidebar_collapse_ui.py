"""Admin Dashboard collapsible sidebar - the real dashboard page in a headless browser (API mocked).
Run:  python -m pytest test_admin_sidebar_collapse_ui.py -q -W ignore"""
import os

import pytest

pw = pytest.importorskip("playwright.sync_api")

SECTIONS = ["overview", "accounts", "stores", "default_images", "translations", "wa_campaigns", "pricing_plans"]


@pytest.fixture(scope="module")
def html():
    # imported lazily (not at collection time): that module imports `server` and binds the shared test database, which must not happen before
    # the alphabetically later test modules have been collected.
    from test_default_images_country_ui import dashboard
    return dashboard()


def open_dash(play, html, width=1280, height=900, collapsed=None):
    b = play.chromium.launch()
    ctx = b.new_context(viewport={"width": width, "height": height})
    pg = ctx.new_page()

    def route(rt):
        url = rt.request.url
        if url == "http://t.test/dash":
            return rt.fulfill(body=html, content_type="text/html")
        if url.startswith("http://t.test/static/"):
            path = url.split("http://t.test", 1)[1].split("?")[0]
            try:
                body = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), path.lstrip("/")), "rb").read()
            except OSError:
                return rt.fulfill(status=404, body="")
            return rt.fulfill(body=body, content_type="text/css" if path.endswith(".css") else "application/javascript")
        if url.startswith("http://t.test/"):
            return rt.fulfill(status=200, body="[]", content_type="application/json")
        return rt.abort()
    pg.route("**/*", route)
    if collapsed is not None:        # pre-set the saved preference, as an earlier visit would have
        pg.add_init_script("try{localStorage.setItem('offro_admin_sidebar','%s')}catch(e){}" % ("collapsed" if collapsed else "expanded"))
    pg.goto("http://t.test/dash")
    return b, pg


def w(pg, sel):
    return pg.evaluate("s=>document.querySelector(s).getBoundingClientRect().width", sel)


def settle(pg):
    pg.wait_for_timeout(450)       # width animation is .22s


def no_h_overflow(pg):
    return pg.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")


def test_there_is_one_sidebar_one_toggle_and_it_starts_expanded(html):
    with pw.sync_playwright() as p:
        b, pg = open_dash(p, html)
        assert pg.locator(".sidebar").count() == 1 and pg.locator("#sidebar_collapse_btn").count() == 1
        assert pg.is_visible("#sidebar_collapse_btn")
        assert w(pg, ".sidebar") == 230 and pg.evaluate("parseFloat(getComputedStyle(document.querySelector('.main')).marginLeft)") == 230
        assert pg.get_attribute("#sidebar_collapse_btn", "aria-expanded") == "true"
        assert pg.evaluate("getComputedStyle(document.querySelector('.sidebar-logo')).display") != "none"
        b.close()


def test_collapse_gives_the_width_to_the_content_and_expand_restores_everything(html):
    with pw.sync_playwright() as p:
        b, pg = open_dash(p, html)
        main_w = w(pg, ".main")
        pg.click("#sidebar_collapse_btn"); settle(pg)
        assert w(pg, ".sidebar") == 68
        assert pg.evaluate("parseFloat(getComputedStyle(document.querySelector('.main')).marginLeft)") == 68
        assert w(pg, ".main") == main_w + (230 - 68)                        # the working area grew by exactly the freed width
        assert pg.get_attribute("#sidebar_collapse_btn", "aria-expanded") == "false"
        assert pg.get_attribute("#sidebar_collapse_btn", "title") == "Expand sidebar"
        assert pg.evaluate("getComputedStyle(document.querySelector('.sidebar-logo')).display") == "none"
        assert pg.evaluate("document.querySelector('.sidebar a[onclick*=\"accounts\"]').parentElement.closest('.nav-group-body') !== null")
        # icon-only: link text is not rendered, names are tooltips; group headings are replaced by dividers; every group's links are reachable
        assert pg.evaluate("getComputedStyle(document.querySelector('.sidebar a[onclick*=\"accounts\"]')).fontSize") == "0px"
        assert pg.get_attribute(".sidebar a[onclick*='accounts']", "title") == "Accounts"
        assert pg.evaluate("getComputedStyle(document.querySelector('.nav-group-head')).display") == "none"
        assert pg.evaluate("getComputedStyle(document.querySelector('.nav-group[data-group=finance] .nav-group-body')).visibility") == "visible"
        assert pg.evaluate("document.querySelector('.sidebar').scrollWidth <= document.querySelector('.sidebar').clientWidth")
        pg.click("#sidebar_collapse_btn"); settle(pg)
        assert w(pg, ".sidebar") == 230 and w(pg, ".main") == main_w
        assert pg.evaluate("getComputedStyle(document.querySelector('.sidebar a[onclick*=\"accounts\"]')).fontSize") == "12.5px"
        assert pg.get_attribute(".sidebar a[onclick*='accounts']", "title") is None
        assert pg.get_attribute("#sidebar_collapse_btn", "title") == "Collapse sidebar"
        b.close()


def test_the_arrow_points_the_other_way_when_collapsed(html):
    with pw.sync_playwright() as p:
        b, pg = open_dash(p, html)
        t = "getComputedStyle(document.querySelector('#sidebar_collapse_btn i')).transform"
        assert pg.evaluate(t) in ("none", "matrix(1, 0, 0, 1, 0, 0)")
        pg.click("#sidebar_collapse_btn"); settle(pg)
        assert pg.evaluate(t).startswith("matrix(-1,") and pg.evaluate(t).endswith("-1, 0, 0)")      # rotated 180 degrees
        b.close()


def test_preference_is_saved_and_applied_before_first_paint_after_reload(html):
    with pw.sync_playwright() as p:
        b, pg = open_dash(p, html)
        pg.click("#sidebar_collapse_btn"); settle(pg)
        assert pg.evaluate("localStorage.getItem('offro_admin_sidebar')") == "collapsed"
        pg.reload()
        assert pg.evaluate("document.documentElement.classList.contains('sb-collapsed')")
        assert w(pg, ".sidebar") == 68 and pg.get_attribute("#sidebar_collapse_btn", "aria-expanded") == "false"
        assert pg.get_attribute(".sidebar a[onclick*='accounts']", "title") == "Accounts"
        pg.click("#sidebar_collapse_btn"); settle(pg)
        assert pg.evaluate("localStorage.getItem('offro_admin_sidebar')") == "expanded"
        pg.reload()
        assert w(pg, ".sidebar") == 230
        b.close()


def test_a_broken_localstorage_never_breaks_the_page(html):
    with pw.sync_playwright() as p:
        b, pg = open_dash(p, html)
        pg.evaluate("(()=>{ Storage.prototype.setItem = function(){ throw new Error('blocked') }; return 1; })()")
        pg.click("#sidebar_collapse_btn"); settle(pg)
        assert w(pg, ".sidebar") == 68            # still works for this visit
        b.close()


def test_navigation_works_after_collapsing_and_every_page_follows_the_new_width(html):
    with pw.sync_playwright() as p:
        b, pg = open_dash(p, html, collapsed=True)
        assert w(pg, ".sidebar") == 68
        pg.evaluate("document.body.classList.add('rbac-ready')")
        for name in SECTIONS:
            link = pg.locator(".sidebar a[onclick*=\"showSection('%s'\"]" % name)
            if link.count():
                link.first.dispatch_event("click")                           # the real onclick handler, as a click on the icon would run
            else:
                pg.evaluate("showSection('%s', null)" % name)
            pg.wait_for_selector("#section-%s" % name, state="visible")
            assert pg.evaluate("document.querySelector('.sidebar a.active') === null || document.querySelector('.sidebar a.active').getAttribute('onclick').includes(\"'%s'\")" % name)
            assert pg.evaluate("parseFloat(getComputedStyle(document.querySelector('.main')).marginLeft)") == 68, name
            assert no_h_overflow(pg), "horizontal overflow on %s (collapsed)" % name
        # expanded again: same pages, no overflow
        pg.click("#sidebar_collapse_btn"); settle(pg)
        for name in SECTIONS:
            pg.evaluate("showSection('%s', null)" % name)
            assert no_h_overflow(pg), "horizontal overflow on %s (expanded)" % name
        b.close()


def test_live_chat_full_height_page_follows_the_sidebar_width(html):
    with pw.sync_playwright() as p:
        b, pg = open_dash(p, html)
        pg.evaluate("showSection('wa_chat', null)"); pg.wait_for_selector("#section-wa_chat", state="visible")
        left = "document.querySelector('#section-wa_chat').getBoundingClientRect().left"
        assert pg.evaluate(left) == 230
        pg.click("#sidebar_collapse_btn"); settle(pg)
        assert pg.evaluate(left) == 68
        b.close()


def test_whatsapp_campaigns_page_with_its_own_frame_follows_the_sidebar_width_too(html):
    with pw.sync_playwright() as p:
        b, pg = open_dash(p, html)
        pg.evaluate("showSection('wa_campaigns', null)"); pg.wait_for_selector("#section-wa_campaigns", state="visible")
        left = "document.querySelector('#section-wa_campaigns').getBoundingClientRect().left"
        assert pg.evaluate(left) == 230
        pg.click("#sidebar_collapse_btn"); settle(pg)
        assert pg.evaluate(left) == 68 and no_h_overflow(pg)
        b.close()


def test_other_widths_desktop_and_tablet_have_no_horizontal_overflow(html):
    with pw.sync_playwright() as p:
        for width in (1920, 1366, 1024, 800):
            b, pg = open_dash(p, html, width=width, collapsed=True)
            for name in ("overview", "accounts", "default_images"):
                pg.evaluate("showSection('%s', null)" % name)
                assert no_h_overflow(pg), (width, name)
            b.close()


def test_phone_drawer_opens_over_the_page_closes_and_never_collapses(html):
    with pw.sync_playwright() as p:
        b, pg = open_dash(p, html, width=390, height=800, collapsed=True)         # a saved "collapsed" must not shrink the phone drawer
        assert not pg.is_visible("#sidebar_collapse_btn")
        assert pg.evaluate("parseFloat(getComputedStyle(document.querySelector('.main')).marginLeft)") == 0
        assert pg.evaluate("document.querySelector('.sidebar').getBoundingClientRect().right") <= 0          # closed: off screen, not blocking
        assert no_h_overflow(pg)
        pg.click(".menu-toggle"); settle(pg)
        r = pg.evaluate("(()=>{const r=document.querySelector('.sidebar').getBoundingClientRect();return [r.left,r.width]})()")
        assert r == [0, 230]
        assert pg.evaluate("getComputedStyle(document.querySelector('.sidebar a[onclick*=\"accounts\"]')).fontSize") == "12.5px"      # full menu with names
        assert pg.is_visible("#sidebar_backdrop")
        pg.mouse.click(350, 400)                                                  # tap outside the drawer = backdrop
        settle(pg)
        assert pg.evaluate("document.querySelector('.sidebar').getBoundingClientRect().right") <= 0 and not pg.is_visible("#sidebar_backdrop")
        pg.click(".menu-toggle"); settle(pg)
        pg.click(".sidebar-close-btn"); settle(pg)                                # existing X still works
        assert pg.evaluate("document.querySelector('.sidebar').getBoundingClientRect().right") <= 0
        pg.click(".menu-toggle"); settle(pg)
        pg.evaluate("showSection('overview', null)"); settle(pg)                  # choosing a page closes the drawer (existing behaviour)
        assert pg.evaluate("document.querySelector('.sidebar').getBoundingClientRect().right") <= 0 and not pg.evaluate("document.body.classList.contains('sb-open')")
        # (Accounts and some other pages already overflow on a 390 px phone, e.g. a 446 px wide filter row on a 390 px phone with or without this feature - not part of this change)
        assert no_h_overflow(pg)
        b.close()


def test_resizing_between_phone_and_desktop_keeps_the_saved_preference(html):
    with pw.sync_playwright() as p:
        b, pg = open_dash(p, html, width=1280, collapsed=True)
        assert w(pg, ".sidebar") == 68
        pg.set_viewport_size({"width": 390, "height": 800}); settle(pg)
        assert pg.evaluate("document.querySelector('.sidebar').getBoundingClientRect().right") <= 0
        pg.set_viewport_size({"width": 1280, "height": 900}); settle(pg)
        assert w(pg, ".sidebar") == 68
        b.close()
