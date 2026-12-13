"""Mandatory app-update policy: public endpoint, admin configuration, audit, numeric comparison, fail-open safety.
Sorts late on purpose (shares the fake `database` with the other suites)."""
import sys

import pytest
from fastapi.testclient import TestClient

import server
from services import app_version_policy as AV

fake = sys.modules["database"].db
c = TestClient(server.app)
SA, LOW, NOPERM = {"Authorization": "Bearer sa"}, {"Authorization": "Bearer low"}, {"Authorization": "Bearer none"}
PLAY = "https://play.google.com/store/apps/details?id=com.offro.app"
STORE = "https://apps.apple.com/in/app/offro/id1234567890"


@pytest.fixture(autouse=True)
def _world():
    for col in (AV.POLICY, AV.AUDIT, "dashboard_users", "dashboard_roles"):
        fake[col].delete_many({})
    sa = fake.dashboard_roles.insert_one({"role_name": "Super Admin", "permissions": {}}).inserted_id
    ro = fake.dashboard_roles.insert_one({"role_name": "Viewer", "permissions": {"Settings": {"view": True}}}).inserted_id
    no = fake.dashboard_roles.insert_one({"role_name": "Nobody", "permissions": {}}).inserted_id
    for tok, rid, nm in (("sa", sa, "Asha Admin"), ("low", ro, "Vik Viewer"), ("none", no, "Nobody")):
        fake.dashboard_users.insert_one({"token": tok, "status": "active", "full_name": nm, "mobile": "9" + tok, "role_id": rid})
    yield


def body(**o):
    b = {"latest_version": "1.1.7", "latest_build": 76, "min_version": "1.1.6", "min_build": 75, "store_url": PLAY,
         "message": "Please update OffrO.", "enforce": True, "store_confirmed": True}
    b.update(o)
    return b


def put(platform="android", headers=SA, **o):
    return c.put("/admin/app-version/" + platform, json=body(**o), headers=headers)


# ── numeric comparison ─────────────────────────────────────────────────────
def test_versions_compare_numerically_not_as_text():
    assert AV.version_tuple("1.1.10") > AV.version_tuple("1.1.9")
    assert AV.version_tuple("1.10.0") > AV.version_tuple("1.9.9")
    assert AV.version_tuple("1.1") == AV.version_tuple("1.1.0")
    for bad in ("", "abc", "1..2", "1.2.x", "v1.2", None, 5, "1.2.3.4.5", "-1.2"):
        assert AV.version_tuple(bad) is None


@pytest.mark.parametrize("installed,build,blocked", [
    ("1.1.6", 75, False),      # equal to the minimum: works
    ("1.1.5", 74, False),      # (min is 1.1.6 in the first case below; see next test for 1.1.7)
])
def test_is_blocked_basic(installed, build, blocked):
    pol = {"enforce": True, "min_version": "1.1.5", "min_build": 70}
    assert AV.is_blocked(pol, installed, build) is blocked


def test_is_blocked_matrix():
    pol = {"enforce": True, "min_version": "1.1.7", "min_build": 76}
    assert AV.is_blocked(pol, "1.1.6", 99) is True          # older version, even with a big build
    assert AV.is_blocked(pol, "1.1.7", 75) is True          # same version, older build
    assert AV.is_blocked(pol, "1.1.7", 76) is False
    assert AV.is_blocked(pol, "1.1.8", 1) is False          # newer version always passes
    assert AV.is_blocked(pol, "1.2.0", 1) is False
    assert AV.is_blocked(pol, "1.1.10", 1) is False        # 1.1.10 > 1.1.7 (not a text comparison)
    assert AV.is_blocked(pol, "1.0.99", 500) is True
    assert AV.is_blocked({**pol, "enforce": False}, "0.0.1", 1) is False     # switched off
    assert AV.is_blocked({}, "0.0.1", 1) is False and AV.is_blocked(None, "0.0.1", 1) is False
    assert AV.is_blocked(pol, "garbage", 1) is False        # unreadable installed version never locks anyone out
    assert AV.is_blocked({**pol, "min_version": "oops"}, "1.0.0", 1) is False


# ── public endpoint ────────────────────────────────────────────────────────
def test_public_policy_default_is_not_enforced():
    r = c.get("/app-version/policy?platform=android")
    assert r.status_code == 200
    b = r.json()
    assert b["enforce"] is False and b["platform"] == "android"
    assert r.headers["cache-control"] == "no-store"


def test_public_policy_exposes_only_what_the_app_needs():
    put()
    b = c.get("/app-version/policy?platform=android").json()
    assert set(b) == {"platform", "enforce", "min_version", "min_build", "store_url", "message"}
    assert b["min_version"] == "1.1.6" and b["min_build"] == 75 and b["store_url"] == PLAY and b["enforce"] is True
    text = str(b)
    assert "Asha" not in text and "updated_by" not in text and "latest" not in text


def test_public_policy_needs_no_login_and_validates_platform():
    assert c.get("/app-version/policy?platform=android").status_code == 200
    assert c.get("/app-version/policy?platform=windows").status_code == 400
    assert c.get("/app-version/policy").status_code == 422


def test_android_and_ios_are_independent():
    assert put("android", min_version="1.1.6").status_code == 200
    assert put("ios", min_version="1.1.2", latest_version="1.1.7", store_url=STORE).status_code == 200
    a = c.get("/app-version/policy?platform=android").json()
    i = c.get("/app-version/policy?platform=ios").json()
    assert a["min_version"] == "1.1.6" and i["min_version"] == "1.1.2" and i["store_url"] == STORE
    # changing one leaves the other untouched
    assert put("android", min_version="1.1.7", latest_build=80, min_build=80).status_code == 200
    assert c.get("/app-version/policy?platform=ios").json()["min_version"] == "1.1.2"
    assert [e["platform"] for e in c.get("/admin/app-version/audit", headers=SA).json()["items"]].count("ios") == 1


# ── admin permissions ──────────────────────────────────────────────────────
def test_admin_endpoints_need_the_right_permissions():
    assert c.get("/admin/app-version").status_code == 401
    assert c.put("/admin/app-version/android", json=body()).status_code == 401
    assert c.get("/admin/app-version", headers=NOPERM).status_code == 403
    assert c.get("/admin/app-version", headers=LOW).status_code == 200          # view-only role can read
    assert c.put("/admin/app-version/android", json=body(), headers=LOW).status_code == 403
    assert c.put("/admin/app-version/android", json=body(), headers=NOPERM).status_code == 403
    assert fake[AV.POLICY].count_documents({}) == 0 and fake[AV.AUDIT].count_documents({}) == 0


# ── validation ─────────────────────────────────────────────────────────────
@pytest.mark.parametrize("over", [
    {"min_version": "1.x"}, {"min_version": ""}, {"min_version": "1.1.6.4.4"}, {"latest_version": "abc"}, {"latest_version": ""},
    {"min_build": -1}, {"min_build": "abc"}, {"latest_build": 10 ** 9}, {"min_build": 1.5 if False else "1.5"},
    {"store_url": ""}, {"store_url": "http://play.google.com/x"}, {"store_url": "https://evil.example/play.google.com"},
    {"store_url": "https://apps.apple.com/in/app/offro/id1"}, {"store_url": "javascript:alert(1)"},
    {"enforce": "yes"}, {"enforce": None}, {"message": 5}, {"message": "x" * 301}, {"message": "bad\x00text"},
])
def test_invalid_values_are_rejected_and_nothing_is_saved(over):
    r = put(**over)
    assert r.status_code == 400, (over, r.text)
    assert fake[AV.POLICY].count_documents({}) == 0 and fake[AV.AUDIT].count_documents({}) == 0


def test_unknown_field_platform_and_body_rejected():
    assert c.put("/admin/app-version/android", json=body(admin=True), headers=SA).status_code == 400
    assert put("windows").status_code == 400
    assert c.put("/admin/app-version/android", json=["x"], headers=SA).status_code == 422


def test_ios_needs_an_apple_link_and_android_a_play_link():
    assert put("ios", store_url=PLAY).status_code == 400
    assert put("android", store_url=STORE).status_code == 400
    assert put("ios", store_url=STORE).status_code == 200


def test_never_require_a_version_that_is_not_published():
    assert put(min_version="1.1.8").status_code == 400                         # above latest 1.1.7
    assert put(min_version="1.1.7", min_build=77).status_code == 400           # same version, build above latest 76
    assert put(min_version="1.1.7", min_build=76).status_code == 200
    assert put(latest_version="", min_version="1.0.0").status_code == 400      # latest must be known when enforcing
    assert c.get("/app-version/policy?platform=android").json()["min_version"] == "1.1.7"


def test_enforcing_needs_store_confirmation():
    r = put(store_confirmed=False)
    assert r.status_code == 400 and r.json()["detail"]["code"] == "store_not_confirmed"
    assert put(store_confirmed=True).status_code == 200
    # editing only the message of an already enforced policy needs no new confirmation
    assert put(store_confirmed=False, message="New wording").status_code == 200
    # raising the minimum does
    assert put(store_confirmed=False, latest_version="1.1.8", min_version="1.1.7", min_build=0).status_code == 400
    assert put(store_confirmed=True, latest_version="1.1.8", min_version="1.1.7", min_build=0).status_code == 200


def test_switching_enforcement_off_needs_nothing_and_can_keep_values():
    put()
    r = put(enforce=False, store_confirmed=False)
    assert r.status_code == 200
    b = c.get("/app-version/policy?platform=android").json()
    assert b["enforce"] is False and b["min_version"] == "1.1.6"
    assert AV.is_blocked(b, "0.0.1", 1) is False


def test_message_is_trimmed_and_defaults():
    put(message="   Please   update\n now  ")
    assert c.get("/app-version/policy?platform=android").json()["message"] == "Please update now"
    put(message="   ", store_confirmed=False)
    assert c.get("/app-version/policy?platform=android").json()["message"] == AV.DEFAULT_MESSAGE


# ── audit ──────────────────────────────────────────────────────────────────
def test_audit_records_admin_platform_before_after_and_time():
    put(min_version="1.1.5", min_build=70)
    put(min_version="1.1.7", min_build=76, latest_build=76)
    items = c.get("/admin/app-version/audit?platform=android", headers=SA).json()["items"]
    assert len(items) == 2
    last = items[0]
    assert last["platform"] == "android" and last["admin"]["name"] == "Asha Admin" and last["at"].endswith("Z")
    assert last["before"]["min_version"] == "1.1.5" and last["before"]["min_build"] == 70
    assert last["after"]["min_version"] == "1.1.7" and last["after"]["min_build"] == 76
    assert "min_version" in last["changed"]


def test_unchanged_save_writes_no_audit_and_is_reported():
    put()
    r = put()
    assert r.status_code == 200 and r.json()["changed"] is False
    assert fake[AV.AUDIT].count_documents({}) == 1


def test_audit_failure_refuses_the_change(monkeypatch):
    class Boom:
        def insert_one(self, *a, **k):
            raise RuntimeError("db down")
    real = AV.db
    monkeypatch.setattr(AV, "db", type("D", (), {"__getitem__": lambda s, k: Boom() if k == AV.AUDIT else real[k]})())
    assert put().status_code == 503
    assert fake[AV.POLICY].count_documents({}) == 0


def test_audit_requires_view_permission():
    assert c.get("/admin/app-version/audit").status_code == 401
    assert c.get("/admin/app-version/audit", headers=NOPERM).status_code == 403
    assert c.get("/admin/app-version/audit", headers=LOW).status_code == 200


# ── fail open ──────────────────────────────────────────────────────────────
def test_backend_trouble_is_a_plain_error_not_a_lock(monkeypatch):
    monkeypatch.setattr(AV, "public_view", lambda p: (_ for _ in ()).throw(RuntimeError("db down")))
    r = c.get("/app-version/policy?platform=android")
    assert r.status_code == 503         # the app fails open on any non-200 answer
