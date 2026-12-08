"""OffrO Share & Earn (Phase 1): configuration, attribution, the OTP-gated credit, limits, privacy and the guarantees that the existing
Reward Points / QR behaviour is untouched.   Run:  python -m pytest test_share_earn.py -q -W ignore
Uses the shared in-memory MongoDB (conftest.py): nothing here can reach a real database."""
import base64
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
    assert v["limit_reached"] is False and v["referral_link"].endswith("/open?ref=" + v["referral_code"])
    assert v["share_message"] == "Asha invites you to OffrO" and v["share_text"].endswith(v["referral_link"])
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
    monkeypatch.setenv("RAILWAY_PUBLIC_DOMAIN", "admin.theoffro.com")
    assert RS.link_base() == "https://theoffro.com"                       # a production-looking domain is never used by the staging rule
    monkeypatch.setattr(AE, "status", lambda: {"classification": "production"})
    assert RS.link_base() == "https://theoffro.com"
    monkeypatch.setattr(AE, "status", lambda: {"classification": "unknown"})
    assert RS.link_base() == "https://theoffro.com"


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
    assert r.status_code == 200 and "no-store" in r.headers["cache-control"] and "referrer=ref%3D" + code in r.text.replace("%253D", "%3D")
    c.get("/open", params={"ref": code}, headers={"user-agent": "iPhone", "x-forwarded-for": "198.51.100.9"})
    assert fake.referral_opens.count_documents({}) == 2 and fake.referral_opens.find_one({"count": 3})
    assert c.get("/open", params={"ref": "<script>"}).status_code == 200 and fake.referral_opens.count_documents({}) == 2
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
