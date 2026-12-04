"""City-based access control for Dashboard users: the assigned cities (the City multi-select) restrict Stores, Accounts, Products,
Influencers and Banners - lists, search, detail, edit/delete/status and create - at the API level.
(File name sorts after test_banner_media.py on purpose: tests that import `server` must be collected after it.)
Run:  python -m pytest test_city_access_control.py -q -W ignore"""
import sys
from datetime import datetime, timedelta

import pytest
from bson import ObjectId
from fastapi.testclient import TestClient

import server

DB = sys.modules["database"].db
web = TestClient(server.app, raise_server_exceptions=False)
CITIES = {"mum": "Mumbai", "blr": "Bengaluru", "bal": "Ballari", "hyd": "Hyderabad"}
PERMS = {m: {a: True for a in ("view", "add", "edit", "delete", "approve", "export")}
         for m in ("Accounts", "Stores", "Users", "Merchants", "Products", "Influencers", "Banners", "Reviews")}


def mk_user(token, role="Manager", cities=("*",), perms=None, country=None):
    r = DB.dashboard_roles.find_one({"role_name": role})
    rid = r["_id"] if r else DB.dashboard_roles.insert_one(
        {"role_name": role, "permissions": perms if perms is not None else PERMS, "is_system_role": role == "Super Admin"}).inserted_id
    d = {"token": token, "status": "active", "full_name": token, "mobile": "9" + str(abs(hash(token)))[:9].ljust(9, "0"), "role_id": rid,
         "assigned_cities": list(cities), "last_active_at": datetime.utcnow(), "created_at": datetime.utcnow()}
    if country:
        d["country"] = country
    DB.dashboard_users.insert_one(d)


def H(t):
    return {"Authorization": "Bearer " + t}


def ids(resp, key="_id"):
    j = resp.json()
    rows = j if isinstance(j, list) else j.get("items", j.get("banners", []))
    return {r.get(key) or r.get("id") or r.get("_id") or r.get("account_id") or r.get("user_id") for r in rows}


@pytest.fixture
def world():
    for c in ("accounts", "stores", "merchant_products", "influencers", "merchant_banners", "promo_sliders", "dashboard_users", "dashboard_roles"):
        getattr(DB, c).delete_many({})
    w = {}
    for i, (k, city) in enumerate(CITIES.items()):
        name = city + " Biz"
        a = DB.accounts.insert_one({"name": name, "phone": "98765432%02d" % i, "roles": ["merchant"], "status": "active", "city": city}).inserted_id
        s = DB.stores.insert_one({"store_name": name + " Store", "city": city, "status": "active", "merchant_id": str(a), "qr_code": "q",
                                  "created_at": datetime.utcnow()}).inserted_id
        p = DB.merchant_products.insert_one({"title": name + " prod", "merchant_id": str(a), "store_id": str(s), "status": "approved", "city": city,
                                             "end_date": datetime.utcnow() + timedelta(days=10), "created_at": datetime.utcnow()}).inserted_id
        inf = DB.influencers.insert_one({"name": name + " Inf", "city": city, "phone": "98765432%02d" % i, "status": "active",
                                         "created_at": datetime.utcnow()}).inserted_id
        b = DB.merchant_banners.insert_one({"title": name + " banner", "merchant_id": str(a), "city": city, "approval_status": "pending_approval",
                                            "created_at": datetime.utcnow()}).inserted_id
        w[k] = dict(acct=str(a), store=str(s), prod=str(p), inf=str(inf), ban=str(b), city=city)
    mk_user("super", "Super Admin", perms={})
    mk_user("mum", "Mgr", cities=["Mumbai"])
    mk_user("mum-blr", "Mgr", cities=["Mumbai", "Bengaluru"])
    mk_user("nocity", "Mgr", cities=[])
    mk_user("all", "Mgr", cities=["*"])
    mk_user("readonly", "RO", cities=["Mumbai"], perms={"Stores": {"view": True}})
    return w


MODULES = [("accounts", "/admin/accounts", "acct"), ("stores", "/admin/stores", "store"), ("products", "/admin/products", "prod"),
           ("influencers", "/admin/influencers", "inf")]


class TestLists:
    @pytest.mark.parametrize("mod,url,key", MODULES)
    def test_single_city_user_sees_only_that_city(self, world, mod, url, key):
        got = ids(web.get(url, headers=H("mum")), "id" if mod == "products" else "_id")
        assert got == {world["mum"][key]}

    @pytest.mark.parametrize("mod,url,key", MODULES)
    def test_multi_city_user_sees_both_and_not_others(self, world, mod, url, key):
        got = ids(web.get(url, headers=H("mum-blr")), "id" if mod == "products" else "_id")
        assert got == {world["mum"][key], world["blr"][key]}

    @pytest.mark.parametrize("mod,url,key", MODULES)
    def test_super_admin_and_all_cities_are_unrestricted(self, world, mod, url, key):
        for t in ("super", "all"):
            assert len(ids(web.get(url, headers=H(t)), "id" if mod == "products" else "_id")) == 4

    @pytest.mark.parametrize("mod,url,key", MODULES)
    def test_no_city_user_follows_the_existing_policy_and_sees_nothing(self, world, mod, url, key):
        assert ids(web.get(url, headers=H("nocity")), "id" if mod == "products" else "_id") == set()

    def test_banners(self, world):
        assert ids(web.get("/admin/merchant-banners", headers=H("mum"))) == {world["mum"]["ban"]}
        assert ids(web.get("/admin/merchant-banners", headers=H("mum-blr"))) == {world["mum"]["ban"], world["blr"]["ban"]}
        assert len(ids(web.get("/admin/merchant-banners", headers=H("super")))) == 4

    def test_search_respects_the_restriction(self, world):
        assert ids(web.get("/admin/accounts", headers=H("mum"), params={"page": 1, "search": "Bengaluru"}).json() and
                   web.get("/admin/accounts", headers=H("mum"), params={"page": 1, "search": "Bengaluru"})) == set()
        assert len(web.get("/admin/accounts", headers=H("mum"), params={"page": 1, "search": "Biz"}).json()["items"]) == 1
        assert len(web.get("/admin/accounts", headers=H("mum-blr"), params={"page": 1, "search": "Biz"}).json()["items"]) == 2
        assert len(web.get("/admin/accounts", headers=H("super"), params={"page": 1, "search": "Biz"}).json()["items"]) == 4


class TestDirectAccess:
    def test_detail_edit_and_status_of_other_cities_are_denied(self, world):
        o = world["blr"]
        calls = [("GET", f"/admin/accounts/{o['acct']}", None), ("PATCH", f"/admin/accounts/{o['acct']}/status", {"status": "inactive"}),
                 ("GET", f"/admin/stores/{o['store']}", None), ("PUT", f"/admin/stores/{o['store']}", {"store_name": "Hacked"}),
                 ("DELETE", f"/admin/stores/{o['store']}", None),
                 ("PUT", f"/admin/products/{o['prod']}", {"title": "Hacked"}), ("DELETE", f"/admin/products/{o['prod']}", None),
                 ("PUT", f"/admin/influencers/{o['inf']}", {"name": "Hacked"}), ("DELETE", f"/admin/influencers/{o['inf']}", None),
                 ("PUT", f"/admin/merchant-banners/{o['ban']}/approve", {}), ("DELETE", f"/admin/merchant-banners/{o['ban']}", None)]
        for m, url, body in calls:
            r = web.request(m, url, headers=H("mum"), json=body)
            assert r.status_code in (403, 404), (m, url, r.status_code)
        assert DB.stores.find_one({"_id": ObjectId(o["store"])})["store_name"] == "Bengaluru Biz Store"
        assert DB.merchant_products.find_one({"_id": ObjectId(o["prod"])})["title"] == "Bengaluru Biz prod"
        assert DB.influencers.find_one({"_id": ObjectId(o["inf"])})["name"] == "Bengaluru Biz Inf"
        assert DB.accounts.find_one({"_id": ObjectId(o["acct"])})["status"] == "active"
        assert DB.merchant_banners.find_one({"_id": ObjectId(o["ban"])})["approval_status"] == "pending_approval"

    def test_own_city_and_second_assigned_city_are_reachable(self, world):
        assert web.get(f"/admin/stores/{world['mum']['store']}", headers=H("mum")).status_code == 200
        assert web.put(f"/admin/stores/{world['mum']['store']}", headers=H("mum"), json={"store_name": "Renamed"}).status_code == 200
        assert web.get(f"/admin/stores/{world['blr']['store']}", headers=H("mum-blr")).status_code == 200
        assert web.put(f"/admin/influencers/{world['blr']['inf']}", headers=H("mum-blr"), json={"name": "Renamed"}).status_code == 200
        assert web.get(f"/admin/stores/{world['hyd']['store']}", headers=H("mum-blr")).status_code in (403, 404)

    def test_super_admin_reaches_everything(self, world):
        for k in CITIES:
            assert web.get(f"/admin/stores/{world[k]['store']}", headers=H("super")).status_code == 200
            assert web.get(f"/admin/accounts/{world[k]['acct']}", headers=H("super")).status_code == 200

    def test_a_user_without_cities_reaches_nothing(self, world):
        assert web.get(f"/admin/stores/{world['mum']['store']}", headers=H("nocity")).status_code in (403, 404)
        assert web.put(f"/admin/influencers/{world['mum']['inf']}", headers=H("nocity"), json={"name": "x"}).status_code in (403, 404)

    def test_role_permissions_still_apply_inside_the_assigned_city(self, world):
        assert web.get("/admin/stores", headers=H("readonly")).status_code == 200
        assert ids(web.get("/admin/stores", headers=H("readonly"))) == {world["mum"]["store"]}
        assert web.put(f"/admin/stores/{world['mum']['store']}", headers=H("readonly"), json={"store_name": "x"}).status_code == 403
        assert web.post("/admin/influencers", headers=H("readonly"), json={"name": "x", "city": "Mumbai", "phone": "9876500001"}).status_code == 403


class TestWritesStayInsideTheCities:
    def test_cannot_create_in_a_foreign_city(self, world):
        r = web.post("/admin/influencers", headers=H("mum"), json={"name": "Foreign", "city": "Bengaluru", "phone": "9876500000"})
        assert r.status_code == 403 and DB.influencers.count_documents({"name": "Foreign"}) == 0
        r = web.post("/admin/stores", headers=H("mum"), json={"merchant_id": world["mum"]["acct"], "store_name": "Foreign", "city": "Bengaluru"})
        assert r.status_code == 403 and DB.stores.count_documents({"store_name": "Foreign"}) == 0

    def test_cannot_move_a_record_out_of_the_cities(self, world):
        r = web.put(f"/admin/stores/{world['mum']['store']}", headers=H("mum"), json={"city": "Bengaluru"})
        assert r.status_code == 403 and DB.stores.find_one({"_id": ObjectId(world["mum"]["store"])})["city"] == "Mumbai"
        r = web.put(f"/admin/influencers/{world['mum']['inf']}", headers=H("mum"), json={"city": "Bengaluru"})
        assert r.status_code == 403 and DB.influencers.find_one({"_id": ObjectId(world["mum"]["inf"])})["city"] == "Mumbai"
        r = web.put(f"/admin/products/{world['mum']['prod']}", headers=H("mum"), json={"city": "Bengaluru", "logo_url": ""})
        assert r.status_code == 403 and DB.merchant_products.find_one({"_id": ObjectId(world["mum"]["prod"])})["city"] == "Mumbai"

    def test_can_move_between_two_assigned_cities(self, world):
        assert web.put(f"/admin/influencers/{world['mum']['inf']}", headers=H("mum-blr"), json={"city": "Bengaluru"}).status_code == 200
        assert DB.influencers.find_one({"_id": ObjectId(world["mum"]["inf"])})["city"] == "Bengaluru"


class TestBackwardCompatibility:
    def test_existing_users_keep_the_cities_they_already_had(self, world):
        # a user stored the way old releases stored it (cities only, no country / whatsapp / city fields)
        DB.dashboard_users.insert_one({"token": "old", "status": "active", "full_name": "old", "mobile": "9555555555",
                                       "role_id": DB.dashboard_roles.find_one({"role_name": "Mgr"})["_id"], "assigned_cities": ["Ballari"],
                                       "last_active_at": datetime.utcnow()})
        assert ids(web.get("/admin/stores", headers=H("old"))) == {world["bal"]["store"]}
        assert ids(web.get("/admin/influencers", headers=H("old"))) == {world["bal"]["inf"]}
