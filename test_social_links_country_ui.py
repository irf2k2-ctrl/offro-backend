"""Feature 2 (UI): Social Media page in a headless browser against mocked API responses.
Run:  python -m pytest test_social_links_country_ui.py -q -W ignore"""
import json

from test_dashboard_country_ui import html, open_page, pw  # noqa: F401

COUNTRIES = [{"iso": "IN", "name": "India", "dial": "91", "flag": "🇮🇳", "configured": False},
             {"iso": "SA", "name": "Saudi Arabia", "dial": "966", "flag": "🇸🇦", "configured": True}]
LINKS = {"IN": {"country": "IN", "instagram": "https://ig.com/in", "facebook": "", "youtube": "", "tiktok": "", "website": "", "source": "legacy_india"},
         "SA": {"country": "SA", "instagram": "", "facebook": "https://fb.com/sa", "youtube": "", "tiktok": "https://tiktok.com/@sa", "website": "https://sa.example.com", "source": "country"}}


def handler(state):
    def h(req, path):
        js = lambda o, status=200: {"status": status, "body": json.dumps(o), "content_type": "application/json"}
        if path == "/admin/auth/me":                       # the page's own sidebar profile call: answer it with the test's role
            return js({"full_name": "T", "mobile": "9", "role": state.get("role", "Super Admin"), "permissions": {}})
        if path == "/admin/social/countries":
            return js(COUNTRIES)
        if path.startswith("/admin/social/countries/"):
            iso = path.rsplit("/", 1)[1]
            if req.method == "PUT":
                if state.get("fail"):
                    return js({"detail": {"code": "invalid_url", "message": "Instagram link is not a valid web address.", "field": "instagram"}}, 422)
                return js({"ok": True, **json.loads(req.post_data)})
            if state.get("delay") == iso:
                import time; time.sleep(0.6)
            return js(LINKS[iso])
        if path == "/admin/social/whatsapp":
            return js({"ok": True, "whatsapp": json.loads(req.post_data)["whatsapp"]})
        if path == "/admin/social":
            return js({"whatsapp": "919876543210"})
    return h


def open_social(pg, role="Super Admin"):
    pg.wait_for_function("window._rbacMe && window._rbacMe.role === %s" % json.dumps(role))      # profile loaded by the page itself
    pg.evaluate("document.getElementById('section-social').classList.add('active'); SocialLinks.open()")
    pg.wait_for_function("document.getElementById('sm_instagram').value === 'https://ig.com/in'")


def test_loads_india_with_whatsapp_split_and_switching_country_swaps_links(html):
    with pw.sync_playwright() as p:
        b, pg, calls = open_page(p, html, handler({}))
        open_social(pg)
        assert pg.input_value("#sm_country") == "IN" and pg.input_value("#sm_wa_dial") == "91" and pg.input_value("#sm_whatsapp") == "9876543210"
        assert "Saving stores them for India" in pg.text_content("#sm_source")
        pg.select_option("#sm_country", "SA")
        pg.wait_for_function("document.getElementById('sm_tiktok').value === 'https://tiktok.com/@sa'")
        assert pg.input_value("#sm_instagram") == "" and pg.input_value("#sm_facebook") == "https://fb.com/sa"
        assert "Saudi Arabia" in pg.text_content("#sm_title")
        b.close()


def test_save_sends_only_selected_country_and_unchanged_whatsapp_is_not_resent(html):
    with pw.sync_playwright() as p:
        b, pg, calls = open_page(p, html, handler({}))
        open_social(pg)
        pg.select_option("#sm_country", "SA")
        pg.wait_for_function("document.getElementById('sm_tiktok').value !== ''")
        pg.fill("#sm_youtube", "https://yt.com/sa"); pg.click("#sm_save")
        pg.wait_for_function("document.getElementById('sm_msg').textContent === 'Saved.'")
        put = next(c for c in calls if c[0] == "PUT" and c[1] == "/admin/social/countries/SA")
        assert json.loads(put[2]) == {"instagram": "", "facebook": "https://fb.com/sa", "youtube": "https://yt.com/sa", "tiktok": "https://tiktok.com/@sa", "website": "https://sa.example.com"}
        assert not any(c[1] == "/admin/social/whatsapp" for c in calls)
        b.close()


def test_super_admin_whatsapp_change_is_saved_globally(html):
    with pw.sync_playwright() as p:
        b, pg, calls = open_page(p, html, handler({}))
        open_social(pg)
        pg.select_option("#sm_wa_dial", "966"); pg.fill("#sm_whatsapp", "50 123 4567x"); pg.click("#sm_save")
        pg.wait_for_function("document.getElementById('sm_msg').textContent === 'Saved.'")
        w = next(c for c in calls if c[1] == "/admin/social/whatsapp")
        assert json.loads(w[2]) == {"whatsapp": "966501234567"}
        b.close()


def test_non_super_admin_sees_whatsapp_read_only(html):
    with pw.sync_playwright() as p:
        b, pg, calls = open_page(p, html, handler({"role": "Manager"}))
        open_social(pg, role="Manager")
        assert pg.is_disabled("#sm_whatsapp") and pg.is_disabled("#sm_wa_dial") and "Only a Super Admin" in pg.text_content("#sm_wa_note")
        pg.fill("#sm_instagram", "https://ig.com/x"); pg.click("#sm_save")
        pg.wait_for_function("document.getElementById('sm_msg').textContent === 'Saved.'")
        assert not any(c[1] == "/admin/social/whatsapp" for c in calls)
        b.close()


def test_server_error_is_shown_and_save_is_reenabled(html):
    with pw.sync_playwright() as p:
        b, pg, calls = open_page(p, html, handler({"fail": True}))
        open_social(pg)
        pg.click("#sm_save")
        pg.wait_for_function("document.getElementById('sm_msg').textContent.includes('not a valid web address')")
        assert not pg.is_disabled("#sm_save")
        b.close()


def test_slow_earlier_country_response_never_overwrites_the_newer_one(html):
    with pw.sync_playwright() as p:
        b, pg, calls = open_page(p, html, handler({"delay": "IN"}))
        pg.wait_for_function("window._rbacMe && window._rbacMe.role === 'Super Admin'")
        pg.evaluate("document.getElementById('section-social').classList.add('active'); SocialLinks.open()")
        pg.wait_for_function("document.querySelectorAll('#sm_country option').length === 2")
        pg.select_option("#sm_country", "SA")
        pg.wait_for_function("document.getElementById('sm_tiktok').value === 'https://tiktok.com/@sa'")
        pg.wait_for_timeout(900)
        assert pg.input_value("#sm_instagram") == "" and pg.input_value("#sm_facebook") == "https://fb.com/sa"
        b.close()
