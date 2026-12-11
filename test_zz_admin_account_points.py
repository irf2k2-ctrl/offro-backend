"""Admin > Accounts > View > Points (Overview / Store Purchases / Share & Earn), Rewards History and Debit Points.
Sorts late on purpose (it shares the fake `database` with the other suites)."""
import sys
import threading
from datetime import datetime, timedelta

import pytest
from bson import ObjectId
from fastapi.testclient import TestClient

import routers.merchant_app as MA
import server

fake = sys.modules["database"].db
c = TestClient(server.app)
HA, HADM = {"Authorization": "Bearer tokA"}, {"Authorization": "Bearer at"}
_n = [0]


@pytest.fixture(autouse=True)
def _world():
    for col in ("accounts", "stores", "subscriptions", "invoices", "point_transactions", "point_adjustments", "point_adjustment_claims",
                "merchant_transactions", "pricing", "dashboard_users", "dashboard_roles", "withdraw_requests", "referrals", "redemptions",
                "points_locks", "country_prices", "pricing_countries"):
        fake[col].delete_many({})
    fake.pricing.insert_one({"gst_percent": 18, "plans": [{"id": "1month", "label": "1 Month", "price": 499, "points_required": 50},
                                                           {"id": "3months", "label": "3 Months", "price": 1299, "points_required": 120}]})
    # visit_pts / pool_pts are the legacy names: deliberately stale, the real balance is visit_points / pool_points
    fake.accounts.insert_one({"token": "tokA", "merchant_id": "mA", "name": "Irfan", "phone": "9990000001", "roles": ["merchant", "user"],
                              "visit_points": 40, "pool_points": 60, "visit_pts": 999, "scans": 3})
    role = fake.dashboard_roles.insert_one({"role_name": "Super Admin", "permissions": {}}).inserted_id
    fake.dashboard_users.insert_one({"token": "at", "status": "active", "full_name": "Admin", "mobile": "9000000001", "role_id": role})
    yield


def aid():
    return str(fake.accounts.find_one({"token": "tokA"})["_id"])


def store():
    return str(fake.stores.insert_one({"store_name": "Cafe", "city": "Pune", "status": "draft", "merchant_id": "mA"}).inserted_id)


def pay(st, plan="1month"):
    _n[0] += 1
    return c.post("/merchant/subscribe/points", json={"store_id": st, "plan": plan, "from_date": "2026-12-20", "request_id": f"req-{_n[0]:06d}"}, headers=HA)


def pts():
    return c.get(f"/admin/accounts/{aid()}/points", headers=HADM).json()


def adjust(body, rid=None):
    if rid:
        body = {**body, "request_id": rid}
    return c.post(f"/admin/users/{aid()}/adjust-points", json=body, headers=HADM)


def bal():
    a = fake.accounts.find_one({"token": "tokA"})
    return a["visit_points"], a["pool_points"]


# ── Points Overview: the real balance ──
def test_account_detail_and_list_show_the_real_balance_not_the_legacy_counter():
    d = c.get(f"/admin/accounts/{aid()}", headers=HADM).json()
    assert (d["visit_pts"], d["pool_pts"], d["total_pts"]) == (40, 60, 100) and d["scans"] >= 3
    rows = c.get("/admin/accounts", headers=HADM).json()
    rows = rows["accounts"] if isinstance(rows, dict) and "accounts" in rows else rows.get("data", rows) if isinstance(rows, dict) else rows
    me = [r for r in rows if r.get("full_name") == "Irfan" or r.get("name") == "Irfan"][0]
    assert (me["visit_pts"], me["pool_pts"], me["total_points"]) == (40, 60, 100)


def test_overview_follows_the_balance_after_a_store_purchase_and_keeps_qr_scans_separate():
    st = store()
    assert pay(st).status_code == 200
    o = pts()["overview"]
    assert (o["total_points"], o["visit_points"], o["pool_points"]) == (50, 40, 10)
    assert o["qr_scans"] == 3
    d = c.get(f"/admin/accounts/{aid()}", headers=HADM).json()
    assert (d["visit_pts"], d["pool_pts"], d["total_pts"]) == (40, 10, 50)        # summary == database balance


def test_legacy_document_without_real_fields_falls_back_to_the_old_names():
    fake.accounts.update_one({"token": "tokA"}, {"$unset": {"visit_points": "", "pool_points": ""}, "$set": {"visit_pts": 7, "pool_pts": 3}})
    o = pts()["overview"]
    assert (o["visit_points"], o["pool_points"], o["total_points"]) == (7, 3, 10)


# ── Store Purchases ──
def test_store_purchases_success_reversed_and_failed(monkeypatch):
    ok_store = store()
    assert pay(ok_store).status_code == 200
    bad_store = store()
    monkeypatch.setattr(MA, "activate_free_subscription", lambda d, m: (_ for _ in ()).throw(RuntimeError("x")))
    assert pay(bad_store).status_code == 409                                        # reversed
    monkeypatch.undo()
    fake.subscriptions.insert_one({"merchant_id": "mA", "store_id": "zz", "store_name": "Ghost", "plan": "1month", "plan_label": "1 Month",
                                   "payment_method": "REWARD_POINTS", "status": "failed", "points_status": "not_deducted",
                                   "points_redeemed": 50, "created_at": datetime.utcnow()})
    rows = pts()["store_purchases"]
    by = {r["store_name"]: r for r in rows}
    assert len(rows) == 3
    assert by["Cafe"]["points"] == 50 and {r["status"] for r in rows if r["store_name"] == "Cafe"} == {"Success", "Reversed"}
    assert by["Ghost"]["status"] == "Failed"
    for r in rows:
        assert r["description"].endswith("Store Subscription") and r["date"]
    assert bal() == (40, 10)                                                          # only the successful purchase is deducted


def test_store_purchase_rows_never_duplicate_across_refreshes():
    pay(store())
    for _ in range(3):
        assert len(pts()["store_purchases"]) == 1
    assert fake.point_transactions.count_documents({}) == 1


# ── Share & Earn ──
def test_share_earn_tab_shows_credited_and_pending_referrals_read_only():
    uid = aid()
    rid = fake.referrals.insert_one({"referrer_id": uid, "status": "credited", "points": 50, "recipient_phone_masked": "+91•••••1234",
                                     "recipient_country": "IN", "created_at": datetime(2026, 12, 2)}).inserted_id
    fake.point_transactions.insert_one({"user_id": uid, "type": "credit", "points": 50, "source": "SHARE_AND_EARN", "referral_id": str(rid),
                                        "created_at": datetime(2026, 12, 3)})
    fake.referrals.insert_one({"referrer_id": uid, "status": "pending", "points": 50, "recipient_phone_masked": "+91•••••9999",
                               "recipient_country": "IN", "created_at": datetime(2026, 12, 5)})
    before = list(fake.referrals.find({}))
    rows = pts()["share_earn"]
    assert [r["status"] for r in rows] == ["Pending", "Credited"]
    assert rows[1]["points"] == 50 and rows[1]["customer"] == "+91•••••1234"
    assert list(fake.referrals.find({})) == before and not any("qr" in str(r).lower() for r in rows)


# ── Rewards History ──
def test_rewards_history_includes_store_purchase_reversal_and_share_earn_once():
    uid = aid()
    st = store()
    pay(st)
    sub = fake.subscriptions.find_one({"store_id": st})
    MA._points_ledger(fake.accounts.find_one({"token": "tokA"})["_id"], sub, kind="reversal", now=datetime.utcnow())
    fake.point_transactions.insert_one({"user_id": uid, "type": "credit", "points": 50, "source": "SHARE_AND_EARN", "referral_id": "r1", "created_at": datetime(2026, 12, 3)})
    fake.point_transactions.insert_one({"user_id": uid, "type": "debit", "points": 200, "description": "Gift Voucher Redeemed: X", "date": "2026-12-01"})
    fake.redemptions.insert_one({"user_id": uid, "store_name": "Cafe", "points": 5, "created_at": datetime(2026, 11, 30, 10)})
    for _ in range(3):
        h = c.get(f"/admin/users/{uid}/history", headers=HADM).json()
        d = [x["description"] for x in h["history"]]
        assert sum(1 for x in d if x.startswith("Store Subscription —")) == 1
        assert sum(1 for x in d if x.startswith("Store Subscription Reversal")) == 1
        assert sum(1 for x in d if x == "Share & Earn referral reward") == 1
        assert not any("Gift Voucher" in x for x in d)                                   # vouchers keep their existing rows only
        assert any(x.startswith("QR Scan") for x in d)
    assert (h["user"]["visit_points"], h["user"]["pool_points"], h["user"]["total_points"]) == (40, 10, 50)      # after the 50-point purchase
    assert h["history"][0]["type"] in ("credit", "debit")


def test_history_is_sorted_by_real_time_not_by_display_text():
    uid = aid()
    fake.redemptions.insert_one({"user_id": uid, "store_name": "Old", "points": 1, "created_at": datetime(2026, 11, 10)})
    fake.redemptions.insert_one({"user_id": uid, "store_name": "New", "points": 1, "created_at": datetime(2026, 12, 9)})
    d = [x["description"] for x in c.get(f"/admin/users/{uid}/history", headers=HADM).json()["history"]]
    assert d.index("QR Scan — New") < d.index("QR Scan — Old")                          # "09 Dec" would sort after "10 Nov" as text


# ── Debit Points ──
def test_debit_takes_pool_first_updates_balance_and_records_once():
    r = adjust({"type": "debit", "points": 70, "note": "t"}, rid="rid-0001")
    assert r.status_code == 200 and (r.json()["new_total"], r.json()["visit_points"], r.json()["pool_points"]) == (30, 30, 0)
    assert bal() == (30, 0)
    adj = list(fake.point_adjustments.find({}))
    assert len(adj) == 1 and adj[0]["pool_delta"] == -60 and adj[0]["visit_delta"] == -10 and adj[0]["balance_after"]["total"] == 30
    o = pts()["overview"]
    assert (o["total_points"], o["visit_points"], o["pool_points"]) == (30, 30, 0)
    d = c.get(f"/admin/accounts/{aid()}", headers=HADM).json()
    assert d["total_pts"] == 30
    h = c.get(f"/admin/users/{aid()}/history", headers=HADM).json()
    assert h["user"]["total_points"] == 30 and sum(1 for x in h["history"] if x["description"].startswith("Admin")) == 1
    assert fake.point_transactions.count_documents({}) == 0                              # no second ledger


def test_same_request_id_never_applies_twice():
    for _ in range(3):
        r = adjust({"type": "debit", "points": 10}, rid="rid-dup-01")
        assert r.status_code == 200
    assert bal() == (40, 50) and fake.point_adjustments.count_documents({}) == 1
    assert r.json().get("duplicate") is True


def test_concurrent_double_click_applies_once():
    out = []
    bar = threading.Barrier(5)

    def go():
        bar.wait()
        out.append(adjust({"type": "debit", "points": 10}, rid="rid-race-01").status_code)
    ts = [threading.Thread(target=go) for _ in range(5)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert bal() == (40, 50) and fake.point_adjustments.count_documents({}) == 1
    assert out.count(200) >= 1 and all(x in (200, 409) for x in out)


def test_insufficient_debit_is_refused_changes_nothing_and_the_id_can_be_retried():
    r = adjust({"type": "debit", "points": 500}, rid="rid-big-01")
    assert r.status_code == 400 and bal() == (40, 60) and fake.point_adjustments.count_documents({}) == 0
    assert adjust({"type": "debit", "points": 5}, rid="rid-big-01").status_code == 200
    assert bal() == (40, 55)


def test_credit_goes_to_pool_as_before_and_bad_input_is_rejected():
    assert adjust({"type": "credit", "points": 25}, rid="rid-cr-001").status_code == 200
    assert bal() == (40, 85)
    for bad in ({"type": "x", "points": 5}, {"type": "debit", "points": 0}, {"type": "debit", "points": "abc"}, {"type": "debit", "points": -3}):
        assert adjust(bad).status_code == 400
    assert bal() == (40, 85)


def test_debit_after_a_store_purchase_uses_the_remaining_balance_consistently():
    assert pay(store()).status_code == 200                                               # 100 -> 50 (pool 10, visit 40)
    assert adjust({"type": "debit", "points": 20}, rid="rid-after-1").status_code == 200
    assert bal() == (30, 0)
    assert pts()["overview"]["total_points"] == 30
    assert adjust({"type": "debit", "points": 31}, rid="rid-after-2").status_code == 400
