"""Pay by Reward Points for STORE subscriptions. Sorts after test_banner_media.py on purpose (it swaps the shared fake `database`)."""
import sys
import threading

import pytest
from bson import ObjectId
from fastapi.testclient import TestClient

import routers.merchant_app as MA
import server

fake = sys.modules["database"].db
c = TestClient(server.app)
HA, HB = {"Authorization": "Bearer tokA"}, {"Authorization": "Bearer tokB"}
HADM = {"Authorization": "Bearer at"}
PLANS = [{"id": "1month", "label": "1 Month", "price": 499, "points_required": 50},
         {"id": "3months", "label": "3 Months", "price": 1299, "points_required": 120},
         {"id": "6months", "label": "6 Months", "price": 2299},
         {"id": "12months", "label": "12 Months", "price": 3999, "points_required": 450}]
_n = [0]


@pytest.fixture(autouse=True)
def _world(monkeypatch):
    for col in ("accounts", "stores", "subscriptions", "invoices", "discounts", "point_transactions", "merchant_transactions", "pricing",
                "pricing_history", "dashboard_users", "dashboard_roles", "withdraw_requests", "country_prices", "pricing_countries", "points_locks"):
        fake[col].delete_many({})
    fake.pricing.insert_one({"gst_percent": 18, "plans": [dict(p) for p in PLANS], "banner_price_per_day": 15, "product_price_per_day": 10})
    fake.accounts.insert_one({"token": "tokA", "merchant_id": "mA", "name": "A", "phone": "9990000001", "roles": ["merchant", "user"],
                              "visit_points": 40, "pool_points": 60})
    fake.accounts.insert_one({"token": "tokB", "merchant_id": "mB", "name": "B", "phone": "9990000002", "roles": ["merchant"],
                              "visit_points": 5, "pool_points": 0})
    role = fake.dashboard_roles.insert_one({"role_name": "Super Admin", "permissions": {}}).inserted_id
    fake.dashboard_users.insert_one({"token": "at", "status": "active", "full_name": "Admin", "mobile": "9000000001", "role_id": role})
    yield


def store(mid="mA"):
    return str(fake.stores.insert_one({"store_name": "Cafe", "city": "Pune", "status": "draft", "merchant_id": mid}).inserted_id)


def rid():
    _n[0] += 1
    return f"req-{_n[0]:06d}"


def pay(st, plan="1month", h=HA, **kw):
    body = {"store_id": st, "plan": plan, "from_date": "2026-12-20", "request_id": rid(), **kw}
    return c.post("/merchant/subscribe/points", json=body, headers=h)


def bal(tok="tokA"):
    a = fake.accounts.find_one({"token": tok})
    return a.get("visit_points", 0), a.get("pool_points", 0)


# ───────────── Admin configuration ─────────────
def test_admin_sets_points_per_plan_and_app_reads_it_dynamically():
    r = c.put("/admin/pricing-config/countries/IN/prices/store_plans", headers=HADM,
              json={"plans": [{"id": "1month", "points_required": 75}, {"id": "3months", "points_required": 0}]})
    assert r.status_code == 200, r.text
    plans = {p["id"]: p for p in c.get("/merchant/plans", headers=HA).json()}
    assert plans["1month"]["points_required"] == 75
    assert plans["3months"]["points_required"] == 0            # 0 = not offered
    assert plans["12months"]["points_required"] == 450         # untouched
    assert plans["1month"]["price"] == 499                     # price unchanged by a points-only save
    prices = c.get("/admin/pricing-config/countries/IN/prices", headers=HADM).json()
    assert {p["id"]: p["points_required"] for p in prices["store_plans"]}["1month"] == 75


def test_admin_points_validation_and_other_pricing_untouched():
    before = fake.pricing.find_one({})
    for bad in (-1, 1.5, "abc", True, 10**7):
        r = c.put("/admin/pricing-config/countries/IN/prices/store_plans", headers=HADM,
                  json={"plans": [{"id": "1month", "points_required": bad}]})
        assert r.status_code in (400, 422), (bad, r.text)
    after = fake.pricing.find_one({})
    assert after["plans"][0].get("points_required") == 50
    for k in ("banner_price_per_day", "product_price_per_day", "gst_percent"):
        assert before[k] == after[k]
    # blank = not offered
    r = c.put("/admin/pricing-config/countries/IN/prices/store_plans", headers=HADM, json={"plans": [{"id": "1month", "points_required": ""}]})
    assert r.status_code == 200 and fake.pricing.find_one({})["plans"][0]["points_required"] == 0


def test_other_country_plan_points_saved_with_the_plan_option():
    from services import pricing_config as P
    P.create_country({"code": "SA", "name": "Saudi Arabia", "currency_name": "Riyal", "currency_code": "SAR", "currency_symbol": "SR",
                      "tax_label": "VAT", "tax_percent": 15}, "t")
    P.save_section("SA", "store_plans", {"plans": [{"id": "1month", "price": 100, "points_required": 30}]}, "t")
    rows = {r["id"]: r for r in P.read_prices("SA")["store_plans"]}
    assert rows["1month"]["points_required"] == 30 and rows["3months"]["points_required"] == 0


# ───────────── success path ─────────────
def test_pay_with_points_activates_through_zero_payment_path_and_updates_rewards():
    st = store()
    r = pay(st)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["payment_method"] == "REWARD_POINTS" and d["points_redeemed"] == 50 and d["gateway_amount"] == 0 and d["amount"] == 0
    assert bal() == (40, 10)                                    # pool points first (like a voucher), 100 -> 50
    sub = fake.subscriptions.find_one({"store_id": st})
    assert sub["status"] == "paid" and sub["payment_status"] == "SUCCESS" and sub["payment_method"] == "REWARD_POINTS"
    assert sub["points_redeemed"] == 50 and sub["total"] == 0 and sub["gateway_amount"] == 0 and sub["points_status"] == "redeemed"
    assert not sub.get("razorpay_order_id") and not sub.get("razorpay_payment_id") and sub["pay_mode"] == "reward_points"
    assert sub["end_date"] > sub["from_date"] and sub["invoice_no"]
    s = fake.stores.find_one({"_id": ObjectId(st)})
    assert s["status"] == "waiting_approval" and s["subscription_plan"] == "1month"      # existing publishing flow continues
    inv = fake.invoices.find_one({"store_id": st})
    assert inv["total"] == 0 and inv["payment_method"] == "REWARD_POINTS" and inv["points_redeemed"] == 50
    tx = list(fake.point_transactions.find({}))
    assert len(tx) == 1 and tx[0]["title"] == "Store Subscription" and tx[0]["description"] == "1 Month Store Subscription"
    assert tx[0]["type"] == "debit" and tx[0]["points"] == 50 and tx[0]["entry_type"] == "REDEEMED" and tx[0]["subscription_id"] == str(sub["_id"])
    # Recent Activity source (existing wallet history) shows it; balance read by the existing wallet API is updated at once
    h = c.get("/user/wallet/history", headers=HA).json()
    assert h[0]["title"] == "Store Subscription" and h[0]["source"] == "STORE_SUBSCRIPTION" and h[0]["points"] == 50
    w = c.get("/user/wallet", headers=HA).json()
    assert w["total_points"] == 50 and w["visit_points"] == 40 and w["pool_points"] == 10


def test_no_second_wallet_or_voucher_or_referral_records_created():
    pay(store())
    assert fake.withdraw_requests.count_documents({}) == 0
    assert "wallet_points" not in fake.list_collection_names() or fake.wallet_points.count_documents({}) == 0


def test_pay_with_points_spends_visit_points_when_pool_is_short():
    fake.accounts.update_one({"token": "tokA"}, {"$set": {"visit_points": 90, "pool_points": 20}})
    assert pay(store()).status_code == 200
    assert bal() == (60, 0)


# ───────────── rejections ─────────────
def test_insufficient_points_rejected_with_shortfall_and_nothing_changes():
    st = store("mB")
    r = pay(st, h=HB)                                           # B has 5 points, needs 50
    assert r.status_code == 409
    e = r.json()["detail"]
    assert e["code"] == "insufficient_points" and e["shortfall"] == 45 and e["message"] == "You need 45 more points to subscribe using rewards."
    assert bal("tokB") == (5, 0) and fake.subscriptions.count_documents({}) == 0 and fake.point_transactions.count_documents({}) == 0


def test_balance_or_requirement_mismatch_rejected_without_processing():
    st = store()
    r = pay(st, expected_available=999)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "points_changed"
    assert r.json()["detail"]["message"] == "Your available reward points have changed. Please refresh and try again."
    r = pay(st, expected_required=49)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "points_changed"
    assert pay(st, expected_available=100, expected_required=50).status_code == 200
    assert fake.subscriptions.count_documents({}) == 1


def test_plan_without_points_or_unknown_plan_rejected():
    st = store()
    r = pay(st, plan="6months")
    assert r.status_code == 409 and r.json()["detail"]["code"] == "points_not_available"
    assert pay(st, plan="nope").status_code == 400
    assert bal() == (40, 60) and fake.subscriptions.count_documents({}) == 0


def test_requirement_comes_from_current_admin_config_not_client():
    st = store()
    c.put("/admin/pricing-config/countries/IN/prices/store_plans", headers=HADM, json={"plans": [{"id": "1month", "points_required": 20}]})
    assert pay(st, requirement=1, points_required=1).status_code == 200
    assert bal() == (40, 40)                                    # 20 taken, whatever the client claimed


def test_other_merchants_store_and_missing_fields_rejected():
    assert pay(store("mB")).status_code == 404
    assert c.post("/merchant/subscribe/points", json={"plan": "1month"}, headers=HA).status_code == 400
    assert c.post("/merchant/subscribe/points", json={"store_id": store(), "plan": "1month", "from_date": "2026-12-20"}, headers=HA).status_code == 400
    assert c.post("/merchant/subscribe/points", json={"store_id": store(), "plan": "1month", "from_date": "2026-12-20", "request_id": "abcdefgh"}).status_code == 401
    assert bal() == (40, 60)


def test_discount_code_and_autopay_cannot_be_combined_with_points():
    st = store()
    assert pay(st, discount_code="SAVE10").status_code == 400
    assert pay(st, mandate=True).status_code == 400
    assert bal() == (40, 60) and fake.subscriptions.count_documents({}) == 0


# ───────────── idempotency / concurrency / reversal ─────────────
def test_repeated_request_id_never_deducts_or_activates_twice():
    st = store()
    body = {"store_id": st, "plan": "1month", "from_date": "2026-12-20", "request_id": "same-request-1"}
    a = c.post("/merchant/subscribe/points", json=body, headers=HA)
    b = c.post("/merchant/subscribe/points", json=body, headers=HA)
    assert a.status_code == 200 and b.status_code == 200 and b.json()["already_processed"] is True
    assert bal() == (40, 10) and fake.subscriptions.count_documents({}) == 1
    assert fake.point_transactions.count_documents({}) == 1 and fake.invoices.count_documents({}) == 1


def test_double_tap_with_fresh_ids_on_one_store_is_blocked_while_in_progress():
    st = store()
    from datetime import datetime, timedelta
    fake.points_locks.insert_one({"_id": f"points:{st}", "token": "other", "lease_until": datetime.utcnow() + timedelta(seconds=60)})
    r = pay(st)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "points_in_progress"
    assert bal() == (40, 60)


def test_concurrent_requests_cannot_spend_the_same_points_twice():
    fake.accounts.update_one({"token": "tokA"}, {"$set": {"visit_points": 0, "pool_points": 60}})   # enough for ONE 50-point plan only
    stores = [store() for _ in range(4)]
    out = []

    def go(s):
        out.append(pay(s).status_code)
    ts = [threading.Thread(target=go, args=(s,)) for s in stores]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert out.count(200) == 1 and out.count(409) == 3, out
    assert bal() == (0, 10) and fake.point_transactions.count_documents({"status": "REDEEMED"}) == 1


def test_activation_failure_reverses_points_once_and_logs_it(monkeypatch):
    st = store()

    def boom(data, m):
        raise RuntimeError("db down")
    monkeypatch.setattr(MA, "activate_free_subscription", boom)
    r = pay(st)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "points_activation_failed"
    assert bal() == (40, 60)                                    # restored exactly (same pool/visit split)
    sub = fake.subscriptions.find_one({"store_id": st})
    assert sub["status"] == "failed" and sub["points_status"] == "reversed" and sub["payment_status"] == "FAILED"
    assert fake.stores.find_one({"_id": ObjectId(st)}).get("subscription_plan") is None
    kinds = sorted((t["entry_type"], t["status"]) for t in fake.point_transactions.find({}))
    assert kinds == [("REDEEMED", "REVERSED"), ("REVERSAL", "REVERSAL")]
    # a second reversal attempt gives nothing back twice
    assert MA._points_restore(fake.accounts.find_one({"token": "tokA"})["_id"], str(sub["_id"])) is False
    assert bal() == (40, 60)
    monkeypatch.undo()
    assert pay(st).status_code == 200 and bal() == (40, 10)    # and the merchant can simply try again


def test_crash_after_deduction_is_finished_by_retry_without_second_deduction():
    st = store()
    aid = fake.accounts.find_one({"token": "tokA"})["_id"]
    from datetime import datetime
    sid = fake.subscriptions.insert_one({
        "store_id": st, "merchant_id": "mA", "plan": "1month", "plan_label": "1 Month", "store_name": "Cafe",
        "from_date": datetime(2026, 12, 20), "end_date": datetime(2027, 1, 19), "price": 0, "gst": 0, "total": 0, "final_amount": 0,
        "status": "pending", "pay_mode": "reward_points", "points_redeemed": 50, "points_status": "reserved",
        "points_request_id": "crashed-req-1", "points_request_key": "mA:crashed-req-1", "created_at": datetime.utcnow()}).inserted_id
    assert MA._points_spend(aid, str(sid), 50)[0] == "done"       # the process died right after this
    assert bal() == (40, 10)
    r = c.post("/merchant/subscribe/points", json={"store_id": st, "plan": "1month", "from_date": "2026-12-20", "request_id": "crashed-req-1"}, headers=HA)
    assert r.status_code == 200, r.text
    assert bal() == (40, 10) and fake.point_transactions.count_documents({}) == 1
    assert fake.subscriptions.find_one({"_id": sid})["status"] == "paid"


# ───────────── admin visibility & regression ─────────────
def test_admin_lists_points_payment_and_reversal():
    pay(store())
    rows = c.get("/admin/subscriptions", headers=HADM).json()
    assert rows[0]["payment_method"] == "REWARD_POINTS" and rows[0]["points_redeemed"] == 50 and rows[0]["redemption_status"] == "Redeemed"
    inv = c.get("/admin/invoices/full", headers=HADM).json()
    assert any(i.get("payment_method") == "REWARD_POINTS" and i.get("points_redeemed") == 50 for i in inv)


def test_normal_subscribe_and_free_flow_unchanged_by_the_feature():
    st = store()
    r = c.post("/merchant/subscribe", json={"store_id": st, "plan": "1month", "from_date": "2026-12-20"}, headers=HA)
    assert r.status_code == 200 and r.json()["pay_mode"] in ("manual", "razorpay")
    assert r.json()["amount_display"] == 588.82 and bal() == (40, 60)
    sub = fake.subscriptions.find_one({"store_id": st})
    assert "points_redeemed" not in sub and sub.get("payment_method") is None


def test_product_and_banner_pricing_and_endpoints_have_no_points_option():
    assert "points_required" not in (c.get("/merchant/banners/pricing", headers=HA).json())
    p = fake.pricing.find_one({})
    assert "points_required" not in p and "points_required" not in (p.get("influencer_subscription") or {})


# ═════════════ hardening round: atomic duplicate protection, retries, recovery, indexes ═════════════
import time
from datetime import datetime, timedelta


class _FailColl:
    def __init__(self, real, state, ops):
        self._real, self._state, self._ops = real, state, ops

    def __getattr__(self, name):
        attr = getattr(self._real, name)
        if name in self._ops and callable(attr):
            def wrapped(*a, **k):
                if self._state["times"] > 0:
                    self._state["times"] -= 1
                    raise RuntimeError(f"injected failure in {name}")
                return attr(*a, **k)
            return wrapped
        return attr


class _FailDb:
    """Wraps the fake database; the named collection raises on the named operations `times` times (or forever)."""
    def __init__(self, real, coll, ops, times=1):
        self._real, self._coll, self._ops, self.state = real, coll, set(ops), {"times": times}

    def __getattr__(self, name):
        c = getattr(self._real, name)
        return _FailColl(c, self.state, self._ops) if name == self._coll else c

    def __getitem__(self, name):
        return self.__getattr__(name)

    def heal(self):
        self.state["times"] = 0


def inject(monkeypatch, coll, ops, times=1):
    f = _FailDb(fake, coll, ops, times)
    monkeypatch.setattr(MA, "db", f)
    return f


def slow_activation(monkeypatch, delay=0.4):
    orig = MA.activate_free_subscription

    def slow(data, m):
        time.sleep(delay)
        return orig(data, m)
    monkeypatch.setattr(MA, "activate_free_subscription", slow)


def post(st, rid_, plan="1month", h=HA):
    return c.post("/merchant/subscribe/points", json={"store_id": st, "plan": plan, "from_date": "2026-12-20", "request_id": rid_}, headers=h)


def run_threads(fn, n):
    out, bar = [], threading.Barrier(n)

    def go(i):
        bar.wait()
        out.append(fn(i))
    ts = [threading.Thread(target=go, args=(i,)) for i in range(n)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    return out


# ── 1. simultaneous requests for one store ──
def test_simultaneous_requests_same_store_different_ids_create_one_subscription(monkeypatch):
    st = store()
    slow_activation(monkeypatch)
    res = run_threads(lambda i: post(st, f"diff-id-{i:04d}"), 6)
    codes = sorted(r.status_code for r in res)
    assert codes == [200] + [409] * 5, codes
    assert all(r.json()["detail"]["code"] == "points_in_progress" for r in res if r.status_code == 409)
    assert fake.subscriptions.count_documents({"store_id": st}) == 1 and fake.invoices.count_documents({"store_id": st}) == 1
    assert bal() == (40, 10) and fake.point_transactions.count_documents({"status": "REDEEMED"}) == 1
    assert fake.points_locks.count_documents({}) == 0                      # lock released


def test_simultaneous_requests_same_store_same_id_deduct_once(monkeypatch):
    st = store()
    slow_activation(monkeypatch)
    res = run_threads(lambda i: post(st, "one-id-for-all"), 5)
    assert sum(1 for r in res if r.status_code == 200) >= 1
    assert all(r.status_code in (200, 409) for r in res)
    assert fake.subscriptions.count_documents({"store_id": st}) == 1 and bal() == (40, 10)
    assert fake.point_transactions.count_documents({}) == 1


def test_stale_lock_of_a_crashed_request_expires_and_does_not_block_forever():
    st = store()
    fake.points_locks.insert_one({"_id": f"points:{st}", "token": "dead", "lease_until": datetime.utcnow() - timedelta(seconds=1)})
    assert pay(st).status_code == 200


def test_sequential_renewals_remain_possible():
    st = store()
    assert pay(st).status_code == 200
    assert pay(st).status_code == 200                                      # a legitimate later subscription / renewal (new request id)
    assert fake.subscriptions.count_documents({"store_id": st, "status": "paid"}) == 2
    assert bal() == (0, 0) and fake.point_transactions.count_documents({"status": "REDEEMED"}) == 2
    assert pay(st).status_code == 409                                       # and the balance is what limits it, nothing else


def test_request_id_cannot_be_reused_for_another_store_or_plan():
    s1, s2 = store(), store()
    assert post(s1, "shared-req-id-1").status_code == 200
    r = post(s2, "shared-req-id-1")
    assert r.status_code == 409 and r.json()["detail"]["code"] == "request_id_reused"
    r = post(s1, "shared-req-id-1", plan="3months")
    assert r.status_code == 409 and r.json()["detail"]["code"] == "request_id_reused"
    assert bal() == (40, 10)


# ── 2. retries / lost responses / HTTP 500 ──
def test_retry_after_success_with_lost_response_returns_same_result_without_second_deduction():
    st = store()
    first = post(st, "lost-response-1").json()
    again = post(st, "lost-response-1")
    assert again.status_code == 200 and again.json()["already_processed"] is True
    assert again.json()["invoice_no"] == first["invoice_no"] and again.json()["subscription_id"] == first["subscription_id"]
    assert bal() == (40, 10) and fake.invoices.count_documents({}) == 1 and fake.point_transactions.count_documents({}) == 1


def test_http_500_after_deduction_keeps_points_held_and_same_id_completes_it(monkeypatch):
    st = store()
    real = MA._points_complete
    monkeypatch.setattr(MA, "_points_complete", lambda m, sid: (_ for _ in ()).throw(RuntimeError("boom")))
    r = post(st, "five-hundred-1")
    assert r.status_code == 500 and r.json()["detail"]["code"] == "points_processing_error"
    sub = fake.subscriptions.find_one({"store_id": st})
    assert bal() == (40, 10) and not sub.get("points_activation_done")        # held, not lost, not reported successful
    monkeypatch.setattr(MA, "_points_complete", real)
    r = post(st, "five-hundred-1")
    assert r.status_code == 200, r.text
    assert bal() == (40, 10) and fake.invoices.count_documents({"store_id": st}) == 1
    assert fake.subscriptions.find_one({"store_id": st})["points_activation_done"] is True
    assert fake.point_transactions.count_documents({}) == 1


# ── 4. failures inside activation ──
def test_failure_during_invoice_creation_is_completed_not_lost(monkeypatch):
    st = store()
    inject(monkeypatch, "invoices", ["insert_one"], times=1)               # the existing activation path fails at its invoice insert
    r = post(st, "invoice-fail-1")
    assert r.status_code == 200, r.text                                    # completion repaired it before reporting success
    assert fake.invoices.count_documents({"store_id": st}) == 1 and fake.invoices.find_one({})["payment_method"] == "REWARD_POINTS"
    assert fake.stores.find_one({"_id": ObjectId(st)})["subscription_plan"] == "1month"
    assert bal() == (40, 10) and fake.point_transactions.count_documents({}) == 1


def test_persistent_invoice_failure_is_never_reported_successful_and_recovers_on_retry(monkeypatch):
    st = store()
    f = inject(monkeypatch, "invoices", ["insert_one", "update_one"], times=10 ** 6)
    r = post(st, "invoice-fail-2")
    assert r.status_code == 500 and r.json()["detail"]["code"] == "points_processing_error"
    sub = fake.subscriptions.find_one({"store_id": st})
    assert sub["status"] == "paid" and not sub.get("points_activation_done") and bal() == (40, 10)
    f.heal()
    r = post(st, "invoice-fail-2")
    assert r.status_code == 200 and fake.invoices.count_documents({"store_id": st}) == 1 and bal() == (40, 10)


def test_failure_during_store_activation_is_completed(monkeypatch):
    st = store()
    inject(monkeypatch, "stores", ["update_one"], times=1)
    r = post(st, "store-fail-1")
    assert r.status_code == 200, r.text
    s = fake.stores.find_one({"_id": ObjectId(st)})
    assert s["status"] == "waiting_approval" and s["subscription_plan"] == "1month" and fake.invoices.count_documents({"store_id": st}) == 1
    assert bal() == (40, 10)


def test_persistent_store_failure_keeps_points_held_then_retry_completes(monkeypatch):
    st = store()
    f = inject(monkeypatch, "stores", ["update_one"], times=10 ** 6)
    assert post(st, "store-fail-2").status_code == 500
    assert bal() == (40, 10) and fake.stores.find_one({"_id": ObjectId(st)}).get("subscription_plan") is None
    f.heal()
    assert post(st, "store-fail-2").status_code == 200
    assert fake.stores.find_one({"_id": ObjectId(st)})["subscription_plan"] == "1month" and bal() == (40, 10)


def test_completion_does_not_revert_an_approved_store_on_a_late_retry():
    st = store()
    assert post(st, "approved-1").status_code == 200
    fake.stores.update_one({"_id": ObjectId(st)}, {"$set": {"status": "active"}})     # admin approved
    assert post(st, "approved-1").json()["already_processed"] is True
    assert fake.stores.find_one({"_id": ObjectId(st)})["status"] == "active"


def test_stranded_paid_but_incomplete_subscription_of_another_store_is_completed_by_the_next_request():
    old_store, new_store = store(), store()
    aid = fake.accounts.find_one({"token": "tokA"})["_id"]
    sid = fake.subscriptions.insert_one({
        "store_id": old_store, "merchant_id": "mA", "plan": "1month", "plan_label": "1 Month", "store_name": "Cafe",
        "from_date": datetime(2026, 12, 20), "end_date": datetime(2027, 1, 19), "price": 0, "gst": 0, "total": 0, "final_amount": 0,
        "status": "paid", "paid_at": datetime.utcnow(), "free_activation": True, "pay_mode": "reward_points", "points_redeemed": 50,
        "points_status": "deducted", "points_request_key": "mA:stranded-1", "created_at": datetime.utcnow()}).inserted_id
    assert MA._points_spend(aid, str(sid), 50)[0] == "done"                  # 100 -> 50, process died before the store / invoice steps
    assert pay(new_store).status_code == 200
    assert fake.invoices.count_documents({"store_id": old_store}) == 1
    assert fake.stores.find_one({"_id": ObjectId(old_store)})["subscription_plan"] == "1month"
    assert fake.subscriptions.find_one({"_id": sid})["points_activation_done"] is True
    assert bal() == (40, 0) or sum(bal()) == 0                               # two payments of 50 in total, never a third


def test_new_request_id_for_a_store_with_a_stranded_payment_completes_that_one_instead_of_paying_again():
    st = store()
    aid = fake.accounts.find_one({"token": "tokA"})["_id"]
    sid = fake.subscriptions.insert_one({
        "store_id": st, "merchant_id": "mA", "plan": "1month", "plan_label": "1 Month", "store_name": "Cafe",
        "from_date": datetime(2026, 12, 20), "end_date": datetime(2027, 1, 19), "price": 0, "gst": 0, "total": 0, "final_amount": 0,
        "status": "pending", "pay_mode": "reward_points", "points_redeemed": 50, "points_status": "deducted",
        "points_request_key": "mA:stranded-2", "created_at": datetime.utcnow()}).inserted_id
    MA._points_spend(aid, str(sid), 50)
    r = pay(st)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "points_recovered"
    assert fake.subscriptions.count_documents({"store_id": st}) == 1 and fake.subscriptions.find_one({"_id": sid})["status"] == "paid"
    assert bal() == (40, 10)


def test_stranded_pending_without_deduction_is_closed_without_touching_points():
    st = store()
    sid = fake.subscriptions.insert_one({
        "store_id": st, "merchant_id": "mA", "plan": "1month", "status": "pending", "pay_mode": "reward_points", "points_redeemed": 50,
        "points_status": "reserved", "points_request_key": "mA:stranded-3", "created_at": datetime.utcnow(),
        "from_date": datetime(2026, 12, 20), "end_date": datetime(2027, 1, 19)}).inserted_id
    assert pay(st).status_code == 200
    assert fake.subscriptions.find_one({"_id": sid})["status"] == "failed" and bal() == (40, 10)


# ── reversal exactly once ──
def test_reversal_happens_exactly_once_even_if_repeated_or_interrupted(monkeypatch):
    st = store()
    aid = fake.accounts.find_one({"token": "tokA"})["_id"]
    sid = fake.subscriptions.insert_one({
        "store_id": st, "merchant_id": "mA", "plan": "1month", "plan_label": "1 Month", "store_name": "Cafe", "status": "pending",
        "pay_mode": "reward_points", "points_redeemed": 50, "points_status": "deducted", "points_request_key": "mA:rev-1",
        "from_date": datetime(2026, 12, 20), "end_date": datetime(2027, 1, 19), "created_at": datetime.utcnow()}).inserted_id
    MA._points_spend(aid, str(sid), 50)
    assert bal() == (40, 10)
    real_ledger = MA._points_ledger
    calls = {"n": 0}

    def flaky(*a, **k):
        calls["n"] += 1
        if calls["n"] == 2:                                                     # dies while writing the reversal entry
            raise RuntimeError("crash")
        return real_ledger(*a, **k)
    monkeypatch.setattr(MA, "_points_ledger", flaky)
    sub = fake.subscriptions.find_one({"_id": sid})
    with pytest.raises(RuntimeError):
        MA._points_reverse(aid, sub, "x")
    assert bal() == (40, 60)                                                    # points are already back
    monkeypatch.setattr(MA, "_points_ledger", real_ledger)
    for _ in range(3):
        assert MA._points_reverse(aid, fake.subscriptions.find_one({"_id": sid}), "x") is True
    assert bal() == (40, 60)                                                    # never given back twice
    assert fake.point_transactions.count_documents({"entry_type": "REVERSAL"}) == 1
    assert fake.point_transactions.count_documents({"entry_type": "REDEEMED", "status": "REVERSED"}) == 1
    assert fake.subscriptions.find_one({"_id": sid})["points_status"] == "reversed"


def test_a_paid_subscription_is_never_reversed(monkeypatch):
    st = store()
    assert post(st, "never-rev-1").status_code == 200
    sub = fake.subscriptions.find_one({"store_id": st})
    aid = fake.accounts.find_one({"token": "tokA"})["_id"]
    assert MA._points_reverse(aid, sub, "x") is False
    assert bal() == (40, 10) and fake.subscriptions.find_one({"_id": sub["_id"]})["status"] == "paid"


# ── 3. indexes ──
def test_points_payment_is_refused_when_required_indexes_cannot_be_created(monkeypatch):
    monkeypatch.setattr(MA, "_points_indexes_ok", False)
    inject(monkeypatch, "subscriptions", ["create_index"], times=10 ** 6)
    r = pay(store())
    assert r.status_code == 503 and r.json()["detail"]["code"] == "points_unavailable"
    assert bal() == (40, 60) and fake.subscriptions.count_documents({}) == 0 and fake.point_transactions.count_documents({}) == 0


def test_indexes_are_created_once_not_on_every_request(monkeypatch):
    monkeypatch.setattr(MA, "_points_indexes_ok", False)
    n = {"c": 0}
    real = fake.subscriptions.create_index

    class Count(_FailColl):
        def __getattr__(self, name):
            if name == "create_index":
                def w(*a, **k):
                    n["c"] += 1
                    return real(*a, **k)
                return w
            return getattr(self._real, name)

    class Db(_FailDb):
        def __getattr__(self, name):
            c_ = getattr(self._real, name)
            return Count(c_, self.state, self._ops) if name == "subscriptions" else c_
    monkeypatch.setattr(MA, "db", Db(fake, "subscriptions", ["create_index"], 0))
    assert pay(store()).status_code == 200
    assert pay(store()).status_code == 200
    assert n["c"] == 1


def test_unique_request_key_index_exists_and_blocks_a_duplicate_insert(monkeypatch):
    monkeypatch.setattr(MA, "_points_indexes_ok", False)
    assert MA.ensure_points_indexes_safe() is True and MA._points_indexes_ok is True
    pay(store())
    sub = fake.subscriptions.find_one({"pay_mode": "reward_points"})
    dup = {k: v for k, v in sub.items() if k != "_id"}
    with pytest.raises(Exception) as ei:
        fake.subscriptions.insert_one(dup)
    assert "duplicate" in str(ei.value).lower() or "E11000" in str(ei.value)


# ── 5. Recent Activity source: repeated refreshes ──
def test_repeated_history_refreshes_never_duplicate_and_keep_voucher_and_referral_rows():
    uid = str(fake.accounts.find_one({"token": "tokA"})["_id"])
    fake.point_transactions.insert_one({"user_id": uid, "type": "debit", "points": 200, "description": "Gift Voucher Redeemed", "date": "2026-12-01",
                                        "created_at": datetime(2026, 12, 1)})
    fake.point_transactions.insert_one({"user_id": uid, "type": "credit", "points": 50, "source": "SHARE_AND_EARN", "note": "referral",
                                        "created_at": datetime(2026, 12, 2)})
    pay(store())
    for _ in range(4):
        h = c.get("/user/wallet/history", headers=HA).json()
        assert len(h) == 3
        assert [r["source"] for r in h].count("STORE_SUBSCRIPTION") == 1
        assert any(r["source"] == "SHARE_AND_EARN" and r["points"] == 50 for r in h)
        assert any("Gift Voucher" in r["description"] and r["points"] == 200 for r in h)


# ── 6. regression ──
def test_points_payment_does_not_touch_referral_scan_or_voucher_data():
    for col, doc in (("referrals", {"status": "credited", "points": 50}), ("scans", {"user": "x"}), ("referral_counters", {"_id": "z", "credited": 3})):
        fake[col].delete_many({})
        fake[col].insert_one(dict(doc))
    before_acct = fake.accounts.find_one({"token": "tokA"})
    assert pay(store()).status_code == 200
    assert fake.referrals.find_one({})["points"] == 50 and fake.scans.count_documents({}) == 1 and fake.referral_counters.find_one({})["credited"] == 3
    after = fake.accounts.find_one({"token": "tokA"})
    for k in ("visit_pts", "scans", "pending_withdraw", "redemption_credits"):
        assert before_acct.get(k) == after.get(k)
    assert fake.withdraw_requests.count_documents({}) == 0


def test_normal_payment_path_has_no_points_side_effects():
    st = store()
    r = c.post("/merchant/subscribe", json={"store_id": st, "plan": "1month", "from_date": "2026-12-20"}, headers=HA)
    assert r.status_code == 200
    assert bal() == (40, 60) and fake.point_transactions.count_documents({}) == 0 and fake.points_locks.count_documents({}) == 0
    assert c.post("/merchant/subscribe/free", json={"store_id": st, "subscription_id": r.json()["subscription_id"]}, headers=HA).status_code == 400
