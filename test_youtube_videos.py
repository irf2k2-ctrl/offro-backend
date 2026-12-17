"""YouTube videos inside the Default Merchant Banner list (manual upload phase): parsing, channel-ID verification, environment rules, duplicates,
unified list behaviour (countries / Explore City / added order / remove), old-app compatibility, availability handling, existing paths unchanged.
YouTube is never contacted: fetch_api / fetch_oembed are replaced."""
import sys
from datetime import datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from routers import admin as ADM
from routers import admin_youtube as ADY
from routers import public as PUB
from services import default_images as DI
from services import youtube_videos as YT

DB = sys.modules["database"].db
app = FastAPI()
app.include_router(ADM.router, prefix="/admin")
app.include_router(ADY.router, prefix="/admin")
app.include_router(PUB.router)
web = TestClient(app)

REAL_FETCH_API, REAL_FETCH_OEMBED = YT.fetch_api, YT.fetch_oembed
CID = "UCSL38OPF72xXBk5u-pem_LQ"
V1, V2, V3 = "dQw4w9WgXcQ", "aaaaaaaaaaa", "bbbbbbbbbbb"
BASE = "/admin/default-images/merchant-banner/youtube"


def _info(**o):
    d = {"found": True, "channel_id": CID, "channel_name": "OffrO", "title": "[STAGING] Diwali promo", "description": "d",
         "duration_seconds": 90, "embeddable": True, "privacy": "unlisted", "upload_status": "processed"}
    d.update(o)
    return d


@pytest.fixture(autouse=True)
def world(monkeypatch):
    for c in ("settings", "default_image_countries", YT.COLLECTION, "dashboard_users", "dashboard_roles"):
        DB[c].delete_many({})
    monkeypatch.setenv("OFFRO_ENVIRONMENT", "staging")
    monkeypatch.setenv("YOUTUBE_API_KEY", "k-test")
    monkeypatch.setenv("YOUTUBE_CHANNEL_ID", CID)
    monkeypatch.delenv("ADMIN_VIDEO_MAX_SECONDS", raising=False)
    store = {V1: _info(), V2: _info(title="[STAGING] Second"), V3: _info(title="[STAGING] Third")}
    calls = []

    def fake_api(vid):
        calls.append(vid)
        return store.get(vid, {"found": False})
    monkeypatch.setattr(YT, "fetch_api", fake_api)
    monkeypatch.setattr(YT, "fetch_oembed", lambda vid: pytest.fail("oEmbed must not be used when a key is set"))
    YT.ensure_indexes_safe()
    return store


def user(token, role, perms=None, system=False):
    rid = DB.dashboard_roles.insert_one({"role_name": role, "permissions": perms or {}, "is_system_role": system}).inserted_id
    DB.dashboard_users.insert_one({"token": token, "role_id": rid, "full_name": token, "status": "active", "mobile": "9000000001",
                                   "last_active_at": datetime.utcnow()})
    return {"Authorization": "Bearer " + token}


def sa():
    return user("sa", "Super Admin", system=True)


def add(h, url=V1, **kw):
    return web.post(BASE, json={"url": url, **kw}, headers=h)


# ── parsing ─────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("raw", [V1, f"https://www.youtube.com/watch?v={V1}", f"youtube.com/watch?v={V1}&t=5s", f"https://youtu.be/{V1}?si=x",
                                 f"https://www.youtube.com/embed/{V1}", f"https://www.youtube.com/shorts/{V1}", f"https://m.youtube.com/watch?v={V1}",
                                 f"https://www.youtube.com/live/{V1}", f"  https://www.youtube-nocookie.com/embed/{V1} "])
def test_accepted_forms(raw):
    assert YT.parse_video_id(raw) == V1


@pytest.mark.parametrize("raw", ["", None, "abc", "https://www.youtube.com/playlist?list=PL1234567890A", "https://www.youtube.com/@OFFRO_APP",
                                 f"https://evil.com/watch?v={V1}", f"https://www.youtube.com.evil.com/watch?v={V1}", "https://www.youtube.com/watch",
                                 f"https://u:p@www.youtube.com/watch?v={V1}", "ftp://youtu.be/" + V1, V1 + "x", "a b c d e f g h i j k",
                                 "https://res.cloudinary.com/x/video/upload/a.mp4"])
def test_rejected_forms(raw):
    assert YT.parse_video_id(raw) == ""


def test_is_youtube_url_does_not_touch_cloudinary_or_bare_ids():
    assert YT.is_youtube_url(f"https://www.youtube.com/watch?v={V1}")
    assert not YT.is_youtube_url("https://res.cloudinary.com/demo/video/upload/v1/a.mp4") and not YT.is_youtube_url(V1)
    assert YT.parse_duration("PT1M30S") == 90 and YT.parse_duration("PT3M") == 180 and YT.parse_duration("PT1H2M3S") == 3723 and YT.parse_duration("x") is None


# ── validation / channel id ─────────────────────────────────────────────────────────────────────
def test_validate_previews_thumbnail_title_channel_duration_and_writes_nothing():
    h = sa()
    r = web.post(BASE + "/validate", json={"url": f"https://youtu.be/{V1}"}, headers=h)
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["video_id"] == V1 and j["title"] == "Diwali promo" and j["duration_seconds"] == 90      # environment label never part of the title
    assert j["thumbnail_url"] == f"https://i.ytimg.com/vi/{V1}/hqdefault.jpg" and j["channel_verified_by"] == "id" and j["duration_seconds"] == 90
    assert j["duplicate"] is False and j["environment"] == "staging" and j["environment_problem"] == ""
    assert DB.settings.count_documents({}) == 0 and DB[YT.COLLECTION].count_documents({}) == 0


def test_channel_is_verified_by_id_not_by_name(world):
    h = sa()
    world[V1] = _info(channel_id="UCotherchannel0000000000", channel_name="OffrO")       # same display name, other channel
    r = add(h)
    assert r.status_code == 400 and r.json()["detail"]["code"] == "wrong_channel"
    assert DB[YT.COLLECTION].count_documents({}) == 0


def test_missing_channel_id_config_fails_closed(monkeypatch):
    monkeypatch.delenv("YOUTUBE_CHANNEL_ID")
    r = add(sa())
    assert r.status_code == 503 and r.json()["detail"]["code"] == "not_configured"


@pytest.mark.parametrize("change,code", [({"found": False}, "not_found"), ({"privacy": "private"}, "private"), ({"embeddable": False}, "embed_disabled"),
                                         ({"upload_status": "uploaded"}, "processing"), ({"duration_seconds": 181}, "too_long")])
def test_unplayable_videos_are_refused_with_friendly_codes(world, change, code):
    world[V1] = change if change == {"found": False} else _info(**change)
    r = add(sa())
    assert r.status_code in (400, 404) and r.json()["detail"]["code"] == code and "Traceback" not in r.text
    assert DB[YT.COLLECTION].count_documents({}) == 0 and DB.settings.count_documents({}) == 0


def test_duration_limit_is_configurable_and_boundary_is_inclusive(world, monkeypatch):
    world[V1] = _info(duration_seconds=180)
    assert add(sa()).status_code == 200
    world[V2] = _info(duration_seconds=200, title="[STAGING] x")
    monkeypatch.setenv("ADMIN_VIDEO_MAX_SECONDS", "240")
    assert add(sa(), V2).status_code == 200
    assert YT.limits() == {"max_seconds": 240, "max_mb": 200, "mb_enforced": False}


def test_invalid_input_is_a_friendly_400():
    r = add(sa(), "https://example.com/x")
    assert r.status_code == 400 and r.json()["detail"]["code"] == "invalid_url"


def test_lookup_failure_never_leaks_the_key_or_a_traceback(monkeypatch):
    import requests

    def boom(*a, **k):
        raise requests.ConnectionError("https://www.googleapis.com/youtube/v3/videos?key=k-test failed")
    monkeypatch.setattr(requests, "get", boom)
    with pytest.raises(YT.YtError) as e:
        REAL_FETCH_API(V1)
    assert e.value.code == "lookup_failed" and "k-test" not in e.value.message and "key=" not in e.value.message


def test_real_api_reader_maps_the_response_and_oembed_status_codes(monkeypatch):
    import requests

    class R:
        def __init__(self, code, js=None):
            self.status_code, self._js = code, js or {}

        def json(self):
            return self._js
    item = {"items": [{"snippet": {"channelId": CID, "channelTitle": "OffrO", "title": "T", "description": "D"}, "contentDetails": {"duration": "PT1M30S"},
                       "status": {"embeddable": True, "privacyStatus": "unlisted", "uploadStatus": "processed"}}]}
    monkeypatch.setattr(requests, "get", lambda *a, **k: R(200, item))
    got = REAL_FETCH_API(V1)
    assert got["channel_id"] == CID and got["duration_seconds"] == 90 and got["privacy"] == "unlisted" and got["found"]
    monkeypatch.setattr(requests, "get", lambda *a, **k: R(200, {"items": []}))
    assert REAL_FETCH_API(V1) == {"found": False}
    monkeypatch.setattr(requests, "get", lambda *a, **k: R(403))
    with pytest.raises(YT.YtError):
        REAL_FETCH_API(V1)
    for code, found, emb in ((404, False, None), (401, True, False)):
        monkeypatch.setattr(requests, "get", lambda *a, _c=code, **k: R(_c))
        got = REAL_FETCH_OEMBED(V1)
        assert got["found"] is found and (emb is None or got["embeddable"] is emb)
    monkeypatch.setattr(requests, "get", lambda *a, **k: R(200, {"title": "t", "author_name": "OffrO", "author_url": "https://www.youtube.com/@OFFRO_APP"}))
    assert REAL_FETCH_OEMBED(V1)["channel_name"] == "OffrO"


def test_oembed_fallback_without_key_verifies_by_name_and_warns(monkeypatch):
    monkeypatch.delenv("YOUTUBE_API_KEY")
    monkeypatch.setattr(YT, "fetch_oembed", lambda vid: {"found": True, "embeddable": True, "title": "[STAGING] t", "channel_name": "OffrO",
                                                          "author_url": "https://www.youtube.com/@OFFRO_APP", "oembed": True, "privacy": "",
                                                          "upload_status": "processed", "duration_seconds": None})
    r = add(sa())
    assert r.status_code == 200 and r.json()["channel_verified_by"] == "name" and any("Duration" in w for w in r.json()["warnings"])
    monkeypatch.setattr(YT, "fetch_oembed", lambda vid: {"found": True, "embeddable": True, "title": "[STAGING] t", "channel_name": "Someone",
                                                          "author_url": "", "oembed": True, "upload_status": "processed"})
    assert add(sa(), V2).json()["detail"]["code"] == "wrong_channel"


# ── environment rules ───────────────────────────────────────────────────────────────────────────
def test_staging_accepts_a_normal_youtube_title_and_never_stores_or_serves_environment_labels(world):
    world[V1] = _info(title="Diwali promo")
    r = add(sa())
    assert r.status_code == 200, r.text
    assert DB[YT.COLLECTION].find_one({"video_id": V1})["title"] == "Diwali promo"
    # a video whose YouTube title carries a label (earlier versions required one on staging) is stored clean
    world[V2] = _info(title="[STAGING] Second")
    assert add(sa(), V2).status_code == 200
    assert DB[YT.COLLECTION].find_one({"video_id": V2})["title"] == "Second"


def test_clean_title_strips_only_leading_environment_labels():
    for raw, want in [("[STAGING] OffrO promo", "OffrO promo"), ("[staging] OffrO promo", "OffrO promo"), ("[Production] OffrO", "OffrO"),
                      ("  [PROD] - OffrO", "OffrO"), ("[STAGING][PRODUCTION] OffrO", "OffrO"), ("(staging): OffrO", "OffrO"),
                      ("OffrO [staging] review", "OffrO [staging] review"), ("OffrO", "OffrO"), ("", ""), (None, "")]:
        assert YT.clean_title(raw) == want, raw


def test_old_records_with_a_label_are_served_clean_everywhere(world):
    world[V1] = _info(title="Diwali promo")
    assert add(sa()).status_code == 200
    DB[YT.COLLECTION].update_one({"video_id": V1}, {"$set": {"title": "[STAGING] OffrO Diwali promo"}})      # legacy stored value
    assert YT.view(DB[YT.COLLECTION].find_one({"video_id": V1}))["title"] == "OffrO Diwali promo"
    _legacy, media = YT.public_split([YT.canonical_url(V1)])
    assert media[0]["title"] == "OffrO Diwali promo"


def test_production_needs_approval_and_stores_a_clean_title(world, monkeypatch):
    monkeypatch.setenv("OFFRO_ENVIRONMENT", "production")
    h = sa()
    assert add(h).json()["detail"]["code"] == "approval_required"
    world[V2] = _info(title="Diwali offers")
    assert add(h, V2).json()["detail"]["code"] == "approval_required"
    assert add(h, V2, approved_for_production="yes").json()["detail"]["code"] == "approval_required"   # only literal true counts
    r = add(h, V2, approved_for_production=True)
    assert r.status_code == 200 and r.json()["environment"] == "production" and r.json()["approved_for_production"] is True
    d = DB[YT.COLLECTION].find_one({"video_id": V2})
    assert d["approved_by"] and d["approved_at"]


def test_unknown_environment_fails_closed(monkeypatch):
    monkeypatch.delenv("OFFRO_ENVIRONMENT")
    for n in ("RAILWAY_PROJECT_ID", "RAILWAY_ENVIRONMENT_ID", "RAILWAY_SERVICE_ID"):
        monkeypatch.delenv(n, raising=False)
    r = add(sa())
    assert r.status_code == 503 and r.json()["detail"]["code"] == "unknown_environment"


def test_environment_is_set_by_the_server_not_the_request():
    h = sa()
    add(h, environment="production", approved_for_production=True)
    assert DB[YT.COLLECTION].find_one({})["environment"] == "staging" and DB[YT.COLLECTION].find_one({})["approved_for_production"] is False


# ── add / unified list ──────────────────────────────────────────────────────────────────────────
def test_add_is_live_immediately_in_the_merchant_banner_list_with_countries():
    h = sa()
    r = add(h, countries=["SA"])
    assert r.status_code == 200 and r.json()["countries"] == ["SA"]
    doc = DB.settings.find_one({"_type": "default_images"})
    assert doc["merchant_banner"] == [f"https://www.youtube.com/watch?v={V1}"]
    assert DI.countries_of("merchant_banner", doc["merchant_banner"][0]) == ["SA"]
    pub = web.get("/default-images?country=SA").json()
    assert [m["type"] for m in pub["merchant_banner_media"]] == ["youtube"] and pub["merchant_banner_media"][0]["video_id"] == V1


def test_invalid_country_is_rejected_before_anything_is_stored():
    r = add(sa(), countries=["ZZ"])
    assert r.status_code >= 400 and DB[YT.COLLECTION].count_documents({}) == 0 and DB.settings.count_documents({}) == 0


def test_duplicate_checks_video_id_and_the_existing_banner_records():
    h = sa()
    assert add(h).status_code == 200
    for form in (V1, f"https://youtu.be/{V1}", f"https://www.youtube.com/embed/{V1}"):
        r = add(h, form)
        assert r.status_code == 409 and r.json()["detail"]["code"] == "duplicate"
    assert DB[YT.COLLECTION].count_documents({}) == 1 and len(DB.settings.find_one({})["merchant_banner"]) == 1
    # a banner record that has the video in another link form but no details record
    DB.settings.update_one({"_type": "default_images"}, {"$addToSet": {"merchant_banner": f"https://youtu.be/{V2}"}})
    assert add(h, V2).status_code == 409
    v = web.post(BASE + "/validate", json={"url": V1}, headers=h).json()
    assert v["duplicate"] is True


def test_orphan_record_does_not_block_readding_but_a_fresh_one_does():
    h = sa()
    add(h)
    DB.settings.update_one({"_type": "default_images"}, {"$set": {"merchant_banner": []}})
    assert add(h).status_code == 409                       # record younger than a minute: could be a concurrent add
    DB[YT.COLLECTION].update_one({}, {"$set": {"created_at": datetime.utcnow() - timedelta(minutes=5)}})
    assert add(h).status_code == 200 and DB[YT.COLLECTION].count_documents({}) == 1


def test_added_order_is_kept_with_cloudinary_entries():
    h = sa()
    cdn1, cdn2 = "https://res.cloudinary.com/x/image/upload/a.jpg", "https://res.cloudinary.com/x/video/upload/b.mp4"
    DB.settings.insert_one({"_type": "default_images", "merchant_banner": [cdn1]})
    add(h, V1)
    web.put("/admin/default-images/urls", json={"type": "merchant_banner", "url": cdn2, "action": "add"}, headers=h)
    add(h, V2)
    urls = DB.settings.find_one({"_type": "default_images"})["merchant_banner"]
    assert [YT.parse_video_id(u) if YT.is_youtube_url(u) else u for u in urls] == [cdn1, V1, cdn2, V2]
    media = web.get("/default-images").json()["merchant_banner_media"]
    assert [m.get("video_id") or m["url"] for m in media] == [cdn1, V1, cdn2, V2]


def test_legacy_field_never_contains_youtube_so_old_apps_are_unaffected():
    h = sa()
    cdn = "https://res.cloudinary.com/x/image/upload/a.jpg"
    DB.settings.insert_one({"_type": "default_images", "merchant_banner": [cdn]})
    add(h)
    pub = web.get("/default-images").json()
    assert pub["merchant_banner"] == [cdn] and "youtube" not in str(pub["merchant_banner"])


def test_response_is_unchanged_when_no_youtube_entry_exists():
    DB.settings.insert_one({"_type": "default_images", "merchant_banner": ["https://cdn.example/a.jpg"], "city": ["https://cdn.example/c.jpg"]})
    pub = web.get("/default-images").json()
    assert "merchant_banner_media" not in pub and pub["merchant_banner"] == ["https://cdn.example/a.jpg"]


def test_country_filtering_applies_to_youtube_like_any_media():
    h = sa()
    add(h, V1, countries=["SA"])
    add(h, V2)
    in_sa = [m["video_id"] for m in web.get("/default-images?country=SA").json()["merchant_banner_media"]]
    in_in = [m["video_id"] for m in web.get("/default-images?country=IN").json()["merchant_banner_media"]]
    assert in_sa == [V1] and in_in == [V2]
    ids = [i["url"] for i in web.get("/admin/default-images?country=SA", headers=h).json()["items"]["merchant_banner"]]
    assert ids == [f"https://www.youtube.com/watch?v={V1}"]


def test_explore_city_flag_works_for_a_youtube_entry_and_stays_single():
    h = sa()
    cdn = "https://res.cloudinary.com/x/image/upload/a.jpg"
    DB.settings.insert_one({"_type": "default_images", "merchant_banner": [cdn]})
    add(h)
    u = f"https://www.youtube.com/watch?v={V1}"
    assert web.put("/admin/default-images/merchant-banner-explore", json={"url": u}, headers=h).status_code == 200
    assert web.get("/default-images").json()["merchant_banner_explore_url"] == u
    web.put("/admin/default-images/merchant-banner-explore", json={"url": cdn}, headers=h)
    assert DB.settings.find_one({"_type": "default_images"})["merchant_banner_explore_url"] == cdn      # one flag across both sources


def test_edit_countries_of_a_youtube_entry_uses_the_existing_endpoint():
    h = sa()
    add(h)
    u = f"https://www.youtube.com/watch?v={V1}"
    r = web.put("/admin/default-images/countries", json={"type": "merchant_banner", "url": u, "countries": ["JO"]}, headers=h)
    assert r.status_code == 200 and DI.countries_of("merchant_banner", u) == ["JO"]


def test_remove_uses_the_existing_endpoint_clears_flag_mapping_and_the_details_record():
    h = sa()
    add(h, countries=["SA"])
    u = f"https://www.youtube.com/watch?v={V1}"
    web.put("/admin/default-images/merchant-banner-explore", json={"url": u}, headers=h)
    r = web.put("/admin/default-images/urls", json={"type": "merchant_banner", "url": u, "action": "remove"}, headers=h)
    assert r.status_code == 200
    doc = DB.settings.find_one({"_type": "default_images"})
    assert doc["merchant_banner"] == [] and not doc.get("merchant_banner_explore_url")
    assert DI.countries_of("merchant_banner", u) == [] and DB[YT.COLLECTION].count_documents({}) == 0
    assert add(h).status_code == 200                       # can be added again


def test_admin_list_enriches_youtube_rows_only():
    h = sa()
    cdn = "https://res.cloudinary.com/x/image/upload/a.jpg"
    DB.settings.insert_one({"_type": "default_images", "merchant_banner": [cdn]})
    add(h)
    items = web.get("/admin/default-images", headers=h).json()["items"]["merchant_banner"]
    assert "source" not in items[0] and items[1]["source"] == "youtube" and items[1]["video"]["title"] and items[1]["video"]["availability"] == "ok"


# ── existing paths unchanged ────────────────────────────────────────────────────────────────────
def test_plain_url_add_still_works_for_cloudinary_but_a_youtube_link_is_sent_to_the_youtube_option():
    h = sa()
    ok = web.put("/admin/default-images/urls", json={"type": "merchant_banner", "url": "https://res.cloudinary.com/x/video/upload/a.mp4", "action": "add"}, headers=h)
    assert ok.status_code == 200
    bad = web.put("/admin/default-images/urls", json={"type": "merchant_banner", "url": f"https://youtu.be/{V1}", "action": "add"}, headers=h)
    assert bad.status_code == 400 and bad.json()["detail"]["code"] == "use_youtube_option"
    # other categories keep accepting any URL
    other = web.put("/admin/default-images/urls", json={"type": "city", "url": f"https://youtu.be/{V1}", "action": "add"}, headers=h)
    assert other.status_code == 200


def test_merchant_and_whatsapp_video_paths_do_not_use_the_youtube_module():
    import inspect
    from routers import merchant_app, wa_campaign_media
    assert "youtube" not in inspect.getsource(merchant_app).lower() and "youtube" not in inspect.getsource(wa_campaign_media).lower()


# ── availability ────────────────────────────────────────────────────────────────────────────────
def test_unavailable_video_is_hidden_from_customers_but_stays_listed_for_admin(world):
    h = sa()
    cdn = "https://res.cloudinary.com/x/image/upload/a.jpg"
    DB.settings.insert_one({"_type": "default_images", "merchant_banner": [cdn]})
    add(h)
    world[V1] = {"found": False}
    r = web.post(f"{BASE}/{V1}/recheck", headers=h)
    assert r.status_code == 200 and r.json()["availability"] == "unavailable"
    media = web.get("/default-images").json()["merchant_banner_media"]
    assert [m["type"] for m in media] == ["media"]
    assert len(web.get("/admin/default-images", headers=h).json()["items"]["merchant_banner"]) == 2
    world[V1] = _info()
    assert web.post(f"{BASE}/{V1}/recheck", headers=h).json()["availability"] == "ok"
    assert [m["type"] for m in web.get("/default-images").json()["merchant_banner_media"]] == ["media", "youtube"]


@pytest.mark.parametrize("change,state", [({"privacy": "private"}, "private"), ({"embeddable": False}, "embed_disabled"),
                                          ({"channel_id": "UCelse"}, "wrong_channel"), ({"duration_seconds": 500}, "unavailable")])
def test_recheck_states(world, change, state):
    h = sa()
    add(h)
    world[V1] = _info(**change)
    assert web.post(f"{BASE}/{V1}/recheck", headers=h).json()["availability"] == state
    assert web.get("/default-images").json()["merchant_banner_media"] == []


def test_recheck_with_youtube_down_keeps_the_stored_state(monkeypatch):
    h = sa()
    add(h)

    def down(v):
        raise YT.YtError("lookup_failed", "x", 502)
    monkeypatch.setattr(YT, "fetch_api", down)
    r = web.post(f"{BASE}/{V1}/recheck", headers=h)
    assert r.status_code == 502 and DB[YT.COLLECTION].find_one({})["availability"] == "ok"


def test_recheck_unknown_video_404():
    assert web.post(f"{BASE}/{V3}/recheck", headers=sa()).status_code == 404


def test_stale_flag_for_the_dashboards_auto_recheck():
    h = sa()
    add(h)
    DB[YT.COLLECTION].update_one({}, {"$set": {"last_checked_at": datetime.utcnow() - timedelta(hours=30)}})
    it = web.get("/admin/default-images", headers=h).json()["items"]["merchant_banner"][0]
    assert it["video"]["needs_recheck"] is True


# ── permissions ─────────────────────────────────────────────────────────────────────────────────
def test_permissions_settings_edit_required():
    viewer = user("vw", "Viewer", {"Settings": {"view": True}})
    nobody = user("nb", "Nobody", {})
    editor = user("ed", "Editor", {"Settings": {"view": True, "edit": True}})
    assert add(viewer).status_code == 403 and add(nobody).status_code == 403
    assert web.post(BASE + "/validate", json={"url": V1}, headers=viewer).status_code == 403
    assert web.post(f"{BASE}/{V1}/recheck", headers=viewer).status_code == 403
    assert web.get(BASE + "/config", headers=viewer).status_code == 200
    assert add(editor).status_code == 200
    assert web.post(BASE, json={"url": V2}).status_code in (401, 403)


def test_config_endpoint_reports_limits_environment_and_verification_mode():
    j = web.get(BASE + "/config", headers=sa()).json()
    assert j["max_seconds"] == 180 and j["max_mb"] == 200 and j["environment"] == "staging" and j["verified_by"] == "id"
    assert "k-test" not in str(j)


def test_unique_index_exists_and_no_secret_is_stored():
    add(sa())
    assert any(i.get("unique") for i in DB[YT.COLLECTION].index_information().values())
    assert "k-test" not in str(DB[YT.COLLECTION].find_one({}))
