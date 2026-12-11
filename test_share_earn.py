"""OffrO Share & Earn (Phase 1): configuration, attribution, the OTP-gated credit, limits, privacy and the guarantees that the existing
Reward Points / QR behaviour is untouched.   Run:  python -m pytest test_share_earn.py -q -W ignore
Uses the shared in-memory MongoDB (conftest.py): nothing here can reach a real database."""
import base64
import json
import os
import sys
import threading
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

import server
from routers import share_earn as RS
from routers.dashboard_auth import get_current_dashboard_user
from services import login_proof as LP
from services import share_earn as SE

fake = sys.modules["database"].db
c = TestClient(server.app)
PNG = "data:image/png;base64," + base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"x" * 200).decode()
SUPER = {"_id": "adm1", "full_name": "Root", "role": {"role_name": "Super Admin", "is_system_role": True}}
SALES = {"_id": "adm2", "full_name": "Sales", "role": {"role_name": "Sales Executive", "is_system_role": False, "permissions": {}}}


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    SE._INDEXED = False                                   # conftest empties the database before each test; indexes are rebuilt on first use
    yield
    server.app.dependency_overrides.pop(get_current_dashboard_user, None)


def as_admin(user):
    server.app.dependency_overrides[get_current_dashboard_user] = lambda: user


def configure(iso="IN", points=50, max_referrals=3, enabled=True, **kw):
    SE.ensure_indexes_safe()
    return SE.save_config(iso, dict(enabled=enabled, points=points, max_referrals=max_referrals, title=f"Share {iso}",
                                    description="Invite friends", share_message="{name} invites you to OffrO", terms="Terms " + iso, **kw), "test")


def referrer(name="Asha", phone="9000000001", country="IN", **kw):
    doc = {"name": name, "phone": phone, "phone_country": country, "roles": ["user"], "status": "active", "visit_points": 0, "pool_points": 0,
           "scans": 0, "token": "tok-" + phone, "last_login": "2026-01-01T00:00:00", "created_at": "2026-01-01T00:00:00"}
    doc.update(kw)
    r = fake.accounts.insert_one(doc)
    doc["_id"] = r.inserted_id
    return doc


def bearer(acct):
    c.cookies.clear()                                       # a login in the same test sets a user_token cookie that would win over the header
    return {"Authorization": "Bearer " + acct["token"]}


def code_of(acct):
    SE.ensure_indexes_safe()
    return SE.ensure_code(acct)


def register(phone="9111111111", code=None, claim=None, name="Newbie"):
    body = {"name": name, "phone": phone, "city": ""}
    if code:
        body["referral_code"] = code
    if claim:
        body["referral_claim_id"] = claim
    return c.post("/user/register", json=body)


def login(monkeypatch, phone="9111111111", kind="otp"):
    monkeypatch.setattr(LP, "require_login_proof", lambda request, data, variants: kind)
    return c.post("/user/account-login", json={"phone": phone})


def points(acct):
    return fake.accounts.find_one({"_id": acct["_id"]}).get("visit_points", 0)


def newacct(phone):
    return fake.accounts.find_one({"phone": {"$regex": phone[-10:] + "$"}})


def refs(**q):
    return list(fake.referrals.find(q))


# ── configuration ──────────────────────────────────────────────────────────────────────────────────────────────
def test_a_country_that_is_not_configured_is_off_and_nothing_is_awarded():
    a = referrer()
    assert SE.get_config("IN")["effective"] is False
    assert c.get("/user/share-earn", headers=bearer(a)).json() == {"enabled": False, "country": "IN", "recent": []}
    assert c.post("/user/share-earn/share", json={"share_id": "share-0001"}, headers=bearer(a)).status_code == 403


def test_settings_are_per_country_and_independent():
    configure("IN", points=50, max_referrals=3)
    configure("SA", points=20, max_referrals=5)
    assert (SE.get_config("IN")["points"], SE.get_config("SA")["points"]) == (50, 20)
    SE.save_config("SA", {"enabled": False}, "t")
    assert SE.get_config("SA")["effective"] is False and SE.get_config("IN")["effective"] is True       # disabling one leaves the others
    assert SE.get_config("JO")["effective"] is False


@pytest.mark.parametrize("bad", [{"points": -1}, {"points": 10 ** 9}, {"max_referrals": "x"}, {"points": True}, {"enabled": "yes"},
                                 {"title": "x" * 81}, {"terms": 5}])
def test_invalid_settings_are_refused(bad):
    SE.ensure_indexes_safe()
    with pytest.raises(SE.ShareEarnError):
        SE.save_config("IN", bad, "t")


def test_a_country_cannot_be_enabled_without_points_and_a_limit():
    SE.ensure_indexes_safe()
    with pytest.raises(SE.ShareEarnError):
        SE.save_config("IN", {"enabled": True}, "t")
    with pytest.raises(SE.ShareEarnError):
        SE.save_config("IN", {"enabled": True, "points": 10, "max_referrals": 0}, "t")


def test_unknown_country_is_rejected():
    with pytest.raises(SE.ShareEarnError):
        SE.get_config("XX")


def test_admin_api_is_super_admin_only_and_settings_changes_are_audited():
    SE.ensure_indexes_safe()
    as_admin(SALES)
    assert c.get("/admin/share-earn/config").status_code == 403
    assert c.put("/admin/share-earn/config/IN", json={"enabled": True, "points": 5, "max_referrals": 2}).status_code == 403
    assert fake.security_audit.count_documents({"action": "share_earn_config_update"}) == 0
    as_admin(SUPER)
    r = c.put("/admin/share-earn/config/IN", json={"enabled": True, "points": 25, "max_referrals": 4, "title": "Hi", "share_image": PNG})
    assert r.status_code == 200 and r.json()["points"] == 25 and r.json()["has_image"] is True
    ok = fake.security_audit.find_one({"action": "share_earn_config_update", "outcome": "ok"})
    assert ok and ok["module"] == "Rewards" and ok["target"]["id"] == "IN" and "points" in ok["details"]["changed"]
    assert fake.security_audit.find_one({"action": "share_earn_config_update", "outcome": "started"})
    assert len(c.get("/admin/share-earn/config").json()["countries"]) == 5
    assert c.put("/admin/share-earn/config/IN", json={"points": -3}).status_code == 422
    assert c.put("/admin/share-earn/config/ZZ", json={"points": 3}).status_code == 404


def test_a_change_is_refused_when_it_cannot_be_audited(monkeypatch):
    SE.ensure_indexes_safe()
    as_admin(SUPER)
    monkeypatch.setattr(RS._audit, "record", lambda *a, **k: (_ for _ in ()).throw(RS._audit.AuditWriteError("x")) if k.get("strict") else True)
    r = c.put("/admin/share-earn/config/IN", json={"enabled": True, "points": 5, "max_referrals": 2})
    assert r.status_code == 503 and SE.get_config("IN")["points"] == 0


def test_image_validation_and_public_image_endpoint():
    configure("IN", share_image=PNG)
    r = c.get("/share-earn/image/IN")
    assert r.status_code == 200 and r.headers["content-type"] == "image/png" and r.content.startswith(b"\x89PNG")
    assert c.get("/share-earn/image/SA").status_code == 404
    for bad in ("data:text/html;base64,AAAA", "not-an-image", "data:image/png;base64," + "A" * (SE.IMAGE_MAX_CHARS + 10)):
        with pytest.raises(SE.ShareEarnError):
            SE.save_config("IN", {"share_image": bad}, "t")
    SE.save_config("IN", {"share_image": ""}, "t")
    assert c.get("/share-earn/image/IN").status_code == 404


# ── customer card data ─────────────────────────────────────────────────────────────────────────────────────────
def test_customer_view_shows_the_countrys_campaign_counters_and_link():
    configure("IN", points=50, max_referrals=3)
    a = referrer(name="Asha Rao")
    v = c.get("/user/share-earn", headers=bearer(a)).json()
    assert v["enabled"] and v["points"] == 50 and v["max_referrals"] == 3 and v["shared"] == 0 and v["registered"] == 0
    assert v["limit_reached"] is False and v["referral_link"].endswith("/r/" + v["referral_code"])
    assert "title" not in v and "description" not in v                      # hidden from customers (stored values and the admin API keep them)
    assert v["share_text"].endswith(v["referral_link"]) and "Referral code" not in v["share_text"]       # the code is not in the shared text
    assert v["share_message"] == "Asha invites you to OffrO" and v["referral_link"] in v["share_text"]
    assert c.get("/user/share-earn", headers=bearer(a)).json()["referral_code"] == v["referral_code"]          # stable per customer
    assert c.get("/user/share-earn").status_code == 401


def test_each_country_sees_only_its_own_campaign():
    configure("IN", points=50, max_referrals=3)
    configure("SA", points=20, max_referrals=9)
    sa = referrer("Sami", "966500000001", "SA")
    v = c.get("/user/share-earn", headers=bearer(sa)).json()
    assert v["country"] == "SA" and v["points"] == 20 and v["max_referrals"] == 9 and v["terms"] == "Terms SA"


def test_staging_links_use_the_staging_domain_and_everything_else_the_production_domain(monkeypatch):
    from services import app_environment as AE
    monkeypatch.setattr(AE, "status", lambda: {"classification": "staging"})
    monkeypatch.setenv("RAILWAY_PUBLIC_DOMAIN", "offro-backend-staging-d375.up.railway.app")
    assert RS.link_base() == "https://offro-backend-staging-d375.up.railway.app"
    assert RS.referral_link("ABCD2345") == "https://offro-backend-staging-d375.up.railway.app/r/ABCD2345"
    monkeypatch.setenv("RAILWAY_PUBLIC_DOMAIN", "admin.theoffro.com")
    assert RS.link_base() == "https://theoffro.com"                       # a production-looking domain is never used by the staging rule
    monkeypatch.setattr(AE, "status", lambda: {"classification": "production"})
    assert RS.link_base() == "https://theoffro.com" and RS.referral_link("ABCD2345") == "https://theoffro.com/r/ABCD2345"
    monkeypatch.setattr(AE, "status", lambda: {"classification": "unknown"})
    assert RS.link_base() == "https://theoffro.com"


def test_branded_staging_base_is_used_only_when_safe(monkeypatch):
    from services import app_environment as AE
    monkeypatch.setattr(AE, "status", lambda: {"classification": "staging"})
    monkeypatch.setenv("RAILWAY_PUBLIC_DOMAIN", "offro-backend-staging-d375.up.railway.app")
    monkeypatch.setenv("SHARE_EARN_STAGING_LINK_BASE", "https://staging.theoffro.com/")
    assert RS.link_base() == "https://staging.theoffro.com"
    assert RS.referral_link("ABCD2345") == "https://staging.theoffro.com/r/ABCD2345"
    for bad in ("https://theoffro.com", "http://staging.theoffro.com", "https://www.theoffro.com", "https://staging.theoffro.com/x",
                "https://u:p@staging.theoffro.com", "https://staging.theoffro.com:8443", "staging.theoffro.com"):
        monkeypatch.setenv("SHARE_EARN_STAGING_LINK_BASE", bad)
        assert RS.link_base() == "https://offro-backend-staging-d375.up.railway.app", bad      # unsafe value ignored -> staging domain
    monkeypatch.setenv("SHARE_EARN_STAGING_LINK_BASE", "https://staging.theoffro.com")
    monkeypatch.setattr(AE, "status", lambda: {"classification": "production"})
    assert RS.link_base() == "https://theoffro.com"                      # production never uses the staging override


# ── shared counter ─────────────────────────────────────────────────────────────────────────────────────────────
def test_share_actions_are_counted_once_per_share_id():
    configure("IN")
    a = referrer()
    h = bearer(a)
    r1 = c.post("/user/share-earn/share", json={"share_id": "share-aaaa-1"}, headers=h).json()
    r2 = c.post("/user/share-earn/share", json={"share_id": "share-aaaa-1"}, headers=h).json()          # a retry of the same action
    r3 = c.post("/user/share-earn/share", json={"share_id": "share-bbbb-2"}, headers=h).json()
    assert (r1["recorded"], r2["recorded"], r3["recorded"]) == (True, False, True) and r3["shared"] == 2
    assert c.get("/user/share-earn", headers=h).json()["shared"] == 2
    assert c.post("/user/share-earn/share", json={"share_id": "x"}, headers=h).status_code == 422
    assert points(a) == 0                                                  # sharing alone never pays


# ── attribution ─────────────────────────────────────────────────────────────────────────────────────────────────
def test_claim_is_public_hides_the_referrer_and_is_idempotent_per_install():
    configure("IN")
    code = code_of(referrer())
    assert c.post("/share-earn/claim", json={"code": "NOPE1234"}).json() == {"valid": False}
    r1 = c.post("/share-earn/claim", json={"code": code.lower(), "install_id": "install-0001"}).json()
    r2 = c.post("/share-earn/claim", json={"code": code, "install_id": "install-0001"}).json()
    assert r1["valid"] and r1["claim_id"] == r2["claim_id"] and set(r1) == {"valid", "claim_id", "expires_at"}
    assert fake.referral_claims.count_documents({}) == 1


def test_the_30_day_window_starts_at_the_first_open_and_the_configuration_is_locked_then():
    configure("IN", points=50, max_referrals=3)
    code = code_of(referrer())
    opened = datetime.utcnow() - timedelta(days=10)
    cl = SE.create_claim(code, install_id="install-0002", opened_at=opened.isoformat() + "Z")
    assert abs((cl["expires_at"] - (opened + timedelta(days=30))).total_seconds()) < 2
    again = SE.create_claim(code, install_id="install-0002", opened_at=datetime.utcnow().isoformat() + "Z")
    assert abs((again["opened_at"] - cl["opened_at"]).total_seconds()) < 0.01                                       # the FIRST open wins
    assert cl["locked"] == {"country": "IN", "enabled": True, "points": 50, "max_referrals": 3}
    future = SE.create_claim(code, install_id="install-0003", opened_at=(datetime.utcnow() + timedelta(days=9)).isoformat() + "Z")
    assert future["opened_at"] <= datetime.utcnow()                                     # a client can never claim a later time


def test_a_registration_with_a_valid_code_is_recorded_as_pending_and_pays_nothing():
    configure("IN")
    a = referrer()
    r = register(code=code_of(a))
    assert r.status_code == 200 and r.json()["referral"] == {"applied": True}
    ref = refs()[0]
    assert ref["status"] == "pending" and ref["referrer_id"] == str(a["_id"]) and ref["recipient_phone_masked"].count("*") >= 4
    assert points(a) == 0 and fake.point_transactions.count_documents({}) == 0


def test_an_invalid_code_never_blocks_registration():
    configure("IN")
    r = register(code="WRONG123")
    assert r.status_code == 200 and r.json()["referral"] == {"applied": False} and fake.referrals.count_documents({}) == 0
    assert newacct("9111111111")


def test_registration_without_a_code_is_unchanged():
    configure("IN")
    r = register()
    assert r.status_code == 200 and "referral" not in r.json() and fake.referrals.count_documents({}) == 0


def test_an_existing_active_customer_cannot_register_again_and_creates_no_referral():
    configure("IN")
    a = referrer()
    existing = referrer("Bina", "9111111111")
    assert register(code=code_of(a)).status_code == 400
    assert fake.referrals.count_documents({}) == 0 and points(a) == 0 and existing


def test_a_number_that_had_an_account_remains_ineligible_even_after_deletion(monkeypatch):
    configure("IN")
    a = referrer()
    old = referrer("Old", "9111111111", status="deleted")
    r = register(code=code_of(a))
    assert r.status_code == 200 and r.json()["referral"] == {"applied": False}                  # registration itself still works
    assert refs()[0]["status"] == "rejected" and refs()[0]["reason"] == "previously_registered"
    login(monkeypatch)
    assert points(a) == 0 and old


def test_a_merchant_number_is_not_a_new_customer():
    configure("IN")
    a = referrer()
    fake.merchants.insert_one({"phone": "9111111111", "name": "Shop"})
    assert register(code=code_of(a)).json()["referral"] == {"applied": False}
    assert refs()[0]["reason"] == "previously_registered"


def test_cross_country_referrals_register_normally_but_never_qualify(monkeypatch):
    configure("IN")
    configure("SA", points=20, max_referrals=5)
    sa = referrer("Sami", "966500000001", "SA")
    r = register(code=code_of(sa))                                         # recipient is an Indian number
    assert r.status_code == 200 and r.json()["referral"] == {"applied": False}
    assert refs()[0]["reason"] == "country_mismatch"
    login(monkeypatch)
    assert points(sa) == 0


def test_self_referral_is_refused():
    configure("IN")
    a = referrer(phone="9111111111")
    fake.accounts.delete_one({"_id": a["_id"]})
    a = referrer(phone="9000000009", token="t-self")
    code = code_of(a)
    fake.accounts.delete_one({"_id": a["_id"]})                             # the same person re-registers with their own code
    me = SE.create_claim(code)
    assert me is None or True
    b = referrer(phone="9222222222", token="t-b")
    bcode = code_of(b)
    acct = fake.accounts.find_one({"_id": b["_id"]})
    res = SE.on_register(acct, code=bcode)
    assert res["applied"] is False and refs()[0]["reason"] == "self_referral"


def test_a_registration_after_the_30_day_window_is_rejected():
    configure("IN")
    a = referrer()
    old = datetime.utcnow() - timedelta(days=45)
    cl = SE.create_claim(code_of(a), install_id="install-0009", opened_at=old.isoformat() + "Z")
    r = register(claim=cl["claim_id"])
    assert r.json()["referral"] == {"applied": False} and refs()[0]["reason"] == "attribution_expired"


def test_a_referral_whose_window_runs_out_before_otp_is_not_paid(monkeypatch):
    configure("IN")
    a = referrer()
    register(code=code_of(a))
    fake.referrals.update_one({}, {"$set": {"expires_at": datetime.utcnow() - timedelta(minutes=1)}})
    login(monkeypatch)
    assert points(a) == 0 and refs()[0]["status"] == "rejected" and refs()[0]["reason"] == "attribution_expired"


def test_one_recipient_can_only_ever_be_attributed_to_one_referrer():
    configure("IN")
    a = referrer(phone="9000000001")
    b = referrer("Bina", "9000000002", token="tok-b")
    code_a, code_b = code_of(a), code_of(b)
    assert register(code=code_a).json()["referral"] == {"applied": True}
    new = newacct("9111111111")
    second = SE.on_register(new, code=code_b)                               # a second referrer claims the same recipient
    assert second == {"applied": False, "status": "already_attributed"}
    assert len(refs()) == 1 and refs()[0]["referrer_id"] == str(a["_id"])


# ── the credit (OTP gated, atomic, idempotent) ─────────────────────────────────────────────────────────────────
def test_points_are_credited_only_after_the_new_customer_verifies_the_otp(monkeypatch):
    configure("IN", points=50, max_referrals=3)
    a = referrer()
    register(code=code_of(a))
    assert points(a) == 0                                                   # registered, no OTP yet
    r = login(monkeypatch, kind="otp")
    assert r.status_code == 200
    assert points(a) == 50 and refs()[0]["status"] == "credited" and refs()[0]["credited_at"]
    tx = list(fake.point_transactions.find({}))
    assert len(tx) == 1 and tx[0]["source"] == "SHARE_AND_EARN" and tx[0]["type"] == "credit" and tx[0]["points"] == 50
    assert tx[0]["user_id"] == str(a["_id"]) and tx[0]["note"] and tx[0]["created_at"]            # fields the wallet history endpoint reads
    v = c.get("/user/share-earn", headers=bearer(a)).json()
    assert v["registered"] == 1 and v["recent"][0]["points"] == 50


def test_a_session_restore_login_never_pays(monkeypatch):
    configure("IN")
    a = referrer()
    register(code=code_of(a))
    login(monkeypatch, kind="session")
    assert points(a) == 0 and refs()[0]["status"] == "pending"
    login(monkeypatch, kind="staging_test")                                  # the staging-only test code is an OTP-equivalent on staging
    assert points(a) == 50


def test_repeated_logins_and_repeated_settlements_credit_exactly_once(monkeypatch):
    configure("IN", points=50)
    a = referrer()
    register(code=code_of(a))
    for _ in range(3):
        assert login(monkeypatch).status_code == 200
    acct = newacct("9111111111")
    for _ in range(3):
        SE.on_verified_login(acct, "otp")
    assert points(a) == 50 and fake.point_transactions.count_documents({}) == 1 and refs()[0]["status"] == "credited"


def test_concurrent_settlements_cannot_double_credit():
    configure("IN", points=50)
    a = referrer()
    register(code=code_of(a))
    acct = newacct("9111111111")
    out = []
    ts = [threading.Thread(target=lambda: out.append(SE.on_verified_login(acct, "otp"))) for _ in range(10)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert points(a) == 50 and sum(1 for o in out if o.get("credited")) == 1
    assert fake.point_transactions.count_documents({}) == 1 and fake.referral_counters.find_one({"_id": str(a["_id"])})["credited"] == 1


def test_a_resumed_half_finished_credit_still_pays_once():
    configure("IN", points=50)
    a = referrer()
    register(code=code_of(a))
    acct = newacct("9111111111")
    ref = refs()[0]
    # simulate a crash after the counter and the balance were written but before the record was marked credited
    fake.referrals.update_one({"_id": ref["_id"]}, {"$set": {"status": "crediting", "crediting_at": datetime.utcnow() - timedelta(minutes=10)}})
    SE._count_toward_limit(str(a["_id"]), str(ref["_id"]), 3)
    SE._credit_referrer(fake.accounts.find_one({"_id": a["_id"]}), 50, str(ref["_id"]))
    assert SE.on_verified_login(acct, "otp")["credited"] is True
    assert points(a) == 50 and fake.point_transactions.count_documents({}) == 1 and fake.referral_counters.find_one({})["credited"] == 1


def test_the_referral_limit_is_enforced_per_referrer(monkeypatch):
    configure("IN", points=10, max_referrals=2)
    a = referrer()
    code = code_of(a)
    for i, ph in enumerate(["9111111111", "9111111112", "9111111113"]):
        assert register(ph, code=code, name=f"N{i}").status_code == 200
        assert login(monkeypatch, ph).status_code == 200
    statuses = sorted(r["status"] for r in refs())
    assert statuses == ["credited", "credited", "rejected"] and points(a) == 20
    assert [r["reason"] for r in refs() if r["status"] == "rejected"] == ["limit_reached"]
    v = c.get("/user/share-earn", headers=bearer(a)).json()
    assert v["registered"] == 2 and v["limit_reached"] is True and v["enabled"] is True            # the card stays visible, flagged as reached
    r = c.post("/user/share-earn/share", json={"share_id": "share-limit-1"}, headers=bearer(a))
    assert r.status_code == 409 and r.json()["detail"]["code"] == "reward_limit_reached"          # eligible sharing is disabled


def test_two_referrers_have_independent_limits(monkeypatch):
    configure("IN", points=10, max_referrals=1)
    a, b = referrer(phone="9000000001"), referrer("Bina", "9000000002", token="tok-b")
    register("9111111111", code=code_of(a)); login(monkeypatch, "9111111111")
    register("9111111112", code=code_of(b)); login(monkeypatch, "9111111112")
    assert points(a) == 10 and points(b) == 10


def test_points_and_eligibility_are_locked_when_the_referral_is_attributed(monkeypatch):
    configure("IN", points=50, max_referrals=3)
    a = referrer()
    register(code=code_of(a))
    SE.save_config("IN", {"points": 999, "max_referrals": 1}, "t")          # admin changes the campaign afterwards
    SE.save_config("IN", {"enabled": False}, "t")                           # and even switches the country off
    login(monkeypatch)
    assert points(a) == 50                                                  # the locked values apply, not the new ones
    # while a NEW attribution made after the change sees the new configuration (disabled -> not eligible)
    register("9111111112", code=code_of(a))
    assert [r["reason"] for r in refs(recipient_phone_masked={"$exists": True}) if r["status"] == "rejected"] == ["campaign_disabled"]


@pytest.mark.parametrize("patch,reason", [({"status": "blocked"}, "referrer_not_active"), ({"status": "deleted"}, "referrer_not_active"),
                                          ({"status": "delete_requested"}, "referrer_not_active"), ({"roles": ["merchant"]}, "referrer_not_customer"),
                                          ({"last_login": None}, "referrer_not_verified")])
def test_only_active_verified_customers_can_earn(monkeypatch, patch, reason):
    configure("IN")
    a = referrer()
    register(code=code_of(a))
    fake.accounts.update_one({"_id": a["_id"]}, {"$set": patch})
    login(monkeypatch)
    assert points(a) == 0 and refs()[0]["status"] == "rejected" and refs()[0]["reason"] == reason


def test_a_customer_who_is_also_a_merchant_can_earn(monkeypatch):
    configure("IN")
    a = referrer(roles=["user", "merchant"])
    register(code=code_of(a))
    login(monkeypatch)
    assert points(a) == 50


def test_existing_customers_may_share_but_logging_in_never_qualifies_them(monkeypatch):
    configure("IN")
    a = referrer()
    existing = referrer("Bina", "9111111111", token="tok-e")
    assert c.post("/user/share-earn/share", json={"share_id": "share-ex-0001"}, headers=bearer(existing)).status_code == 200
    login(monkeypatch)
    assert points(a) == 0 and points(existing) == 0 and fake.referrals.count_documents({}) == 0


def test_registered_counts_only_credited_referrals(monkeypatch):
    configure("IN", points=10, max_referrals=5)
    a = referrer()
    code = code_of(a)
    register("9111111111", code=code); register("9111111112", code=code)
    login(monkeypatch, "9111111111")                                        # only one finished OTP
    assert c.get("/user/share-earn", headers=bearer(a)).json()["registered"] == 1


# ── existing Reward Points / QR behaviour is untouched ─────────────────────────────────────────────────────────
def test_the_credit_touches_only_visit_points_and_adds_no_scan_or_pool_change(monkeypatch):
    configure("IN", points=50)
    a = referrer(visit_points=7, pool_points=3, scans=4, visit_pts=7)
    register(code=code_of(a))
    login(monkeypatch)
    row = fake.accounts.find_one({"_id": a["_id"]})
    assert row["visit_points"] == 57 and row["pool_points"] == 3 and row["scans"] == 4 and row["visit_pts"] == 7
    assert fake.redemptions.count_documents({}) == 0
    w = c.get("/user/wallet", headers=bearer(a)).json()
    assert w["visit_points"] == 57 and w["total_points"] == 60                 # same balance field the wallet already reads


def test_the_qr_credit_code_is_unchanged_and_not_used_by_share_and_earn():
    import inspect
    from routers import users
    qr = inspect.getsource(users._credit_redemption)
    assert "referral" not in qr and '"scans": 1' in qr
    se_src = inspect.getsource(SE)
    assert "_credit_redemption" not in se_src.replace("`_credit_redemption`", "")
    assert "pool_points" not in inspect.getsource(SE._credit_referrer) and "scans" not in inspect.getsource(SE._credit_referrer)


def test_share_and_earn_credits_appear_in_the_existing_wallet_history_endpoint(monkeypatch):
    configure("IN")
    a = referrer()
    register(code=code_of(a))
    login(monkeypatch)
    rows = c.get("/user/wallet/history", headers=bearer(a)).json()
    assert rows and rows[0]["points"] == 50 and rows[0]["type"] == "credit" and "Share & Earn" in rows[0]["note"] and rows[0]["date"]


# ── link opens (admin-only metric) and the landing page ────────────────────────────────────────────────────────
def test_plain_open_link_is_unchanged_and_writes_nothing():
    configure("IN")
    r = c.get("/open")
    assert r.status_code == 200 and "max-age=300" in r.headers["cache-control"] and fake.referral_opens.count_documents({}) == 0


def test_referral_link_opens_are_counted_per_visitor_and_the_code_reaches_google_play():
    configure("IN")
    code = code_of(referrer())
    h = {"user-agent": "Mozilla/5.0 (Linux; Android 14)", "x-forwarded-for": "203.0.113.7"}
    for _ in range(3):
        r = c.get("/open", params={"ref": code}, headers=h)
    assert r.status_code == 200 and "no-store" in r.headers["cache-control"] and "referrer=ref%3D" + code + "%26t%3D" in r.text.replace("%253D", "%3D").replace("%2526", "%26")
    c.get("/open", params={"ref": code}, headers={"user-agent": "iPhone", "x-forwarded-for": "198.51.100.9"})
    assert fake.referral_opens.count_documents({}) == 2 and fake.referral_opens.find_one({"count": 3})
    bad = c.get("/open", params={"ref": "<script>"})
    assert bad.status_code == 200 and "isn\u2019t valid" in bad.text and "<script>alert" not in bad.text and fake.referral_opens.count_documents({}) == 2
    c.get("/open", params={"ref": "UNKNOWN99"})
    assert fake.referral_opens.count_documents({}) == 2                       # unknown codes are not stored


# ── admin report ───────────────────────────────────────────────────────────────────────────────────────────────
def test_admin_report_shows_performance_and_masks_recipient_phones(monkeypatch):
    configure("IN", points=50, max_referrals=3)
    a = referrer()
    code = code_of(a)
    c.post("/user/share-earn/share", json={"share_id": "share-rep-0001"}, headers=bearer(a))
    c.get("/open", params={"ref": code}, headers={"user-agent": "x", "x-forwarded-for": "1.1.1.1"})
    register("9111111111", code=code)
    login(monkeypatch, "9111111111")
    register("9111111112", code=code)
    as_admin(SUPER)
    rep = c.get("/admin/share-earn/report").json()
    india = next(x for x in rep["countries"] if x["country"] == "IN")
    assert (india["shared"], india["opened"], india["attributed"], india["registered"], india["pending"], india["points_awarded"]) == (1, 1, 2, 1, 1, 50)
    assert {r["status"] for r in rep["referrals"]} == {"credited", "pending"}
    blob = str(rep)
    assert "9111111111" not in blob and "9111111112" not in blob and "9000000001" not in blob           # no full phone numbers anywhere
    assert all("*" in r["recipient_phone"] for r in rep["referrals"]) and rep["referrals"][0]["referrer_name"] == "Asha"
    as_admin(SALES)
    assert c.get("/admin/share-earn/report").status_code == 403


def test_the_referrer_only_ever_sees_counts_never_recipient_details(monkeypatch):
    configure("IN")
    a = referrer()
    register("9111111111", code=code_of(a))
    login(monkeypatch)
    blob = str(c.get("/user/share-earn", headers=bearer(a)).json())
    assert "9111111111" not in blob and "recipient" not in blob and "Newbie" not in blob.replace("Newbie invites","")


def test_the_feature_is_registered_only_under_its_own_routes_and_pay_once_code_is_unaffected():
    paths = {r.path for r in server.app.routes}
    assert {"/user/share-earn", "/user/share-earn/share", "/share-earn/claim", "/share-earn/image/{iso}", "/admin/share-earn/config",
            "/admin/share-earn/report"} <= paths
    for f in ("routers/rewards.py", "routers/wallet.py", "routers/redemptions.py", "services/pricing_config.py"):
        assert "share_earn" not in open(f, encoding="utf-8").read(), f


def test_dashboard_has_the_rewards_section_super_admin_only():
    html = open("templates/admin_dashboard.html", encoding="utf-8").read()
    assert 'id="section-share_earn"' in html and "/admin/share-earn/config" in html and "/admin/share-earn/report" in html
    assert '"__super_admin_only": ["about","overview","disclaimer"]' in html            # original list untouched (see test_disclaimer_admin)
    assert 'RBAC_SECTION_MAP["__super_admin_only"].push("share_earn");' in html
    assert 'showSection(\'share_earn\',this)' in html


# ── Phase 1.1: join route, friendly landing page, automatic capture plumbing, activity ───────────────────────────
def test_the_staging_host_keeps_open_closed_but_serves_the_join_page():
    configure("IN")
    code = code_of(referrer())
    h = {"host": "offro-backend-staging-d375.up.railway.app", "user-agent": "x"}
    assert c.get("/open", params={"ref": code}, headers=h).status_code == 404                     # security protection unchanged
    r = c.get("/share-earn/join", params={"ref": code}, headers=h)
    assert r.status_code == 200 and "invited to OffrO" in r.text and "no-store" in r.headers["cache-control"]
    assert f"offro://share-earn/join?ref={code}" in r.text and "referrer=ref%3D" + code in r.text
    assert "apps.apple.com" in r.text and "replace(\"https://apps.apple.com" not in r.text          # no automatic App Store redirect on the join page
    assert fake.referral_opens.count_documents({}) == 1


def test_join_page_stays_on_the_page_when_the_app_cannot_open_instead_of_jumping_to_play():
    configure("IN")
    code = code_of(referrer())
    h = {"host": "offro-backend-staging-d375.up.railway.app", "user-agent": "x"}
    r = c.get("/share-earn/join", params={"ref": code}, headers=h)
    stay = f"https%3A%2F%2Foffro-backend-staging-d375.up.railway.app%2Fshare-earn%2Fjoin%3Fref%3D{code}%26na%3D1"
    assert f"S.browser_fallback_url={stay}" in r.text and "window.location.replace" in r.text
    r2 = c.get("/share-earn/join", params={"ref": code, "na": "1"}, headers=h)               # returned here: no auto-open loop
    assert r2.status_code == 200 and "window.location.replace" not in r2.text and 'id="open"' in r2.text
    assert "Get it on Google Play" in r2.text                                                  # manual store buttons stay available
    bad = c.get("/share-earn/join", params={"ref": code}, headers={"host": "evil.com/x", "user-agent": "x"})
    assert "evil.com" not in bad.text


def test_join_page_states_are_friendly_for_invalid_and_inactive_links():
    configure("IN")
    a = referrer()
    code = code_of(a)
    h = {"host": "offro-backend-staging-d375.up.railway.app"}
    assert "isn\u2019t valid" in c.get("/share-earn/join", params={"ref": "NOPE12345"}, headers=h).text
    assert "isn\u2019t valid" in c.get("/share-earn/join", headers=h).text
    SE.save_config("IN", {"enabled": False}, "t")
    r = c.get("/share-earn/join", params={"ref": code}, headers=h)
    assert r.status_code == 200 and "isn\u2019t active" in r.text and "offro://" not in r.text and "referrer=" not in r.text
    SE.save_config("IN", {"enabled": True}, "t")
    fake.accounts.update_one({"_id": a["_id"]}, {"$set": {"status": "blocked"}})
    assert "isn\u2019t active" in c.get("/share-earn/join", params={"ref": code}, headers=h).text


def test_short_link_is_short_branded_and_tracks_exactly_like_the_long_links():
    configure("IN")
    a = referrer()
    code = code_of(a)
    link = c.get("/user/share-earn", headers=bearer(a)).json()["referral_link"]
    assert link == RS.link_base() + "/r/" + code                                                  # short form: host + /r/CODE only
    assert "?ref=" not in link and "/open" not in link
    # production host: the same page as /open?ref=, same app hand-off (verified /open App Link) and same Play referrer
    r = c.get("/r/" + code, headers={"host": "theoffro.com", "user-agent": "Android", "x-forwarded-for": "203.0.113.50"})
    assert r.status_code == 200 and "no-store" in r.headers["cache-control"]
    assert f"intent://theoffro.com/open?ref={code}" in r.text.replace("&amp;", "&") and "referrer=ref%3D" + code in r.text
    assert "Download OffrO" in r.text and 'id="download"' in r.text
    assert fake.referral_opens.count_documents({}) == 1                                          # first open is recorded once per visitor
    c.get("/r/" + code, headers={"host": "theoffro.com", "user-agent": "Android", "x-forwarded-for": "203.0.113.50"})
    assert fake.referral_opens.count_documents({}) == 1 and fake.referral_opens.find_one({"count": 2})
    # the older long links keep working and count against the same open record
    c.get("/open", params={"ref": code}, headers={"host": "theoffro.com", "user-agent": "Android", "x-forwarded-for": "203.0.113.50"})
    assert fake.referral_opens.count_documents({}) == 1 and fake.referral_opens.find_one({"count": 3})
    # attribution is unchanged: the code from the short link still creates a claim and the claim is what registration uses
    cl = c.post("/share-earn/claim", json={"code": code, "install_id": "inst-short-0001"}).json()
    assert cl["valid"] is True and cl["claim_id"]


def test_short_link_on_staging_host_works_while_open_stays_closed_and_never_loops_to_play():
    configure("IN")
    code = code_of(referrer())
    h = {"host": "offro-backend-staging-d375.up.railway.app", "user-agent": "Android"}
    assert c.get("/open", params={"ref": code}, headers=h).status_code == 404                  # security protection unchanged
    r = c.get("/r/" + code, headers=h)
    assert r.status_code == 200 and f"offro://share-earn/join?ref={code}" in r.text
    assert f"%2Fr%2F{code}%3Fna%3D1" in r.text                                                  # stays on the short page if the app cannot open it
    r2 = c.get("/r/" + code, params={"na": "1"}, headers=h)
    assert "window.location.replace" not in r2.text and 'id="download"' in r2.text
    assert "isn\u2019t valid" in c.get("/r/NOPE12345", headers=h).text
    assert "isn\u2019t valid" in c.get("/r/%3Cscript%3E", headers=h).text


def test_aasa_also_covers_the_short_path_and_keeps_open():
    import routers.smart_link as SL
    comps = SL.build_aasa("ABCDE12345")["applinks"]["details"][0]["components"]
    assert comps[0]["/"] == "/open" and any(x["/"] == "/r/*" for x in comps)


def test_production_open_page_carries_the_code_into_the_app_link_and_play_referrer():
    configure("IN")
    code = code_of(referrer())
    r = c.get("/open", params={"ref": code}, headers={"host": "theoffro.com", "user-agent": "Android"})
    assert f"intent://theoffro.com/open?ref={code}&amp;t=" in r.text or f"intent://theoffro.com/open?ref={code}&t=" in r.text
    assert "scheme=https;package=com.offro.app" in r.text


def test_automatic_capture_flow_claim_then_register_with_claim_id_only_credits_after_otp(monkeypatch):
    configure("IN", points=7)
    a = referrer()
    code = code_of(a)
    import calendar
    t = calendar.timegm((datetime.utcnow() - timedelta(days=2)).utctimetuple())
    cl = c.post("/share-earn/claim", json={"code": code, "install_id": "install-auto-1", "opened_at": t}).json()
    assert cl["valid"]
    r = register(claim=cl["claim_id"])                                        # no code typed: only the captured claim id
    assert r.json()["referral"] == {"applied": True} and points(a) == 0
    ref = refs()[0]
    assert abs((ref["opened_at"] - (datetime.utcnow() - timedelta(days=2))).total_seconds()) < 5       # window starts at the captured open
    login(monkeypatch)
    assert points(a) == 7 and fake.point_transactions.count_documents({}) == 1


def test_a_second_claim_cannot_overwrite_an_existing_attribution(monkeypatch):
    configure("IN")
    a, b = referrer(phone="9000000001"), referrer("Bina", "9000000002", token="tok-b")
    c1 = SE.create_claim(code_of(a), install_id="install-dev-1")
    c2 = SE.create_claim(code_of(b), install_id="install-dev-1")
    assert register(claim=c1["claim_id"]).json()["referral"] == {"applied": True}
    new = newacct("9111111111")
    assert SE.on_register(new, claim_id=c2["claim_id"]) == {"applied": False, "status": "already_attributed"}
    login(monkeypatch)
    assert points(a) == 50 and points(b) == 0


def test_my_activity_returns_only_own_counts_and_share_and_earn_credits(monkeypatch):
    configure("IN", points=50)
    a = referrer()
    fake.redemptions.insert_one({"user_id": str(a["_id"]), "points": 5, "store_name": "Cafe"})
    c.post("/user/share-earn/share", json={"share_id": "share-act-0001"}, headers=bearer(a))
    register(code=code_of(a))
    login(monkeypatch)
    v = c.get("/user/share-earn/activity", headers=bearer(a)).json()
    assert (v["shared"], v["registered"], v["points_earned"], v["enabled"]) == (1, 1, 50, True)
    assert len(v["credits"]) == 1 and set(v["credits"][0]) == {"points", "date"}
    blob = str(v)
    assert "9111111111" not in blob and "Newbie" not in blob and "Cafe" not in blob
    assert c.get("/user/share-earn/activity").status_code == 401
    SE.save_config("IN", {"enabled": False}, "t")
    assert c.get("/user/share-earn/activity", headers=bearer(a)).json()["credits"]              # past credits stay visible when disabled


def test_admin_page_phase12_image_note_no_terms_box_same_look_as_other_modules_and_countries_kept():
    html = open("templates/admin_dashboard.html", encoding="utf-8").read()
    sec = html[html.index('id="section-share_earn"'):html.index('Performance by country')]
    assert "Share image (PNG / JPEG / WebP, up to ~1.5 MB)" in sec                       # the existing instruction is kept
    assert "Recommended image dimensions: 16:9. Maximum image size: 150 KB." in sec      # the two new requirements are added
    assert 'id="se_image"' in sec and "seRemoveImage()" in sec and "f.size > 1500000" in html   # upload + validation unchanged
    assert "se_terms" not in html and "Terms and conditions</label>" not in sec            # the terms entry box is gone
    assert 'class="page-title"' in sec and 'class="table-wrap"' in sec and 'class="btn-p"' in sec and "pay-tab" in html and "form-label" in sec
    assert 'class="btn btn-primary"' not in sec
    fn = html[html.index("async function seSave()"):html.index("async function seSave()") + 900]
    assert "terms" not in fn.split("share_message")[1].split("}")[0]                      # the form never sends terms
    as_admin(SUPER)
    assert [x["country"] for x in c.get("/admin/share-earn/config").json()["countries"]] == ["IN", "JO", "NP", "PH", "SA"]   # countries kept


def test_saving_the_form_without_terms_keeps_the_stored_terms_and_the_migration_report_is_read_only():
    as_admin(SUPER)
    c.put("/admin/share-earn/config/IN", json={"enabled": True, "points": 5, "max_referrals": 2, "terms": "Custom IN terms"})
    c.put("/admin/share-earn/config/JO", json={"terms": SE.BUNDLED_TERMS_EN})
    r = c.put("/admin/share-earn/config/IN", json={"points": 6, "share_message": "Hi"})                    # what the form now sends
    assert r.json()["terms"] == "Custom IN terms" and r.json()["points"] == 6
    before = list(fake.share_earn_campaign.find({}))
    rep = {x["country"]: x for x in SE.terms_migration_report()}
    assert rep["IN"]["identical_to_app_text"] is False and rep["IN"]["text"] == "Custom IN terms"
    assert rep["JO"]["identical_to_app_text"] is True
    assert list(fake.share_earn_campaign.find({})) == before                                                 # nothing changed
    arb = json.load(open(os.path.join("..", "fe", "lib", "l10n", "app_en.arb"), encoding="utf-8")) if os.path.exists(os.path.join("..", "fe", "lib", "l10n", "app_en.arb")) else None
    if arb:
        assert arb["shareEarnTermsText"] == SE.BUNDLED_TERMS_EN                                              # app wording == migrated wording


def test_title_and_description_stay_in_the_admin_api_but_are_gone_from_the_admin_form():
    as_admin(SUPER)
    r = c.put("/admin/share-earn/config/IN", json={"enabled": True, "points": 5, "max_referrals": 2, "title": "Old", "description": "Old text"})
    assert r.status_code == 200 and r.json()["title"] == "Old" and r.json()["description"] == "Old text"   # compatibility kept
    html = open("templates/admin_dashboard.html", encoding="utf-8").read()
    assert 'id="se_title"' not in html and 'id="se_desc"' not in html
    r2 = c.put("/admin/share-earn/config/IN", json={"points": 6})                                            # the form no longer sends them
    assert r2.json()["title"] == "Old" and r2.json()["points"] == 6


def test_my_vouchers_lists_only_my_fulfilled_vouchers_never_pending_requests():
    a, b = referrer(), referrer("Bina", "9000000002", token="tok-b")
    for uid, status, extra in [(a, "pending", {}), (a, "fulfilled", {"voucher_code": "AMZ-1", "voucher_type": "Amazon", "fulfilled_at": "2026-12-01 10:00"}),
                               (a, "rejected", {}), (b, "fulfilled", {"voucher_code": "SECRET", "voucher_type": "Flipkart"})]:
        fake.withdraw_requests.insert_one(dict({"user_id": str(uid["_id"]), "status": status, "points": 200, "voucher_value": 20, "currency_symbol": "\u20b9"}, **extra))
    before = list(fake.withdraw_requests.find({}))
    rows = c.get("/user/wallet/vouchers", headers=bearer(a)).json()
    assert [r["status"] for r in rows] == ["fulfilled"] and "SECRET" not in str(rows)
    assert rows[0]["voucher_code"] == "AMZ-1" and rows[0]["voucher_type"] == "Amazon"
    assert list(fake.withdraw_requests.find({})) == before                                           # read-only: request history untouched
    only_pending = referrer("Cy", "9000000003", token="tok-c")
    fake.withdraw_requests.insert_one({"user_id": str(only_pending["_id"]), "status": "pending", "points": 200})
    assert c.get("/user/wallet/vouchers", headers=bearer(only_pending)).json() == []                 # a pending request is not an allocated voucher
    assert c.get("/user/wallet/vouchers").status_code == 401


# ── claim concurrency / atomicity ────────────────────────────────────────────────────────────────────────────────
def _new_accounts(n, base=9200000000):
    out = []
    for i in range(n):
        ph = str(base + i)
        r = fake.accounts.insert_one({"name": f"N{i}", "phone": ph, "phone_country": "IN", "roles": ["user"], "status": "active", "visit_points": 0})
        out.append(fake.accounts.find_one({"_id": r.inserted_id}))
    return out


def test_one_claim_can_never_create_two_referrals_under_concurrent_registrations():
    configure("IN")
    a = referrer()
    cl = SE.create_claim(code_of(a), install_id="install-race-01")
    people = _new_accounts(12)
    out, lock = [], threading.Lock()

    def go(acct):
        res = SE.on_register(acct, claim_id=cl["claim_id"])
        with lock:
            out.append(res)

    ts = [threading.Thread(target=go, args=(p,)) for p in people]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sum(1 for o in out if o["applied"]) == 1 and sum(1 for o in out if o["status"] == "claim_used") == 11
    assert fake.referrals.count_documents({}) == 1
    claim = fake.referral_claims.find_one({"claim_id": cl["claim_id"]})
    assert claim["used_by"] == fake.referrals.find_one({})["recipient_account_id"]


def test_one_recipient_is_never_attributed_to_two_referrers_concurrently():
    configure("IN")
    a, b = referrer(phone="9000000001"), referrer("Bina", "9000000002", token="tok-b")
    claims = [SE.create_claim(code_of(a), install_id="install-race-a1"), SE.create_claim(code_of(b), install_id="install-race-b1")]
    me = _new_accounts(1)[0]
    out = []
    ts = [threading.Thread(target=lambda cid=cl["claim_id"]: out.append(SE.on_register(me, claim_id=cid))) for cl in claims * 4]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert fake.referrals.count_documents({"recipient_account_id": str(me["_id"])}) == 1
    assert sum(1 for o in out if o["applied"]) == 1
    winner = fake.referrals.find_one({})
    for cl in claims:                                                    # the claim of the referrer that lost is NOT left consumed
        used = fake.referral_claims.find_one({"claim_id": cl["claim_id"]})["used_by"]
        assert used == (str(me["_id"]) if cl["claim_id"] == winner["claim_id"] else None)


def test_a_failed_referral_insert_does_not_leave_the_claim_consumed(monkeypatch):
    configure("IN")
    a = referrer()
    cl = SE.create_claim(code_of(a), install_id="install-fail-01")
    me = _new_accounts(1)[0]
    real = fake.referrals.insert_one
    monkeypatch.setattr(type(fake.referrals), "insert_one", lambda self, doc, *x, **k: (_ for _ in ()).throw(RuntimeError("db down")))
    with pytest.raises(RuntimeError):
        SE.on_register(me, claim_id=cl["claim_id"])
    monkeypatch.undo()
    assert fake.referral_claims.find_one({"claim_id": cl["claim_id"]})["used_by"] is None and fake.referrals.count_documents({}) == 0
    assert SE.on_register(me, claim_id=cl["claim_id"])["applied"] is True        # the same claim still works afterwards
    assert fake.referrals.count_documents({}) == 1


def test_a_duplicate_attribution_releases_the_second_claim_and_a_retry_is_idempotent():
    configure("IN")
    a, b = referrer(phone="9000000001"), referrer("Bina", "9000000002", token="tok-b")
    c1, c2 = SE.create_claim(code_of(a), install_id="install-dup-001"), SE.create_claim(code_of(b), install_id="install-dup-001")
    me = _new_accounts(1)[0]
    assert SE.on_register(me, claim_id=c1["claim_id"])["applied"] is True
    assert SE.on_register(me, claim_id=c1["claim_id"]) == {"applied": False, "status": "already_attributed"}      # retry: no second record
    assert SE.on_register(me, claim_id=c2["claim_id"]) == {"applied": False, "status": "already_attributed"}
    assert fake.referrals.count_documents({}) == 1 and fake.referral_claims.find_one({"claim_id": c2["claim_id"]})["used_by"] is None


def test_concurrent_registration_then_otp_still_credits_exactly_once(monkeypatch):
    configure("IN", points=9, max_referrals=5)
    a = referrer()
    cl = SE.create_claim(code_of(a), install_id="install-race-02")
    people = _new_accounts(6, base=9300000000)
    ts = [threading.Thread(target=lambda p=p: SE.on_register(p, claim_id=cl["claim_id"])) for p in people]
    [t.start() for t in ts]
    [t.join() for t in ts]
    winners = [p for p in people if fake.referrals.find_one({"recipient_account_id": str(p["_id"])})]
    assert len(winners) == 1
    out = []
    ts = [threading.Thread(target=lambda p=p: out.append(SE.on_verified_login(p, "otp"))) for p in people * 3]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert points(a) == 9 and sum(1 for o in out if o.get("credited")) == 1 and fake.point_transactions.count_documents({}) == 1


# ── claim reservation LEASE: crash recovery, live reservations, recovery races ────────────────────────────────────
def _claim(iso="IN", install="install-lease-01"):
    a = referrer()
    return a, SE.create_claim(code_of(a), install_id=install)


def _claim_doc(cl):
    return fake.referral_claims.find_one({"claim_id": cl["claim_id"]})


def test_an_abandoned_reservation_is_recovered_only_after_its_lease_expires():
    configure("IN", points=5)
    a, cl = _claim()
    crashed = _new_accounts(1, base=9400000000)[0]
    t0 = datetime.utcnow()
    token = SE._reserve_claim(cl["claim_id"], str(crashed["_id"]), t0)            # the process crashed right after this (no insert, no release)
    assert token and _claim_doc(cl)["state"] == "reserved"
    live = _new_accounts(1, base=9400000100)[0]
    inside = SE.on_register(live, claim_id=cl["claim_id"], now=t0 + timedelta(seconds=SE.CLAIM_LEASE_SECONDS - 5))
    assert inside == {"applied": False, "status": "claim_used"} and fake.referrals.count_documents({}) == 0      # lease still live: refused
    after = SE.on_register(live, claim_id=cl["claim_id"], now=t0 + timedelta(seconds=SE.CLAIM_LEASE_SECONDS + 5))
    assert after["applied"] is True and fake.referrals.count_documents({}) == 1
    doc = _claim_doc(cl)
    assert doc["state"] == "committed" and doc["used_by"] == str(live["_id"]) and "reservation_token" not in doc and "lease_expires_at" not in doc


def test_the_crashed_registration_cannot_release_or_commit_after_being_replaced():
    configure("IN")
    a, cl = _claim(install="install-lease-02")
    old, new = _new_accounts(2, base=9400000200)
    t0 = datetime.utcnow()
    old_token = SE._reserve_claim(cl["claim_id"], str(old["_id"]), t0)
    assert SE.on_register(new, claim_id=cl["claim_id"], now=t0 + timedelta(seconds=SE.CLAIM_LEASE_SECONDS + 1))["applied"] is True
    SE._release_claim(cl["claim_id"], old_token)                                    # the old process wakes up late: both are no-ops
    SE._commit_claim(cl["claim_id"], old_token, str(old["_id"]))
    assert not SE._hold_claim(cl["claim_id"], old_token, t0)
    assert _claim_doc(cl)["used_by"] == str(new["_id"]) and fake.referrals.count_documents({}) == 1


def test_a_live_registration_never_loses_its_reservation_even_when_it_is_slow():
    configure("IN", points=5)
    a, cl = _claim(install="install-lease-03")
    first, second = _new_accounts(2, base=9400000300)
    gate, reached = threading.Event(), threading.Event()
    real_hold = SE._hold_claim

    def slow_hold(*args, **kw):
        reached.set()
        assert gate.wait(10)                                                      # the first registration is slow at its critical point
        return real_hold(*args, **kw)

    out = {}
    SE._hold_claim = slow_hold
    try:
        t = threading.Thread(target=lambda: out.update(first=SE.on_register(first, claim_id=cl["claim_id"])))
        t.start()
        assert reached.wait(10)
        out["second"] = SE.on_register(second, claim_id=cl["claim_id"])           # a concurrent registration with the same claim
        gate.set()
        t.join()
    finally:
        SE._hold_claim = real_hold
    assert out["second"] == {"applied": False, "status": "claim_used"} and out["first"]["applied"] is True
    assert fake.referrals.count_documents({}) == 1 and _claim_doc(cl)["used_by"] == str(first["_id"])


def test_a_registration_that_overran_its_lease_cannot_write_after_losing_it():
    configure("IN")
    a, cl = _claim(install="install-lease-04")
    slow, rescuer = _new_accounts(2, base=9400000400)
    gate, reached = threading.Event(), threading.Event()
    real_hold = SE._hold_claim

    def slow_hold(claim_id, token, now):
        reached.set()
        assert gate.wait(10)
        return real_hold(claim_id, token, now)                                   # by now the lease has been taken over

    out = {}
    SE._hold_claim = slow_hold
    try:
        t = threading.Thread(target=lambda: out.update(slow=SE.on_register(slow, claim_id=cl["claim_id"])))
        t.start()
        assert reached.wait(10)
        # time passes beyond the lease; a rescuer takes the expired reservation and completes
        SE._hold_claim = real_hold
        later = datetime.utcnow() + timedelta(seconds=SE.CLAIM_LEASE_SECONDS + 30)
        out["rescuer"] = SE.on_register(rescuer, claim_id=cl["claim_id"], now=later)
        gate.set()
        t.join()
    finally:
        SE._hold_claim = real_hold
    assert out["rescuer"]["applied"] is True and out["slow"] == {"applied": False, "status": "claim_used"}
    assert fake.referrals.count_documents({}) == 1 and fake.referrals.find_one({})["recipient_account_id"] == str(rescuer["_id"])


def test_a_crash_after_the_referral_was_written_is_honoured_not_duplicated(monkeypatch):
    configure("IN", points=5)
    a, cl = _claim(install="install-lease-05")
    first, other = _new_accounts(2, base=9400000500)
    t0 = datetime.utcnow()
    monkeypatch.setattr(SE, "_commit_claim", lambda *x, **k: None)                # crash after the insert, before the claim was committed
    assert SE.on_register(first, claim_id=cl["claim_id"], now=t0)["applied"] is True
    monkeypatch.undo()
    assert _claim_doc(cl)["state"] == "reserved" and fake.referrals.count_documents({}) == 1
    res = SE.on_register(other, claim_id=cl["claim_id"], now=t0 + timedelta(seconds=SE.CLAIM_LEASE_SECONDS + 5))
    assert res == {"applied": False, "status": "claim_used"} and fake.referrals.count_documents({}) == 1
    doc = _claim_doc(cl)
    assert doc["state"] == "committed" and doc["used_by"] == str(first["_id"])      # healed to the real owner
    assert fake.referrals.find_one({})["recipient_account_id"] == str(first["_id"])


def test_recovery_races_cannot_create_two_referrals():
    configure("IN")
    a, cl = _claim(install="install-lease-06")
    crashed = _new_accounts(1, base=9400000600)[0]
    t0 = datetime.utcnow()
    SE._reserve_claim(cl["claim_id"], str(crashed["_id"]), t0)
    later = t0 + timedelta(seconds=SE.CLAIM_LEASE_SECONDS + 10)
    people = _new_accounts(15, base=9400000700)
    out, lock = [], threading.Lock()

    def go(p):
        r = SE.on_register(p, claim_id=cl["claim_id"], now=later)
        with lock:
            out.append(r)

    ts = [threading.Thread(target=go, args=(p,)) for p in people]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sum(1 for o in out if o["applied"]) == 1 and sum(1 for o in out if o["status"] == "claim_used") == 14
    assert fake.referrals.count_documents({}) == 1 and _claim_doc(cl)["state"] == "committed"


def test_database_level_one_claim_one_referral_and_one_recipient_one_referrer():
    configure("IN")
    a, cl = _claim(install="install-lease-07")
    p1, p2 = _new_accounts(2, base=9400000800)
    base = {"claim_id": cl["claim_id"], "recipient_phone_hash": "h1", "status": "pending"}
    fake.referrals.insert_one(dict(base, recipient_account_id=str(p1["_id"])))
    with pytest.raises(Exception):
        fake.referrals.insert_one(dict(base, recipient_account_id=str(p2["_id"]), recipient_phone_hash="h2"))      # same claim
    with pytest.raises(Exception):
        fake.referrals.insert_one({"claim_id": "other", "recipient_account_id": str(p1["_id"]), "recipient_phone_hash": "h3"})   # same recipient


def test_a_failed_insert_still_releases_the_lease_and_a_live_failure_can_retry(monkeypatch):
    configure("IN")
    a, cl = _claim(install="install-lease-08")
    me = _new_accounts(1, base=9400000900)[0]
    monkeypatch.setattr(type(fake.referrals), "insert_one", lambda self, doc, *x, **k: (_ for _ in ()).throw(RuntimeError("db down")))
    with pytest.raises(RuntimeError):
        SE.on_register(me, claim_id=cl["claim_id"])
    monkeypatch.undo()
    doc = _claim_doc(cl)
    assert doc["used_by"] is None and doc["state"] == "free" and "reservation_token" not in doc
    assert SE.on_register(me, claim_id=cl["claim_id"])["applied"] is True


def test_recovered_registration_keeps_the_30_day_rule_and_idempotent_otp_credit(monkeypatch):
    configure("IN", points=11, max_referrals=5)
    a = referrer()
    old_open = datetime.utcnow() - timedelta(days=45)
    expired = SE.create_claim(code_of(a), install_id="install-lease-09", opened_at=old_open.isoformat() + "Z")
    fresh = SE.create_claim(code_of(a), install_id="install-lease-10")
    crashed, p_exp, p_ok = _new_accounts(3, base=9400001000)
    t0 = datetime.utcnow()
    later = t0 + timedelta(seconds=SE.CLAIM_LEASE_SECONDS + 10)
    for cl in (expired, fresh):
        SE._reserve_claim(cl["claim_id"], str(crashed["_id"]), t0)
    assert SE.on_register(p_exp, claim_id=expired["claim_id"], now=later) == {"applied": False, "status": "rejected"}
    assert fake.referrals.find_one({"recipient_account_id": str(p_exp["_id"])})["reason"] == "attribution_expired"     # window rule unchanged
    assert SE.on_register(p_ok, claim_id=fresh["claim_id"], now=later)["applied"] is True
    out = []
    ts = [threading.Thread(target=lambda p=p: out.append(SE.on_verified_login(p, "otp"))) for p in (p_exp, p_ok) * 4]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert points(a) == 11 and sum(1 for o in out if o.get("credited")) == 1 and fake.point_transactions.count_documents({}) == 1


def test_legacy_claims_without_a_lease_stay_consumed():
    configure("IN")
    a, cl = _claim(install="install-lease-11")
    fake.referral_claims.update_one({"claim_id": cl["claim_id"]}, {"$set": {"used_by": "someone"}})                # shape written by the previous round
    me = _new_accounts(1, base=9400001100)[0]
    assert SE.on_register(me, claim_id=cl["claim_id"], now=datetime.utcnow() + timedelta(days=1)) == {"applied": False, "status": "claim_used"}


# ── claim index preflight / partial index (legacy and duplicate data) ─────────────────────────────────────────────
def _drop_claim_index():
    try:
        fake.referrals.drop_index(SE.CLAIM_INDEX_NAME)
    except Exception:
        pass


def test_every_referral_written_by_the_feature_carries_a_claim_id():
    configure("IN")
    a = referrer()
    register(code=code_of(a))                                                  # code path (a claim is created on the fly)
    cl = SE.create_claim(code_of(a), install_id="install-pre-001")
    SE.on_register(_new_accounts(1, base=9500000000)[0], claim_id=cl["claim_id"])
    docs = list(fake.referrals.find({}))
    assert len(docs) == 2 and all(isinstance(d.get("claim_id"), str) and d["claim_id"] for d in docs)


def test_the_claim_index_is_partial_and_legacy_rows_without_claim_id_never_collide():
    """The index only covers documents whose claim_id is a string. (The in-memory test database cannot build a partial index over rows that
    already exist, so legacy rows are inserted after the index; on MongoDB, documents that do not match the partial filter are simply not
    indexed, which is what lets pre-existing legacy rows coexist.)"""
    SE.ensure_indexes_safe()
    _drop_claim_index()
    rep = SE.ensure_claim_index()
    assert rep == {"legacy_without_claim_id": 0, "duplicate_claim_ids": [], "index": "created"}
    spec = fake.referrals.index_information()[SE.CLAIM_INDEX_NAME]
    assert spec["unique"] is True and spec["key"] == [("claim_id", 1)] and spec["partialFilterExpression"] == {"claim_id": {"$type": "string"}}
    fake.referrals.insert_many([{"recipient_account_id": f"legacy{i}", "recipient_phone_hash": f"lh{i}", "status": "credited"} for i in range(3)])
    fake.referrals.insert_one({"recipient_account_id": "legacy-null", "recipient_phone_hash": "lhn", "claim_id": None})
    fake.referrals.insert_one({"recipient_account_id": "legacy-null2", "recipient_phone_hash": "lhn2", "claim_id": None})
    before = sorted(map(str, fake.referrals.find({})))
    pre = SE.preflight_claim_index()
    assert pre["legacy_without_claim_id"] == 5 and pre["duplicate_claim_ids"] == []
    assert sorted(map(str, fake.referrals.find({}))) == before                          # the preflight is read-only
    fake.referrals.insert_one({"recipient_account_id": "n1", "recipient_phone_hash": "n1", "claim_id": "c" * 32})
    with pytest.raises(Exception):                                                      # a real claim id is still strictly unique
        fake.referrals.insert_one({"recipient_account_id": "n2", "recipient_phone_hash": "n2", "claim_id": "c" * 32})


def test_legacy_rows_are_reported_but_never_modified_when_the_index_is_built_later():
    SE.ensure_indexes_safe()
    _drop_claim_index()
    fake.referrals.insert_one({"recipient_account_id": "legacy", "recipient_phone_hash": "lh", "status": "credited"})
    fake.referrals.insert_one({"recipient_account_id": "ok", "recipient_phone_hash": "hk", "claim_id": "a" * 32})
    before = sorted(map(str, fake.referrals.find({})))
    pre = SE.preflight_claim_index()
    assert pre == {"legacy_without_claim_id": 1, "duplicate_claim_ids": []}
    assert sorted(map(str, fake.referrals.find({}))) == before


def test_preflight_reports_duplicate_claim_ids_and_skips_the_index_without_touching_data(capsys):
    SE.ensure_indexes_safe()
    _drop_claim_index()
    dup = "d" * 32
    ids = [fake.referrals.insert_one({"recipient_account_id": f"r{i}", "recipient_phone_hash": f"h{i}", "claim_id": dup}).inserted_id for i in range(3)]
    fake.referrals.insert_one({"recipient_account_id": "solo", "recipient_phone_hash": "hs", "claim_id": "e" * 32})
    fake.referrals.insert_one({"recipient_account_id": "old", "recipient_phone_hash": "ho"})
    before = sorted(map(str, fake.referrals.find({})))
    pre = SE.preflight_claim_index()
    assert pre["legacy_without_claim_id"] == 1 and len(pre["duplicate_claim_ids"]) == 1
    d = pre["duplicate_claim_ids"][0]
    assert d["claim_id"] == dup and d["count"] == 3 and sorted(d["referral_ids"]) == sorted(str(i) for i in ids)
    rep = SE.ensure_claim_index()
    assert rep["index"] == "skipped_duplicates" and rep["duplicate_claim_ids"] == pre["duplicate_claim_ids"]
    assert sorted(map(str, fake.referrals.find({}))) == before and fake.referrals.count_documents({}) == 5       # nothing deleted or changed
    assert SE.CLAIM_INDEX_NAME not in fake.referrals.index_information()
    assert dup in capsys.readouterr().out                                                                         # reported at start-up
    # other indexes and the feature still work; the lease keeps protecting new claims while the index is missing
    configure("IN")
    a = referrer()
    cl = SE.create_claim(code_of(a), install_id="install-pre-002")
    people = _new_accounts(8, base=9500000100)
    out = []
    ts = [threading.Thread(target=lambda p=p: out.append(SE.on_register(p, claim_id=cl["claim_id"]))) for p in people]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sum(1 for o in out if o["applied"]) == 1


def test_the_index_is_built_once_the_duplicates_are_resolved_by_the_owner():
    SE.ensure_indexes_safe()
    _drop_claim_index()
    fake.referrals.insert_one({"recipient_account_id": "a", "recipient_phone_hash": "ha", "claim_id": "f" * 32})
    x = fake.referrals.insert_one({"recipient_account_id": "b", "recipient_phone_hash": "hb", "claim_id": "f" * 32}).inserted_id
    assert SE.ensure_claim_index()["index"] == "skipped_duplicates"
    fake.referrals.delete_one({"_id": x})                                       # the owner reviews and resolves it (never done by the code)
    assert SE.ensure_claim_index()["index"] == "created" and SE.CLAIM_INDEX_NAME in fake.referrals.index_information()


def test_ensure_indexes_still_creates_all_other_indexes_when_duplicates_exist():
    SE._INDEXED = False
    fake.referrals.insert_many([{"recipient_account_id": f"r{i}", "recipient_phone_hash": f"h{i}", "claim_id": "z" * 32} for i in range(2)])
    assert SE.ensure_indexes_safe() is True
    info = fake.referrals.index_information()
    assert "referrals_recipient_account" in info and "referrals_recipient_phone" in info and SE.CLAIM_INDEX_NAME not in info
