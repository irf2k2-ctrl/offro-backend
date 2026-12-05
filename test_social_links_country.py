"""Feature 2: country-wise social links + ONE global WhatsApp number (Super Admin only to change).
Run:  python -m pytest test_social_links_country.py -q -W ignore"""
import sys
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

import server

DB = sys.modules["database"].db
web = TestClient(server.app)
EDIT = {"Settings": {a: True for a in ("view", "add", "edit", "delete", "approve", "export")}}
VIEW = {"Settings": {"view": True}}


def mk(token, role, perms, system=False, country=None, mobile="9000000001"):
    r = DB.dashboard_roles.find_one({"role_name": role})
    rid = r["_id"] if r else DB.dashboard_roles.insert_one({"role_name": role, "permissions": perms, "is_system_role": system}).inserted_id
    d = {"token": token, "role_id": rid, "full_name": token, "status": "active", "mobile": mobile, "assigned_cities": ["*"],
         "last_active_at": datetime.utcnow(), "created_at": datetime.utcnow()}
    if country:
        d["country"] = country
    DB.dashboard_users.insert_one(d)


def H(t):
    return {"Authorization": "Bearer " + t}


@pytest.fixture(autouse=True)
def world():
    for c in ("settings", "dashboard_users", "dashboard_roles"):
        getattr(DB, c).delete_many({})
    mk("sa", "Super Admin", {}, system=True)
    mk("mgr", "Manager", EDIT, mobile="9000000002")
    mk("sau", "Manager", EDIT, country="SA", mobile="9000000003")
    mk("ro", "Reader", VIEW, mobile="9000000004")
    yield


def put(iso, body, t="mgr"):
    return web.put("/admin/social/countries/" + iso, headers=H(t), json=body)


class TestPublic:
    def test_no_country_is_exactly_the_old_answer(self):
        DB.settings.insert_one({"key": "social_links", "whatsapp": "919876543210", "facebook": "https://fb.com/o", "instagram": "https://ig.com/o", "youtube": "https://yt.com/o"})
        assert web.get("/social").json() == {"whatsapp": "919876543210", "facebook": "https://fb.com/o", "instagram": "https://ig.com/o", "youtube": "https://yt.com/o"}

    def test_india_without_config_uses_existing_links(self):
        DB.settings.insert_one({"key": "social_links", "whatsapp": "919876543210", "facebook": "https://fb.com/o", "instagram": "https://ig.com/o", "youtube": "https://yt.com/o"})
        d = web.get("/social", params={"country": "IN"}).json()
        assert d["facebook"] == "https://fb.com/o" and d["instagram"] == "https://ig.com/o" and d["tiktok"] == "" and d["country"] == "IN"

    def test_other_country_without_config_has_no_links_but_keeps_global_whatsapp(self):
        DB.settings.insert_one({"key": "social_links", "whatsapp": "919876543210", "facebook": "https://fb.com/o"})
        d = web.get("/social", params={"country": "SA"}).json()
        assert d["facebook"] == d["instagram"] == d["youtube"] == d["tiktok"] == "" and d["whatsapp"] == "919876543210"

    def test_unknown_country_gets_no_links(self):
        DB.settings.insert_one({"key": "social_links", "whatsapp": "1", "facebook": "https://fb.com/o"})
        d = web.get("/social", params={"country": "ZZ"}).json()
        assert d["facebook"] == "" and d["country"] == ""

    def test_country_config_is_independent_and_case_insensitive(self):
        assert put("SA", {"instagram": "ig.com/sa", "tiktok": "https://tiktok.com/@sa"}).status_code == 200
        assert put("JO", {"instagram": "https://ig.com/jo"}).status_code == 200
        sa = web.get("/social", params={"country": "sa"}).json()
        jo = web.get("/social", params={"country": "JO"}).json()
        assert sa["instagram"] == "https://ig.com/sa" and sa["tiktok"] == "https://tiktok.com/@sa" and jo["instagram"] == "https://ig.com/jo" and jo["tiktok"] == ""

    def test_website_is_country_wise_cleaned_and_never_leaks_to_another_country(self):
        assert put("SA", {"website": "sa.example.com"}).status_code == 200
        assert put("JO", {"website": "https://jo.example.com/home"}).status_code == 200
        assert web.get("/social", params={"country": "SA"}).json()["website"] == "https://sa.example.com"
        assert web.get("/social", params={"country": "jo"}).json()["website"] == "https://jo.example.com/home"
        assert web.get("/social", params={"country": "IN"}).json()["website"] == ""          # India has nothing configured: no other country's site
        assert "website" not in web.get("/social").json()                                    # the answer without a country is unchanged
        assert put("SA", {"website": "javascript:alert(1)"}).status_code == 422                # only web addresses
        assert web.get("/social", params={"country": "SA"}).json()["website"] == "https://sa.example.com"

    def test_india_own_config_replaces_legacy_even_when_blank(self):
        DB.settings.insert_one({"key": "social_links", "facebook": "https://fb.com/o"})
        assert put("IN", {"instagram": "https://ig.com/in"}).status_code == 200
        d = web.get("/social", params={"country": "IN"}).json()
        assert d["facebook"] == "" and d["instagram"] == "https://ig.com/in"


class TestAdminApi:
    def test_countries_list_flags_configured(self):
        put("SA", {"instagram": "https://ig.com/sa"})
        rows = {c["iso"]: c for c in web.get("/admin/social/countries", headers=H("mgr")).json()}
        assert rows["SA"]["configured"] is True and rows["IN"]["configured"] is False and rows["SA"]["name"]

    def test_get_country_shows_legacy_source_for_india(self):
        DB.settings.insert_one({"key": "social_links", "instagram": "https://ig.com/o"})
        d = web.get("/admin/social/countries/IN", headers=H("mgr")).json()
        assert d["instagram"] == "https://ig.com/o" and d["source"] == "legacy_india"
        assert web.get("/admin/social/countries/SA", headers=H("mgr")).json()["source"] == "none"

    def test_save_overwrites_only_that_country_and_is_one_document(self):
        put("SA", {"instagram": "https://ig.com/a"}); put("SA", {"facebook": "https://fb.com/a"}); put("JO", {"youtube": "https://yt.com/j"})
        assert DB.settings.count_documents({"key": "social_links_country", "country": "SA"}) == 1
        sa = web.get("/admin/social/countries/SA", headers=H("mgr")).json()
        assert sa["instagram"] == "" and sa["facebook"] == "https://fb.com/a"
        assert web.get("/admin/social/countries/JO", headers=H("mgr")).json()["youtube"] == "https://yt.com/j"

    def test_save_does_not_touch_global_whatsapp(self):
        DB.settings.insert_one({"key": "social_links", "whatsapp": "919876543210"})
        put("SA", {"instagram": "https://ig.com/a"})
        assert DB.settings.find_one({"key": "social_links"})["whatsapp"] == "919876543210"

    @pytest.mark.parametrize("bad", ["javascript:alert(1)", "not a url", "mailto:a@b.com", "https://", "http://localhost", "data:text/html,x", "x" * 400])
    def test_invalid_links_are_refused(self, bad):
        r = put("SA", {"instagram": bad})
        assert r.status_code == 422 and r.json()["detail"]["field"] == "instagram"
        assert DB.settings.count_documents({"key": "social_links_country"}) == 0

    def test_http_is_upgraded_and_scheme_added(self):
        put("SA", {"instagram": "http://ig.com/a", "facebook": "facebook.com/a"})
        d = web.get("/admin/social/countries/SA", headers=H("mgr")).json()
        assert d["instagram"] == "https://ig.com/a" and d["facebook"] == "https://facebook.com/a"

    def test_unsupported_country_is_refused(self):
        assert put("ZZ", {}).status_code == 422
        assert web.get("/admin/social/countries/ZZ", headers=H("mgr")).status_code == 422

    def test_read_only_user_cannot_save_but_can_read(self):
        assert put("SA", {"instagram": "https://ig.com/a"}, "ro").status_code == 403
        assert web.get("/admin/social/countries/SA", headers=H("ro")).status_code == 200

    def test_unauthenticated_is_refused(self):
        assert web.get("/admin/social/countries").status_code == 401

    def test_country_restricted_admin_only_sees_and_edits_own_country(self):
        rows = web.get("/admin/social/countries", headers=H("sau")).json()
        assert [c["iso"] for c in rows] == ["SA"]
        assert put("SA", {"instagram": "https://ig.com/a"}, "sau").status_code == 200
        assert put("JO", {"instagram": "https://ig.com/a"}, "sau").status_code == 403
        assert web.get("/admin/social/countries/JO", headers=H("sau")).status_code == 403


class TestWhatsapp:
    def test_super_admin_changes_it(self):
        r = web.put("/admin/social/whatsapp", headers=H("sa"), json={"whatsapp": "+91 98765-43210"})
        assert r.status_code == 200 and r.json()["whatsapp"] == "919876543210"
        assert web.get("/social").json()["whatsapp"] == "919876543210"
        assert web.get("/social", params={"country": "SA"}).json()["whatsapp"] == "919876543210"        # global

    def test_non_super_admin_cannot_even_with_settings_edit(self):
        assert web.put("/admin/social/whatsapp", headers=H("mgr"), json={"whatsapp": "919876543210"}).status_code == 403
        assert DB.settings.count_documents({"key": "social_links"}) == 0

    def test_a_role_merely_named_super_admin_is_not_enough(self):
        mk("fake", "Super Admin", EDIT, system=False, mobile="9000000009")      # reuses existing system role by name -> use a distinct doc
        DB.dashboard_roles.update_many({"role_name": "Super Admin"}, {"$set": {"is_system_role": False}})
        assert web.put("/admin/social/whatsapp", headers=H("sa"), json={"whatsapp": "919876543210"}).status_code == 403

    @pytest.mark.parametrize("bad", ["abc", "12", "1" * 20, "98<script>"])
    def test_invalid_number_refused(self, bad):
        r = web.put("/admin/social/whatsapp", headers=H("sa"), json={"whatsapp": bad})
        assert r.status_code == 422 and r.json()["detail"]["field"] == "whatsapp"

    def test_legacy_endpoint_cannot_change_whatsapp_for_non_super_admin(self):
        DB.settings.insert_one({"key": "social_links", "whatsapp": "919876543210"})
        assert web.post("/admin/social", headers=H("mgr"), json={"whatsapp": "911111111111"}).status_code == 403
        assert web.post("/admin/social", headers=H("mgr"), json={"whatsapp": "919876543210", "facebook": "https://fb.com/x"}).status_code == 200
        assert web.get("/admin/social", headers=H("mgr")).json()["whatsapp"] == "919876543210"
