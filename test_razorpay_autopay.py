"""NOTE: sorts AFTER test_banner_media.py on purpose (that module swaps the shared fake `database` at import).
Razorpay UPI AutoPay for merchant store subscriptions (India / INR). Razorpay itself is faked: no network."""
import hashlib
import hmac
import json
import sys
from datetime import datetime, timedelta

import pytest
from bson import ObjectId
from fastapi.testclient import TestClient

import routers.merchant_app as MA
import server
from services import autopay as AP

fake = sys.modules["database"].db
c = TestClient(server.app)
KEY_SECRET, WH_SECRET = "key_secret_x", "wh_secret_x"
HA, HB = {"Authorization": "Bearer tokA"}, {"Authorization": "Bearer tokB"}
PAISE = 58882          # 1 month: 499 + 18% GST = 588.82


class FakeRzp:
    def __init__(self):
        self.calls, self.fail_get, self.pay_status = [], False, "captured"
        self.sub_status, self.n = "active", 0

    def __call__(self, method, path, auth, json_data, timeout=8):
        self.calls.append((method, path, json_data))
        if self.fail_get and method == "GET":
            raise RuntimeError("down")
        body = {}
        if path == "/v1/plans":
            body = {"id": "plan_1"}
        elif path == "/v1/subscriptions":
            self.n += 1
            body = {"id": f"sub_{self.n}", "status": "created"}
        elif path.startswith("/v1/payments/"):
            body = {"id": path.rsplit("/", 1)[1], "status": self.pay_status, "amount": PAISE, "currency": "INR"}
        elif path.startswith("/v1/subscriptions/") and method == "GET":
            body = {"id": path.rsplit("/", 1)[1], "status": self.sub_status, "plan_id": "plan_1"}
        elif path.endswith("/cancel"):
            body = {"status": "cancelled"}

        class R:
            def json(self_):
                return body
        return R()

    def count(self, path):
        return sum(1 for _m, p, _b in self.calls if p == path)


@pytest.fixture(autouse=True)
def world(monkeypatch):
    for col in ("accounts", "stores", "subscriptions", "invoices", "pricing", "autopay_mandates", "razorpay_plans", "razorpay_webhook_events",
                "merchant_transactions"):
        fake[col].delete_many({})
    fake.accounts.insert_one({"token": "tokA", "merchant_id": "mA", "name": "A", "phone": "9990000001", "roles": ["merchant"]})
    fake.accounts.insert_one({"token": "tokB", "merchant_id": "mB", "name": "B", "phone": "9990000002", "roles": ["merchant"]})
    rz = FakeRzp()
    monkeypatch.setattr(MA, "RAZORPAY_KEY_ID", "rzp_test_x")
    monkeypatch.setattr(MA, "RAZORPAY_KEY_SECRET", KEY_SECRET)
    monkeypatch.setattr(MA, "_razorpay_request", rz)
    monkeypatch.setenv("RAZORPAY_WEBHOOK_SECRET", WH_SECRET)
    monkeypatch.delenv("AUTOPAY_DISABLED", raising=False)
    pushed = []
    monkeypatch.setattr(AP, "push_to_merchant", lambda db, mid, t, b, d=None: pushed.append((mid, t)) or True)
    yield rz, pushed


def store(mid="mA", status="draft", end=None):
    d = {"store_name": "S", "city": "Pune", "status": status, "merchant_id": mid}
    if end:
        d["subscription_end"] = end
    return str(fake.stores.insert_one(d).inserted_id)


def start(sid, plan="1month", h=HA, **extra):
    return c.post("/merchant/autopay/subscribe", json={"store_id": sid, "plan": plan, "from_date": "2026-12-10", **extra}, headers=h)


def csig(pid, rsid, secret=KEY_SECRET):
    return hmac.new(secret.encode(), f"{pid}|{rsid}".encode(), hashlib.sha256).hexdigest()


def verify(sid, rsid, pid="pay_1", sig=None, h=HA):
    return c.post("/merchant/autopay/verify", json={"store_id": sid, "razorpay_subscription_id": rsid, "razorpay_payment_id": pid,
                                                    "razorpay_signature": csig(pid, rsid) if sig is None else sig}, headers=h)


def hook(event, rsid="sub_1", pid=None, eid=None, amount=PAISE, secret=WH_SECRET, status="captured", raw=None):
    body = {"event": event, "payload": {"subscription": {"entity": {"id": rsid, "charge_at": 1800000000}}}}
    if pid:
        body["payload"]["payment"] = {"entity": {"id": pid, "status": status, "amount": amount, "currency": "INR"}}
    raw = raw if raw is not None else json.dumps(body).encode()
    sig = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return c.post("/webhooks/razorpay", content=raw, headers={"X-Razorpay-Signature": sig, "X-Razorpay-Event-Id": eid or f"evt_{event}_{pid}_{rsid}"})


def activated(sid, rsid="sub_1", pid="pay_1"):
    assert start(sid).status_code == 200
    assert verify(sid, rsid, pid).status_code == 200


# ── eligibility ──────────────────────────────────────────────────────────────
def test_eligibility_india_only_and_needs_webhook_secret(world, monkeypatch):
    assert c.get("/merchant/autopay/eligibility", headers=HA).json()["available"] is True
    monkeypatch.delenv("RAZORPAY_WEBHOOK_SECRET")
    assert c.get("/merchant/autopay/eligibility", headers=HA).json() == {"available": False, "reason": "not_configured"}
    monkeypatch.setenv("RAZORPAY_WEBHOOK_SECRET", WH_SECRET)
    fake.accounts.insert_one({"token": "tokS", "merchant_id": "mS", "phone": "+966501234567", "phone_country": "SA", "roles": ["merchant"]})
    assert c.get("/merchant/autopay/eligibility", headers={"Authorization": "Bearer tokS"}).json()["available"] is False
    sid = store("mS")
    assert start(sid, h={"Authorization": "Bearer tokS"}).status_code in (400, 409)
    assert fake.autopay_mandates.count_documents({}) == 0


# ── create ───────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("plan,period,interval", [("1month", "monthly", 1), ("3months", "monthly", 3), ("6months", "monthly", 6), ("12months", "yearly", 1)])
def test_all_four_durations_create_the_right_razorpay_plan(world, plan, period, interval):
    rz, _ = world
    r = start(store(), plan)
    assert r.status_code == 200 and r.json()["razorpay_subscription_id"] == "sub_1"
    body = next(b for _m, p, b in rz.calls if p == "/v1/plans")
    assert (body["period"], body["interval"]) == (period, interval)
    md = fake.autopay_mandates.find_one({})
    assert md["status"] == "created" and md["plan"] == plan
    assert fake.subscriptions.find_one({"_id": md["subscription_row_id"]})["status"] == "pending"   # nothing is active yet


def test_create_changes_nothing_that_grants_access(world):
    sid = store()
    start(sid)
    st = fake.stores.find_one({"_id": ObjectId(sid)})
    assert st["status"] == "draft" and not st.get("subscription_end")
    assert fake.invoices.count_documents({}) == 0


def test_plan_is_created_once_and_reused(world):
    rz, _ = world
    start(store())
    start(store())
    assert rz.count("/v1/plans") == 1 and rz.count("/v1/subscriptions") == 2


def test_discount_code_is_not_allowed_with_autopay(world):
    r = start(store(), discount_code="SAVE10")
    assert r.status_code == 400 and "Discount" in r.text and fake.autopay_mandates.count_documents({}) == 0


def test_invalid_plan_other_merchants_store_and_bad_date(world):
    assert start(store(), "99months").status_code == 400
    assert start(store("mB")).status_code == 404
    assert c.post("/merchant/autopay/subscribe", json={"store_id": store(), "plan": "1month", "from_date": "nope"}, headers=HA).status_code == 400


def test_double_tap_reuses_the_unfinished_attempt_and_a_live_mandate_blocks_a_second(world):
    rz, _ = world
    sid = store()
    a, b = start(sid), start(sid)
    assert a.json()["razorpay_subscription_id"] == b.json()["razorpay_subscription_id"] and rz.count("/v1/subscriptions") == 1
    assert fake.subscriptions.count_documents({}) == 1
    assert verify(sid, "sub_1").status_code == 200
    assert start(sid).status_code == 409 and rz.count("/v1/subscriptions") == 1


# ── client verification ──────────────────────────────────────────────────────
def test_verify_activates_once_with_existing_approval_rule(world):
    sid = store()
    start(sid)
    r = verify(sid, "sub_1")
    assert r.status_code == 200 and r.json()["store_status"] == "waiting_approval" and r.json()["invoice_no"]
    st = fake.stores.find_one({"_id": ObjectId(sid)})
    assert st["status"] == "waiting_approval" and st["subscription_plan"] == "1month" and st["razorpay_payment_id"] == "pay_1"
    again = verify(sid, "sub_1")
    assert again.status_code == 200 and fake.invoices.count_documents({}) == 1
    assert fake.subscriptions.count_documents({"status": "paid"}) == 1


def test_verify_rejects_bad_signature_other_merchant_and_unconfirmed_payment(world):
    rz, _ = world
    sid = store()
    start(sid)
    assert verify(sid, "sub_1", sig="deadbeef").status_code == 400
    assert verify(sid, "sub_1", h=HB).status_code == 404
    rz.pay_status = "authorized"                       # signature is valid but Razorpay has not captured the money
    r = verify(sid, "sub_1")
    assert r.status_code == 202 and r.json()["confirmed"] is False
    rz.pay_status, rz.fail_get = "captured", True      # Razorpay unreachable: also never activates on the client's word alone
    assert verify(sid, "sub_1").status_code == 202
    assert fake.subscriptions.count_documents({"status": "paid"}) == 0 and fake.invoices.count_documents({}) == 0
    assert fake.stores.find_one({"_id": ObjectId(sid)})["status"] == "draft"


def test_verify_never_activates_an_inactive_razorpay_subscription(world):
    rz, _ = world
    sid = store()
    start(sid)
    rz.sub_status = "created"
    assert verify(sid, "sub_1").status_code == 202
    assert fake.subscriptions.count_documents({"status": "paid"}) == 0


# ── webhook security / idempotency ───────────────────────────────────────────
def test_webhook_requires_valid_signature_and_a_configured_secret(world, monkeypatch):
    sid = store()
    start(sid)
    assert hook("subscription.charged", pid="pay_1", secret="wrong").status_code == 400
    assert c.post("/webhooks/razorpay", content=b"{}", headers={}).status_code == 400
    assert fake.subscriptions.count_documents({"status": "paid"}) == 0
    monkeypatch.delenv("RAZORPAY_WEBHOOK_SECRET")
    assert hook("subscription.charged", pid="pay_1").status_code == 503


def test_webhook_first_charge_activates_without_the_app_and_replays_do_nothing(world):
    sid = store()
    start(sid)
    r = hook("subscription.charged", pid="pay_1")
    assert r.status_code == 200 and r.json()["outcome"] == "activated"
    assert fake.stores.find_one({"_id": ObjectId(sid)})["status"] == "waiting_approval"
    assert hook("subscription.charged", pid="pay_1").json().get("duplicate") is True                       # same event id
    assert hook("subscription.charged", pid="pay_1", eid="evt_other").json()["outcome"] == "duplicate"    # same payment, new event id
    assert verify(sid, "sub_1").status_code == 200                                                          # the app arrives late
    assert fake.invoices.count_documents({}) == 1 and fake.subscriptions.count_documents({"status": "paid"}) == 1


def test_webhook_failure_returns_5xx_and_the_retry_is_processed(world, monkeypatch):
    sid = store()
    start(sid)
    real = AP.apply_charge
    boom = {"n": 0}

    def flaky(*a, **k):
        boom["n"] += 1
        if boom["n"] == 1:
            raise RuntimeError("db hiccup")
        return real(*a, **k)
    monkeypatch.setattr(AP, "apply_charge", flaky)
    assert hook("subscription.charged", pid="pay_1").status_code == 500
    assert hook("subscription.charged", pid="pay_1").status_code == 200
    assert fake.subscriptions.count_documents({"status": "paid"}) == 1


def test_unknown_subscription_and_other_events_are_acknowledged_and_ignored(world):
    assert hook("subscription.charged", rsid="sub_zzz", pid="pay_9").json()["outcome"] == "unknown_subscription"
    assert hook("payment.captured", pid="pay_9").status_code == 200
    assert fake.subscriptions.count_documents({}) == 0


# ── renewals ─────────────────────────────────────────────────────────────────
def test_recurring_charge_extends_the_subscription_without_touching_status(world):
    sid = store()
    activated(sid)
    fake.stores.update_one({"_id": ObjectId(sid)}, {"$set": {"status": "active"}})       # the admin approved the first-time store
    end1 = fake.stores.find_one({"_id": ObjectId(sid)})["subscription_end"]
    r = hook("subscription.charged", pid="pay_2")
    assert r.json()["outcome"] == "renewed"
    st = fake.stores.find_one({"_id": ObjectId(sid)})
    assert st["status"] == "active"                                                       # no re-approval for a renewal
    assert st["subscription_end"] == end1 + timedelta(days=30)                            # chained from the previous end date
    assert fake.subscriptions.count_documents({"status": "paid"}) == 2 and fake.invoices.count_documents({}) == 2
    assert fake.autopay_mandates.find_one({})["paid_count"] == 2
    hook("subscription.charged", pid="pay_2", eid="evt_again")
    assert fake.invoices.count_documents({}) == 1 + 1                                      # a replayed renewal adds nothing


def test_renewal_after_the_subscription_expired_starts_today(world):
    sid = store()
    activated(sid)
    fake.stores.update_one({"_id": ObjectId(sid)}, {"$set": {"status": "active", "subscription_end": datetime(2020, 1, 1)}})
    fake.subscriptions.update_many({}, {"$set": {"end_date": datetime(2020, 1, 1)}})
    hook("subscription.charged", pid="pay_2")
    end = fake.stores.find_one({"_id": ObjectId(sid)})["subscription_end"]
    assert end > datetime.utcnow() + timedelta(days=28)


def test_renewal_with_a_wrong_amount_or_uncaptured_payment_extends_nothing(world):
    sid = store()
    activated(sid)
    before = fake.stores.find_one({"_id": ObjectId(sid)})["subscription_end"]
    assert hook("subscription.charged", pid="pay_2", amount=1).json()["outcome"] == "amount_mismatch"
    assert hook("subscription.charged", pid="pay_3", status="failed").json()["outcome"] == "payment_not_captured"
    assert fake.stores.find_one({"_id": ObjectId(sid)})["subscription_end"] == before
    assert fake.subscriptions.count_documents({"status": "paid"}) == 1


# ── failures / halted / cancelled notify and never extend ────────────────────
def test_failed_halted_and_cancelled_notify_the_merchant_and_extend_nothing(world):
    rz, pushed = world
    sid = store()
    activated(sid)
    before = fake.stores.find_one({"_id": ObjectId(sid)})["subscription_end"]
    hook("subscription.pending")
    md = fake.autopay_mandates.find_one({})
    assert md["status"] == "pending" and md["notice"]["kind"] == "payment_failed"
    assert c.get(f"/merchant/autopay/status?store_id={sid}", headers=HA).json()["autopay"]["notice"]["kind"] == "payment_failed"
    hook("subscription.halted")
    assert fake.autopay_mandates.find_one({})["status"] == "halted" and fake.autopay_mandates.find_one({})["notice"]["kind"] == "halted"
    hook("subscription.cancelled")
    assert fake.autopay_mandates.find_one({})["status"] == "cancelled"
    assert [t for _m, t in pushed] == ["AutoPay payment failed", "AutoPay stopped", "AutoPay cancelled"]
    assert fake.stores.find_one({"_id": ObjectId(sid)})["subscription_end"] == before
    assert fake.subscriptions.count_documents({"status": "paid"}) == 1


def test_a_late_event_never_revives_a_cancelled_mandate(world):
    sid = store()
    activated(sid)
    hook("subscription.cancelled")
    hook("subscription.authenticated", eid="e2")
    hook("subscription.activated", eid="e3")
    assert fake.autopay_mandates.find_one({})["status"] == "cancelled"


# ── cancel ───────────────────────────────────────────────────────────────────
def test_merchant_cancel_calls_razorpay_and_confirms_without_a_second_notice(world):
    rz, pushed = world
    sid = store()
    activated(sid)
    assert c.post("/merchant/autopay/cancel", json={"store_id": sid}, headers=HB).status_code == 404
    r = c.post("/merchant/autopay/cancel", json={"store_id": sid}, headers=HA)
    assert r.status_code == 200 and rz.count("/v1/subscriptions/sub_1/cancel") == 1
    assert fake.autopay_mandates.find_one({})["status"] == "cancelled"
    hook("subscription.cancelled")                                                         # Razorpay's confirmation
    assert pushed == [] and fake.autopay_mandates.find_one({})["notice"] is None
    assert c.post("/merchant/autopay/cancel", json={"store_id": sid}, headers=HA).status_code == 404
    st = fake.stores.find_one({"_id": ObjectId(sid)})
    assert st["subscription_end"]                                                           # the paid period is kept


def test_after_a_cancel_the_merchant_can_set_up_autopay_again(world):
    sid = store()
    activated(sid)
    c.post("/merchant/autopay/cancel", json={"store_id": sid}, headers=HA)
    assert start(sid).status_code == 200


# ── pure helpers ─────────────────────────────────────────────────────────────
def test_signature_helpers():
    assert AP.verify_checkout_signature("p", "s", csig("p", "s"), KEY_SECRET)
    assert not AP.verify_checkout_signature("p", "s", "", KEY_SECRET) and not AP.verify_checkout_signature("p", "s", csig("p", "s"), "")
    raw = b'{"a":1}'
    assert AP.verify_webhook_signature(raw, hmac.new(b"k", raw, hashlib.sha256).hexdigest(), "k")
    assert not AP.verify_webhook_signature(raw + b" ", hmac.new(b"k", raw, hashlib.sha256).hexdigest(), "k")
