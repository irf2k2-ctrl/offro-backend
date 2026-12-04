"""Administrator > User Management (dashboard staff accounts): country-wise City MULTI-select (= assigned_cities) + separate WhatsApp number.
(File name sorts after test_banner_media.py on purpose: tests that import `server` must be collected after it.)
Run:  python -m pytest test_user_management_city_whatsapp.py -q -W ignore"""
import os
import sys
from datetime import datetime

import pytest
from bson import ObjectId
from fastapi.testclient import TestClient

import server

DB = sys.modules["database"].db
web = TestClient(server.app)
HERE = os.path.dirname(os.path.abspath(__file__))
PERMS = {m: {a: True for a in ("view", "add", "edit", "delete", "approve", "export")} for m in ("User Management", "Settings")}


def mk(token, role="Manager", country=None, perms=PERMS, system=False, mobile="9000000001"):
    r = DB.dashboard_roles.find_one({"role_name": role})
    rid = r["_id"] if r else DB.dashboard_roles.insert_one({"role_name": role, "permissions": perms, "is_system_role": system}).inserted_id
    d = {"token": token, "role_id": rid, "full_name": token, "status": "active", "mobile": mobile, "assigned_cities": ["*"],
         "last_active_at": datetime.utcnow(), "created_at": datetime.utcnow()}
    if country is not None:
        d["country"] = country
    return DB.dashboard_users.insert_one(d).inserted_id


def H(t):
    return {"Authorization": "Bearer " + t}


def city(name, country, status="active"):
    DB.cities.insert_one({"name": name, "country": country, "status": status, "active": status == "active", "sort_order": 0, "image_url": ""})


@pytest.fixture(autouse=True)
def world():
    for c in ("cities", "dashboard_users", "dashboard_roles", "activity_logs"):
        getattr(DB, c).delete_many({})
    mk("sa", "Super Admin", perms={}, system=True)
    for n in ("Riyadh", "Jeddah"):
        city(n, "SA")
    city("Amman", "JO")
    city("Mumbai", "IN")
    city("Old Town", "SA", status="inactive")
    yield


def create(body, token="sa"):
    base = {"full_name": "New User", "mobile": "9111111111", "pin": "1234", "role_id": str(DB.dashboard_roles.find_one({"role_name": "Manager"})["_id"]
            if DB.dashboard_roles.find_one({"role_name": "Manager"}) else DB.dashboard_roles.insert_one({"role_name": "Manager", "permissions": PERMS}).inserted_id)}
    base.update(body)
    return web.post("/admin/auth/users", headers=H(token), json=base)


def one(mobile="9111111111"):
    return DB.dashboard_users.find_one({"mobile": mobile})


class TestCityOptions:
    def test_only_cities_of_the_selected_country_and_active_ones(self):
        r = web.get("/admin/auth/cities", headers=H("sa"), params={"country": "SA"})
        assert r.status_code == 200 and [c["name"] for c in r.json()] == ["Jeddah", "Riyadh"]          # no Amman, Mumbai, inactive Old Town
        assert [c["name"] for c in web.get("/admin/auth/cities", headers=H("sa"), params={"country": "JO"}).json()] == ["Amman"]

    def test_changing_the_country_gives_that_countrys_list(self):
        a = {c["name"] for c in web.get("/admin/auth/cities", headers=H("sa"), params={"country": "SA"}).json()}
        b = {c["name"] for c in web.get("/admin/auth/cities", headers=H("sa"), params={"country": "IN"}).json()}
        assert a == {"Riyadh", "Jeddah"} and b == {"Mumbai"} and not a & b

    def test_no_country_lists_every_countrys_cities_and_country_without_cities_is_handled(self):
        r = web.get("/admin/auth/cities", headers=H("sa")).json()
        assert {(c["name"], c["country"]) for c in r} == {("Riyadh", "SA"), ("Jeddah", "SA"), ("Amman", "JO"), ("Mumbai", "IN")}
        assert web.get("/admin/auth/cities", headers=H("sa"), params={"country": "PH"}).json() == []   # a supported country with no city rows
        DB.cities.delete_many({"country": "JO"})
        assert web.get("/admin/auth/cities", headers=H("sa"), params={"country": "JO"}).json() == []

    def test_unsupported_country_is_a_clear_422_and_login_is_required(self):
        assert web.get("/admin/auth/cities", headers=H("sa"), params={"country": "ZZ"}).status_code == 422
        assert web.get("/admin/auth/cities", params={"country": "SA"}).status_code in (401, 403)

    def test_a_country_restricted_user_sees_only_its_own_country(self):
        mk("saudi", "Local", country="SA", mobile="9000000002")
        assert [c["name"] for c in web.get("/admin/auth/cities", headers=H("saudi"), params={"country": "SA"}).json()] == ["Jeddah", "Riyadh"]
        assert web.get("/admin/auth/cities", headers=H("saudi"), params={"country": "IN"}).json() == []

    def test_no_cities_permission_is_needed(self):
        mk("plain", "Plain", perms={"User Management": {"view": True}}, mobile="9000000003")
        assert web.get("/admin/auth/cities", headers=H("plain"), params={"country": "SA"}).status_code == 200


class TestCreateAndUpdate:
    def test_create_saves_cities_and_whatsapp_and_keeps_mobile(self):
        r = create({"country": "SA", "assigned_cities": ["Riyadh", "Jeddah"], "whatsapp_number": "0501234567"})
        assert r.status_code == 200, r.text
        u = one()
        assert u["assigned_cities"] == ["Riyadh", "Jeddah"] and u["whatsapp_number"] == "+966501234567" and u["country"] == "SA" and u["mobile"] == "9111111111"
        assert "city" not in u                                                                             # the single City field is gone
        row = next(x for x in web.get("/admin/auth/users", headers=H("sa")).json() if x["mobile"] == "9111111111")
        assert row["assigned_cities"] == ["Riyadh", "Jeddah"] and row["whatsapp_number"] == "+966501234567" and "city" not in row

    def test_one_city_and_the_masters_spelling(self):
        assert create({"country": "SA", "assigned_cities": ["  riyadh "]}).status_code == 200
        assert one()["assigned_cities"] == ["Riyadh"]
        assert create({"mobile": "9222222222", "country": "IN", "assigned_cities": ["Mumbai", "Mumbai"], "whatsapp_number": "9876543210"}).status_code == 200
        assert one("9222222222")["assigned_cities"] == ["Mumbai"] and one("9222222222")["whatsapp_number"] == "+919876543210"

    def test_fields_are_optional(self):
        assert create({}).status_code == 200
        u = one()
        assert u["assigned_cities"] == [] and u["whatsapp_number"] == ""

    @pytest.mark.parametrize("body,code", [
        ({"country": "SA", "assigned_cities": ["Amman"]}, "city_country_mismatch"),         # a city of another country
        ({"country": "SA", "assigned_cities": ["Riyadh", "Nowhere City"]}, "city_not_in_country"),
        ({"assigned_cities": ["Nowhere City"]}, "invalid_city"),
        ({"assigned_cities": "Riyadh"}, "invalid_cities"),
        ({"country": "SA", "whatsapp_number": "12"}, "invalid_whatsapp_number"),
        ({"country": "SA", "whatsapp_number": "+919876543210"}, "invalid_whatsapp_number"),   # another country's number
        ({"whatsapp_number": "501234567"}, "invalid_whatsapp_number"),                       # bare number, no country
        ({"country": "SA", "whatsapp_number": "abc"}, "invalid_whatsapp_number"),
    ])
    def test_invalid_values_are_refused_and_nothing_is_created(self, body, code):
        r = create(body)
        assert r.status_code == 422 and r.json()["detail"]["code"] == code and one() is None

    def test_without_a_country_any_master_city_is_accepted(self):
        assert create({"assigned_cities": ["Riyadh", "Mumbai"]}).status_code == 200
        assert one()["assigned_cities"] == ["Riyadh", "Mumbai"]

    def test_all_cities_marker(self):
        assert create({"assigned_cities": ["*", "Riyadh"]}).status_code == 200
        assert one()["assigned_cities"] == ["*"]

    def test_update_cities_and_whatsapp_without_touching_the_login_mobile(self):
        create({"country": "SA", "assigned_cities": ["Riyadh"]})
        uid = str(one()["_id"])
        r = web.put("/admin/auth/users/" + uid, headers=H("sa"), json={"assigned_cities": ["Jeddah", "Riyadh"], "whatsapp_number": "0551234567", "country": "SA"})
        assert r.status_code == 200, r.text
        u = one()
        assert u["assigned_cities"] == ["Jeddah", "Riyadh"] and u["whatsapp_number"] == "+966551234567" and u["mobile"] == "9111111111" and u["pin"]
        assert DB.dashboard_users.count_documents({"mobile": "9111111111"}) == 1
        assert web.put("/admin/auth/users/" + uid, headers=H("sa"), json={"assigned_cities": []}).status_code == 200 and one()["assigned_cities"] == []

    def test_changing_the_country_needs_cities_of_the_new_country(self):
        create({"country": "SA", "assigned_cities": ["Riyadh"]})
        uid = str(one()["_id"])
        r = web.put("/admin/auth/users/" + uid, headers=H("sa"), json={"country": "JO"})                      # cities left unchanged
        assert r.status_code == 422 and r.json()["detail"]["code"] == "city_country_mismatch" and one()["country"] == "SA"
        r = web.put("/admin/auth/users/" + uid, headers=H("sa"), json={"country": "JO", "assigned_cities": ["Riyadh"]})
        assert r.status_code == 422 and one()["country"] == "SA"
        r = web.put("/admin/auth/users/" + uid, headers=H("sa"), json={"country": "JO", "assigned_cities": ["Amman"]})
        assert r.status_code == 200 and one()["assigned_cities"] == ["Amman"] and one()["country"] == "JO"
        r = web.put("/admin/auth/users/" + uid, headers=H("sa"), json={"country": "SA", "assigned_cities": []})        # cleared on change is fine
        assert r.status_code == 200 and one()["assigned_cities"] == [] and one()["country"] == "SA"

    def test_an_unchanged_old_value_never_blocks_a_save(self):
        create({"country": "SA", "assigned_cities": ["Riyadh"]})
        DB.cities.delete_many({})                                                                         # the master changed afterwards
        uid = str(one()["_id"])
        r = web.put("/admin/auth/users/" + uid, headers=H("sa"), json={"country": "SA", "assigned_cities": ["Riyadh"], "designation": "Lead"})
        assert r.status_code == 200 and one()["designation"] == "Lead" and one()["assigned_cities"] == ["Riyadh"]

    def test_existing_users_keep_their_cities(self):
        DB.dashboard_users.insert_one({"full_name": "Old", "mobile": "9333333333", "pin": "x", "status": "active", "assigned_cities": ["Ballari", "Bengaluru"],
                                       "role_id": DB.dashboard_roles.find_one({"role_name": "Super Admin"})["_id"]})
        row = next(x for x in web.get("/admin/auth/users", headers=H("sa")).json() if x["mobile"] == "9333333333")
        assert row["assigned_cities"] == ["Ballari", "Bengaluru"] and row["whatsapp_number"] == ""
        r = web.put("/admin/auth/users/" + row["id"], headers=H("sa"), json={"designation": "Lead"})
        assert r.status_code == 200 and one("9333333333")["assigned_cities"] == ["Ballari", "Bengaluru"]
        # re-saving the old (non-master) cities, plus nothing new, is accepted
        r = web.put("/admin/auth/users/" + row["id"], headers=H("sa"), json={"assigned_cities": ["Ballari", "Bengaluru"]})
        assert r.status_code == 200 and one("9333333333")["assigned_cities"] == ["Ballari", "Bengaluru"]

    def test_a_country_restricted_creator_stays_inside_its_country(self):
        mk("saudi", "Local", country="SA", mobile="9000000002")
        assert create({"assigned_cities": ["Amman"]}, "saudi").status_code == 422                       # country forced to SA: a Jordan city is refused
        assert create({"assigned_cities": ["Riyadh"]}, "saudi").status_code == 200 and one()["country"] == "SA"

    def test_a_city_restricted_creator_cannot_hand_out_more_than_he_has(self):
        DB.dashboard_users.update_one({"token": "sa"}, {"$set": {"assigned_cities": ["Riyadh"]}})       # still Super Admin by role (unrestricted)
        mk("mgr", "Local", mobile="9000000005")
        DB.dashboard_users.update_one({"token": "mgr"}, {"$set": {"assigned_cities": ["Riyadh"]}})
        assert create({"assigned_cities": ["Jeddah"]}, "mgr").status_code == 403
        assert create({"assigned_cities": ["*"]}, "mgr").status_code == 403
        assert create({"assigned_cities": ["Riyadh"]}, "mgr").status_code == 200 and one()["assigned_cities"] == ["Riyadh"]
        assert [c["name"] for c in web.get("/admin/auth/cities", headers=H("mgr")).json()] == ["Riyadh"]

    def test_changes_are_audited(self):
        create({"country": "SA", "assigned_cities": ["Riyadh"], "whatsapp_number": "0501234567"})
        uid = str(one()["_id"])
        web.put("/admin/auth/users/" + uid, headers=H("sa"), json={"assigned_cities": ["Jeddah"]})
        logs = list(DB.activity_logs.find({"module": "User Management"}))
        assert any((l.get("after_value") or {}).get("assigned_cities") == ["Riyadh"] for l in logs)
        assert any((l.get("before_value") or {}).get("assigned_cities") == ["Riyadh"] and (l.get("after_value") or {}).get("assigned_cities") == ["Jeddah"] for l in logs)

    def test_permissions_are_unchanged(self):
        mk("viewer", "Viewer", perms={"User Management": {"view": True}}, mobile="9000000004")
        assert create({"assigned_cities": []}, "viewer").status_code == 403


class TestDashboardPage:
    @pytest.fixture(scope="class")
    def html(self):
        return open(os.path.join(HERE, "templates", "admin_dashboard.html"), encoding="utf-8").read()

    def test_new_fields_and_wiring_exist(self, html):
        for needle in ('id="rbac_user_city"', 'id="rbac_user_whatsapp"', "rbacLoadCityOptions", "/admin/auth/cities", "whatsapp_number:", "assigned_cities: cities"):
            assert needle in html, needle

    def test_assigned_cities_field_is_gone_and_other_fields_are_kept(self, html):
        for needle in ('id="rbac_city_checkboxes"', "const RBAC_CITIES", ".rbac-city-chk:checked", 'city: document.getElementById("rbac_user_city")'):
            assert needle not in html, needle
        for needle in ('id="rbac_user_mobile"', 'id="rbac_user_country"', 'id="rbac_user_designation"', 'id="rbac_user_role"', 'id="rbac_user_status"'):
            assert needle in html, needle

    def test_cities_reload_when_the_country_changes_and_stale_requests_are_ignored(self, html):
        assert 'onchange="rbacLoadCityOptions(this.value)"' in html and "seq !== _rbacCitySeq" in html
