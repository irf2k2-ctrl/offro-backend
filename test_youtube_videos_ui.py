"""Default Merchant Banner dashboard: Cloudinary / YouTube source selector, YouTube preview (thumbnail, title, verified channel, duration), unified list,
production approval tick - the real dashboard page and JS in a headless browser against mocked API responses.
Run:  python -m pytest test_youtube_videos_ui.py -q -W ignore"""
import json

import pytest

from test_default_images_country_ui import COUNTRIES, U, dashboard, open_page, pw  # noqa: F401  (fixtures/helpers shared with the Default Images UI tests)

YT_URL = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
VIDEO = {"video_id": "dQw4w9WgXcQ", "url": YT_URL, "title": "Diwali <b>promo</b>", "thumbnail_url": "https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg",
         "channel_name": "OffrO", "channel_verified_by": "id", "duration_seconds": 95, "availability": "ok", "environment": "staging", "needs_recheck": False}
PREVIEW = {**VIDEO, "duplicate": False, "environment_problem": "", "approval_required": False, "warnings": [], "description": ""}
CFG = {"max_seconds": 180, "max_mb": 200, "mb_enforced": False, "environment": "staging", "verified_by": "id"}


def payload(extra_video=True, explore=""):
    items = {c: [] for c in ["store", "product", "offer", "city", "merchant_banner"]}
    items["merchant_banner"] = [{"url": U("img"), "countries": []}, {"url": U("vid") + ".mp4", "countries": ["SA"]}]
    if extra_video:
        items["merchant_banner"].append({"url": YT_URL, "countries": ["JO"], "source": "youtube", "video": VIDEO})
    d = {c: [i["url"] for i in items[c]] for c in items}
    d.update({"items": items, "filter": "all", "countries": COUNTRIES, "merchant_banner_explore_url": explore, "no_service_url": "", "no_service_title": "",
              "no_service_message": "", "no_service_variants": []})
    return d


def handler_factory(cfg=CFG, preview=PREVIEW, add_status=200, state=None):
    state = state if state is not None else {}

    def handler(req, path):
        if path.startswith("/admin/default-images/merchant-banner/youtube/config"):
            return {"body": json.dumps(cfg), "content_type": "application/json"}
        if path.endswith("/youtube/validate"):
            if isinstance(preview, dict) and preview.get("_error"):
                return {"status": 400, "body": json.dumps({"detail": {"code": "x", "message": preview["_error"]}}), "content_type": "application/json"}
            return {"body": json.dumps(preview), "content_type": "application/json"}
        if path.endswith("/merchant-banner/youtube") and req.method == "POST":
            return {"status": add_status, "body": json.dumps({"ok": True} if add_status == 200 else {"detail": {"code": "duplicate", "message": "Already in the list"}}),
                    "content_type": "application/json"}
        if path.startswith("/admin/default-images") and req.method == "GET":
            return {"body": json.dumps(payload(explore=state.get("explore", ""))), "content_type": "application/json"}
        return None
    return handler


@pytest.fixture
def html():
    return dashboard()


def test_one_unified_section_with_a_source_selector_and_no_duplicate_controls(html):
    with pw.sync_playwright() as p:
        b, pg, calls = open_page(p, html, handler_factory())
        assert pg.locator("#di_merchant_banner_countries").count() == 1 and pg.locator("#di_mb_youtube_row").count() == 1
        assert pg.locator("text=YouTube videos").count() == 0
        # Cloudinary is the default and exactly as before
        assert pg.is_visible("#di_mb_cloud_row") and not pg.is_visible("#di_mb_youtube_row")
        for sel in ("#di_merchant_banner_url_new", "#di_merchant_banner_file_new", "#di_merchant_banner_upload_btn"):
            assert pg.is_visible(sel)
        pg.check("input[name=di_mb_source][value=youtube]")
        assert pg.is_visible("#di_mb_youtube_row") and not pg.is_visible("#di_mb_cloud_row")
        pg.check("input[name=di_mb_source][value=cloudinary]")
        assert pg.is_visible("#di_mb_cloud_row") and not pg.is_visible("#di_mb_youtube_row")
        b.close()


def test_listing_shows_cloudinary_and_youtube_together_with_shared_controls(html):
    with pw.sync_playwright() as p:
        b, pg, calls = open_page(p, html, handler_factory())
        pg.wait_for_function("document.querySelectorAll('#di_merchant_banner_body tr').length === 3")
        rows = pg.locator("#di_merchant_banner_body tr")
        assert "3 Media" in pg.inner_text("#di_merchant_banner_count")
        yt = rows.nth(2)
        txt = yt.inner_text()
        assert "YOUTUBE" in txt and "OffrO" in txt and "1:35" in txt and "Playable" in txt and "STAGING" in txt and "verified" in txt
        assert "<b>" not in yt.inner_html().replace("&lt;b&gt;", "")                         # title is escaped, never HTML
        for i in range(3):                                                                  # same Explore / Edit / Delete on every row
            r = rows.nth(i)
            assert r.locator("input[type=checkbox]").count() == 1 and r.locator("button:has-text('Edit')").count() == 1 and r.locator(".fa-trash-alt").count() == 1
        assert yt.locator("img").get_attribute("src").startswith("https://i.ytimg.com/")
        assert "Jordan" in yt.inner_text() and rows.nth(1).locator("video").count() == 1 and rows.nth(0).locator("img").count() == 1
        b.close()


def test_check_shows_thumbnail_title_verified_channel_and_duration_then_add_posts_countries(html):
    with pw.sync_playwright() as p:
        b, pg, calls = open_page(p, html, handler_factory())
        pg.check("input[name=di_mb_source][value=youtube]")
        assert pg.is_disabled("#di_mb_yt_add_btn")
        pg.fill("#di_mb_yt_url", "https://youtu.be/dQw4w9WgXcQ")
        pg.click("#di_mb_yt_check_btn")
        pg.wait_for_selector("#di_mb_yt_preview img", state="attached")
        t = pg.inner_text("#di_mb_yt_preview")
        assert "OffrO" in t and "verified by channel ID" in t and "1:35" in t and "Diwali" in t and "[STAGING]" not in t
        assert pg.locator("#di_mb_yt_preview img").get_attribute("src").startswith("https://i.ytimg.com/")
        assert not pg.is_disabled("#di_mb_yt_add_btn") and not pg.is_visible("#di_mb_yt_approve_wrap")
        pg.check("#di_merchant_banner_countries input[value=SA]")                           # the SAME country boxes as Cloudinary
        pg.click("#di_mb_yt_add_btn")
        pg.wait_for_function("document.getElementById('di_mb_yt_status').textContent.includes('added')")
        post = [c for c in calls if c[0] == "POST" and c[1].endswith("/merchant-banner/youtube")]
        assert len(post) == 1 and json.loads(post[0][2]) == {"url": YT_URL, "countries": ["SA"], "approved_for_production": False}
        b.close()


def test_errors_and_duplicates_are_friendly_and_block_adding(html):
    with pw.sync_playwright() as p:
        b, pg, calls = open_page(p, html, handler_factory(preview={"_error": "This video does not belong to the official OffrO YouTube channel."}))
        pg.check("input[name=di_mb_source][value=youtube]")
        pg.fill("#di_mb_yt_url", "x"); pg.click("#di_mb_yt_check_btn")
        pg.wait_for_function("document.getElementById('di_mb_yt_status').textContent.includes('official OffrO')")
        assert pg.is_disabled("#di_mb_yt_add_btn")
        b.close()
        b, pg, calls = open_page(p, html, handler_factory(preview={**PREVIEW, "duplicate": True}))
        pg.check("input[name=di_mb_source][value=youtube]")
        pg.fill("#di_mb_yt_url", "x"); pg.click("#di_mb_yt_check_btn")
        pg.wait_for_selector("#di_mb_yt_preview img", state="attached")
        assert "already in the list" in pg.inner_text("#di_mb_yt_preview") and pg.is_disabled("#di_mb_yt_add_btn")
        b.close()


def test_production_shows_the_approval_tick_and_sends_it(html):
    with pw.sync_playwright() as p:
        b, pg, calls = open_page(p, html, handler_factory(cfg={**CFG, "environment": "production"}, preview={**PREVIEW, "environment": "production", "approval_required": True}))
        pg.check("input[name=di_mb_source][value=youtube]")
        pg.wait_for_selector("#di_mb_yt_approve_wrap", state="visible")
        pg.fill("#di_mb_yt_url", "x"); pg.click("#di_mb_yt_check_btn")
        pg.wait_for_selector("#di_mb_yt_preview img", state="attached")
        pg.check("#di_mb_yt_approve"); pg.click("#di_mb_yt_add_btn")
        pg.wait_for_function("document.getElementById('di_mb_yt_status').textContent.includes('added')")
        post = [c for c in calls if c[0] == "POST" and c[1].endswith("/merchant-banner/youtube")]
        assert json.loads(post[0][2])["approved_for_production"] is True
        b.close()


def test_staging_explains_the_prefix_and_limits(html):
    with pw.sync_playwright() as p:
        b, pg, calls = open_page(p, html, handler_factory())
        pg.check("input[name=di_mb_source][value=youtube]")
        pg.wait_for_function("document.getElementById('di_mb_yt_note').textContent.length > 20")
        n = pg.inner_text("#di_mb_yt_note")
        assert "180 seconds" in n and "200 MB" in n and "[STAGING]" not in n and "title starting" not in n
        b.close()


def test_recheck_button_calls_the_endpoint_and_explore_uses_the_existing_endpoint(html):
    with pw.sync_playwright() as p:
        b, pg, calls = open_page(p, html, handler_factory())
        pg.wait_for_function("document.querySelectorAll('#di_merchant_banner_body tr').length === 3")
        pg.locator("#di_merchant_banner_body tr").nth(2).locator("button:has-text('Re-check')").click()
        pg.wait_for_function("document.getElementById('di_msg').textContent.includes('re-checked')")
        assert any(c[0] == "POST" and c[1].endswith("/youtube/dQw4w9WgXcQ/recheck") for c in calls)
        pg.locator("#di_merchant_banner_body tr").nth(2).locator("input[type=checkbox]").check()
        pg.wait_for_function("document.getElementById('di_msg').textContent.includes('Explore')")
        ex = [c for c in calls if c[1] == "/admin/default-images/merchant-banner-explore"]
        assert ex and json.loads(ex[0][2]) == {"url": YT_URL}
        b.close()
