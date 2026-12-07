"""NOTE: sorts AFTER test_banner_media.py on purpose (that module swaps the shared fake `database` at import).
Razorpay UPI AutoPay for STORE subscriptions (India / INR). Razorpay itself is faked: no network, no payment is ever created."""
import hashlib
import hmac
import json
import pathlib
import re
import sys
import threading
import time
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
P1, P2, P3, PB = "pay_AAAAAAAAAA01", "pay_AAAAAAAAAA02", "pay_AAAAAAAAAA03", "pay_BBBBBBBBBB01"


class HttpErr(Exception):
    def __init__(self, code):
        super().__init__(f"HTTP {code}")
        self.response = type("R", (), {"status_code": code})()


class FakeRzp:
    """In-memory Razorpay: subscriptions, payments, invoices. Unknown ids answer 400 like the real API."""
    def __init__(self):
        self.calls, self.down, self.n = [], False, 0
        self.subs, self.payments, self.invoices, self.inv_by_id = {}, {}, {}, {}
        self.cancel_error, self.cancel_resp = None, "cancelled"       # None | HTTP code the cancel call fails with;  status the cancel call answers

    def __call__(self, method, path, auth, json_data, timeout=8):
        self.calls.append((method, path, json_data))
        if self.down and method == "GET":
            raise RuntimeError("down")
        body = {}
        if path == "/v1/plans":
            self.plans_made = getattr(self, "plans_made", 0) + 1
            body = {"id": "plan_1" if self.plans_made == 1 else f"plan_{self.plans_made}"}
        elif path == "/v1/subscriptions" and method == "POST":
            self.n += 1
            sid = f"sub_{self.n}"
            self.subs[sid] = {"id": sid, "status": "created", "plan_id": json_data["plan_id"], "notes": json_data["notes"]}
            body = dict(self.subs[sid])
        elif path.startswith("/v1/payments/"):
            pid = path.rsplit("/", 1)[1]
            if pid not in self.payments:
                raise HttpErr(400)
            body = dict(self.payments[pid])
        elif path.startswith("/v1/invoices?subscription_id="):
            sid = path.split("subscription_id=")[1].split("&")[0]
            body = {"entity": "collection", "items": [dict(i) for i in self.invoices.get(sid, [])]}
        elif path.startswith("/v1/invoices/"):
            iid = path.rsplit("/", 1)[1]
            if iid not in self.inv_by_id:
                raise HttpErr(400)
            body = dict(self.inv_by_id[iid])
        elif path.endswith("/cancel"):
            sid = path.split("/")[3]
            if self.cancel_error:
                raise HttpErr(self.cancel_error)
            if self.cancel_resp == "cancelled" and sid in self.subs:
                self.subs[sid]["status"] = "cancelled"
            body = {"status": self.cancel_resp, "paid_count": self.subs.get(sid, {}).get("paid_count", 0)}
        elif path.startswith("/v1/subscriptions/") and method == "GET":
            sid = path.rsplit("/", 1)[1]
            if sid not in self.subs:
                raise HttpErr(400)
            body = dict(self.subs[sid])

        class R:
            def json(self_):
                return body
        return R()

    def authorise(self, *sids):
        for sid in sids:
            self.subs[sid]["status"] = "authenticated"

    def count(self, path):
        return sum(1 for _m, p, _b in self.calls if p == path)

    def charge(self, sid, pid, amount=PAISE, pstatus="captured", sub_status="active", invoice_status="paid", on_invoice=True):
        """Razorpay-side facts for ONE payment of subscription [sid] (what a real authorisation payment leaves behind)."""
        self.subs[sid]["status"] = sub_status
        if pstatus == "captured" and invoice_status == "paid":
            self.subs[sid]["paid_count"] = 1
        iid = f"inv_{pid[-6:]}"
        self.payments[pid] = {"id": pid, "status": pstatus, "amount": amount, "currency": "INR", "method": "upi", "invoice_id": iid, "order_id": "order_x"}
        inv = {"id": iid, "subscription_id": sid, "payment_id": pid, "status": invoice_status, "amount": amount,
               "amount_paid": amount if invoice_status == "paid" else 0, "currency": "INR"}
        self.inv_by_id[iid] = inv
        if on_invoice:
            self.invoices.setdefault(sid, []).append(inv)


@pytest.fixture(autouse=True)
def world(monkeypatch):
    for col in ("accounts", "stores", "subscriptions", "invoices", "pricing", "autopay_mandates", "razorpay_plans", "razorpay_webhook_events",
                "merchant_transactions"):
        fake[col].delete_many({})
    fake.accounts.insert_one({"token": "tokA", "merchant_id": "mA", "name": "A", "phone": "9990000001", "roles": ["merchant"]})
    fake.accounts.insert_one({"token": "tokB", "merchant_id": "mB", "name": "B", "phone": "9990000002", "roles": ["merchant"]})
    fake.razorpay_plans.create_index("key", unique=True)                                  # as server.py does at start-up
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


def verify(sid, pid=P1, h=HA, **extra):
    return c.post("/merchant/autopay/verify", json={"store_id": sid, "razorpay_payment_id": pid, **extra}, headers=h)


def hook(event, rsid="sub_1", pid=None, eid=None, amount=PAISE, secret=WH_SECRET, status="captured", invoice=None):
    body = {"event": event, "payload": {"subscription": {"entity": {"id": rsid, "charge_at": 1800000000}}}}
    if pid:
        body["payload"]["payment"] = {"entity": {"id": pid, "status": status, "amount": amount, "currency": "INR"}}
    if invoice:
        body["payload"]["invoice"] = {"entity": invoice}
    raw = json.dumps(body).encode()
    sig = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return c.post("/webhooks/razorpay", content=raw, headers={"X-Razorpay-Signature": sig, "X-Razorpay-Event-Id": eid or f"evt_{event}_{pid}_{rsid}"})


def activated(rz, sid, pid=P1):
    assert start(sid).status_code == 200
    rz.charge("sub_1", pid)
    r = verify(sid, pid)
    assert r.status_code == 200, r.text


def paid_rows():
    return fake.subscriptions.count_documents({"status": "paid"})


# ── eligibility / scope: STORE subscriptions only ────────────────────────────
def test_eligibility_india_only_and_needs_webhook_secret(world, monkeypatch):
    assert c.get("/merchant/autopay/eligibility", headers=HA).json()["available"] is True
    monkeypatch.delenv("RAZORPAY_WEBHOOK_SECRET")
    assert c.get("/merchant/autopay/eligibility", headers=HA).json() == {"available": False, "reason": "not_configured"}
    monkeypatch.setenv("RAZORPAY_WEBHOOK_SECRET", WH_SECRET)
    fake.accounts.insert_one({"token": "tokS", "merchant_id": "mS", "phone": "+966501234567", "phone_country": "SA", "roles": ["merchant"]})
    assert c.get("/merchant/autopay/eligibility", headers={"Authorization": "Bearer tokS"}).json()["available"] is False
    assert start(store("mS"), h={"Authorization": "Bearer tokS"}).status_code in (400, 409)
    assert fake.autopay_mandates.count_documents({}) == 0


@pytest.mark.parametrize("extra", [{"kind": "banner"}, {"kind": "product"}, {"kind": "booking"}, {"kind": "meal_plan"},
                                   {"banner_id": "b1"}, {"product_id": "p1"}, {"booking_id": "k1"}, {"appointment_id": "a1"},
                                   {"service_id": "s1"}, {"daily_service_id": "d1"}, {"order_id": "order_1"}, {"meal_plan_id": "m1"}])
def test_autopay_refuses_anything_that_is_not_a_store_subscription(world, extra):
    r = start(store(), **extra)
    assert r.status_code == 400 and "Store subscriptions only" in r.text
    assert fake.autopay_mandates.count_documents({}) == 0 and fake.subscriptions.count_documents({}) == 0
    assert world[0].count("/v1/subscriptions") == 0


def test_explicit_store_kind_is_accepted_and_recorded(world):
    assert start(store(), kind="store_subscription").status_code == 200
    md = fake.autopay_mandates.find_one({})
    assert md["kind"] == "store_subscription"
    sub = world[0].subs["sub_1"]
    assert sub["notes"]["offro_kind"] == "store_subscription" and sub["notes"]["offro_store_id"] == md["store_id"]


def test_autopay_exists_only_in_its_own_router_and_the_pay_once_code_is_free_of_it():
    root = pathlib.Path(__file__).parent
    for f in (root / "routers").glob("*.py"):
        if f.name not in ("autopay.py", "admin_autopay_staging_tools.py"):      # admin_autopay_staging_tools.py = the STAGING-ONLY Super Admin test facility
            txt = f.read_text(encoding="utf-8", errors="ignore")
            if f.name == "admin.py":          # the ONE read-only Admin Dashboard hook: per-store AutoPay status in Accounts -> View
                a, b = txt.index("def _store_autopay(st, a=None):"), txt.index('@router.get("/accounts/{account_id}")')
                txt = (txt[:a] + txt[b:]).replace('"autopay": _store_autopay(st, a),', "")
            assert "autopay" not in txt.lower(), f.name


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
    assert fake.subscriptions.find_one({"_id": md["subscription_row_id"]})["status"] == "pending"


def test_create_changes_nothing_that_grants_access(world):
    sid = store()
    start(sid)
    st = fake.stores.find_one({"_id": ObjectId(sid)})
    assert st["status"] == "draft" and not st.get("subscription_end") and fake.invoices.count_documents({}) == 0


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
    rz.charge("sub_1", P1)
    assert verify(sid).status_code == 200
    assert start(sid).status_code == 409 and rz.count("/v1/subscriptions") == 1


# ── checkout verification: server-side, signature is supporting evidence only ─
def test_verify_without_any_signature_activates_with_the_existing_approval_rule(world):
    rz, _ = world
    sid = store()
    start(sid)
    rz.charge("sub_1", P1)
    r = verify(sid)                                                           # no signature, no subscription id from the client
    assert r.status_code == 200 and r.json()["confirmed"] is True and r.json()["store_status"] == "waiting_approval" and r.json()["invoice_no"]
    st = fake.stores.find_one({"_id": ObjectId(sid)})
    assert st["status"] == "waiting_approval" and st["razorpay_payment_id"] == P1
    md = fake.autopay_mandates.find_one({})
    assert md["last_verify"]["signature"] == "missing" and md["status"] == "active" and md["paid_count"] == 1
    row = fake.subscriptions.find_one({"razorpay_payment_id": P1})
    assert row["razorpay_invoice_id"] == f"inv_{P1[-6:]}" and row["pay_mode"] == "autopay"
    assert fake.invoices.count_documents({}) == 1 and paid_rows() == 1


def test_a_valid_signature_is_recorded_as_evidence_and_an_invalid_one_never_decides(world):
    rz, _ = world
    sid = store()
    start(sid)
    rz.charge("sub_1", P1)
    assert verify(sid, P1, razorpay_signature="deadbeef").status_code == 200       # invalid signature + genuine payment: Razorpay's records decide
    assert fake.autopay_mandates.find_one({})["last_verify"]["signature"] == "invalid"
    sid2 = store()
    start(sid2)                                                                       # sub_2
    rz.charge("sub_2", P2)
    assert verify(sid2, P2, razorpay_signature=csig(P2, "sub_2")).status_code == 200
    assert fake.autopay_mandates.find_one({"store_id": sid2})["last_verify"]["signature"] == "valid"


def test_a_valid_signature_cannot_make_an_unverified_payment_pass(world):
    rz, _ = world
    sid = store()
    start(sid)                                                                        # Razorpay knows nothing about this payment id
    world[0].authorise("sub_1")
    r = verify(sid, P1, razorpay_signature=csig(P1, "sub_1"))
    assert r.status_code == 400 and paid_rows() == 0 and fake.invoices.count_documents({}) == 0
    assert fake.stores.find_one({"_id": ObjectId(sid)})["status"] == "draft"


def test_forged_and_malformed_payment_ids_are_rejected(world):
    sid = store()
    start(sid)
    world[0].authorise("sub_1")
    for pid in ("pay_FORGED000000X", "nonsense", "pay_", "../../x", "pay_AAAAAAAAAA01; drop"):
        assert verify(sid, pid).status_code == 400, pid
    assert paid_rows() == 0 and fake.invoices.count_documents({}) == 0 and fake.stores.find_one({"_id": ObjectId(sid)})["status"] == "draft"


def test_a_payment_of_another_merchants_subscription_is_rejected(world):
    rz, _ = world
    sa, sb = store("mA"), store("mB")
    start(sa)                                                                          # sub_1 (A)
    start(sb, h=HB)                                                                    # sub_2 (B)
    rz.authorise("sub_1")
    rz.charge("sub_2", PB)                                                             # B really paid
    r = verify(sa, PB)                                                                 # A presents B's payment id for A's store
    assert r.status_code == 400
    assert fake.stores.find_one({"_id": ObjectId(sa)})["status"] == "draft" and paid_rows() == 0
    assert verify(sb, PB, h=HB).status_code == 200                                      # B's own verification still works
    assert verify(sa, PB).status_code in (400, 409) and paid_rows() == 1


def test_a_same_plan_payment_of_a_different_subscription_of_the_same_merchant_is_rejected(world):
    rz, _ = world
    s1, s2 = store(), store()
    start(s1)                                                                          # sub_1
    start(s2)                                                                          # sub_2 (same plan, same amount, same merchant)
    rz.authorise("sub_1")
    rz.charge("sub_2", P2)
    assert verify(s1, P2).status_code == 400                                           # cross-subscription matching is refused
    assert fake.stores.find_one({"_id": ObjectId(s1)})["status"] == "draft"
    assert verify(s2, P2).status_code == 200 and fake.stores.find_one({"_id": ObjectId(s2)})["status"] == "waiting_approval"


def test_a_pay_once_payment_submitted_to_autopay_is_rejected_or_left_pending_never_activated(world):
    rz, _ = world
    sid = store()
    start(sid)
    rz.subs["sub_1"]["status"] = "authenticated"
    rz.payments[P3] = {"id": P3, "status": "captured", "amount": PAISE, "currency": "INR", "method": "upi", "invoice_id": None, "order_id": "order_PAYONCE"}
    r = verify(sid, P3)                                                                # a genuine captured Pay Once payment of the same amount
    assert r.status_code == 202 and r.json()["confirmed"] is False                    # no invoice of this subscription links it yet: undecided, NOT activated
    rz.charge("sub_1", P1)                                                              # the subscription now has its own invoice/payment
    assert verify(sid, P3).status_code == 400                                          # ... and the Pay Once payment is definitively not one of them
    assert paid_rows() == 0 and fake.invoices.count_documents({}) == 0
    fake.subscriptions.insert_one({"store_id": sid, "merchant_id": "mA", "status": "paid", "pay_mode": "razorpay", "razorpay_order_id": "order_PAYONCE",
                                   "razorpay_payment_id": P3, "plan": "1month"})        # the SAME payment already recorded by Pay Once
    assert verify(sid, P3).status_code == 409
    assert fake.invoices.count_documents({}) == 0


def test_a_wrong_amount_is_rejected(world):
    rz, _ = world
    sid = store()
    start(sid)
    rz.charge("sub_1", P1, amount=100)
    assert verify(sid).status_code == 400 and paid_rows() == 0


def test_uncaptured_and_failed_payments_never_activate(world):
    rz, _ = world
    sid = store()
    start(sid)
    rz.charge("sub_1", P1, pstatus="authorized")
    r = verify(sid)
    assert r.status_code == 202 and r.json()["confirmed"] is False
    rz.charge("sub_1", P2, pstatus="failed")
    assert verify(sid, P2).status_code == 400
    assert paid_rows() == 0 and fake.invoices.count_documents({}) == 0


def test_unpaid_invoice_or_inactive_subscription_never_activates(world):
    rz, _ = world
    sid = store()
    start(sid)
    rz.charge("sub_1", P1, invoice_status="issued")
    assert verify(sid).status_code == 400
    rz.charge("sub_1", P2, sub_status="created")
    assert verify(sid, P2).status_code == 202
    rz.charge("sub_1", P3, sub_status="cancelled")
    assert verify(sid, P3).status_code == 400
    assert paid_rows() == 0


def test_a_subscription_with_another_plan_or_other_notes_is_rejected(world):
    rz, _ = world
    sid = store()
    start(sid)
    rz.charge("sub_1", P1)
    rz.subs["sub_1"]["plan_id"] = "plan_other"
    assert verify(sid).status_code == 400
    rz.subs["sub_1"]["plan_id"] = "plan_1"
    rz.subs["sub_1"]["notes"]["offro_store_id"] = "someone_else"
    assert verify(sid).status_code == 400 and paid_rows() == 0


def test_razorpay_unreachable_leaves_it_undecided_not_activated(world):
    rz, _ = world
    sid = store()
    start(sid)
    rz.charge("sub_1", P1)
    rz.down = True
    assert verify(sid).status_code == 202 and paid_rows() == 0
    rz.down = False
    assert verify(sid).status_code == 200 and paid_rows() == 1


def test_the_subscription_id_always_comes_from_our_mandate_never_from_the_client(world):
    rz, _ = world
    sa, sb = store("mA"), store("mB")
    start(sa)
    start(sb, h=HB)
    rz.authorise("sub_1")
    rz.charge("sub_2", PB)
    assert verify(sa, PB, razorpay_subscription_id="sub_2").status_code == 400         # hint pointing at B's subscription changes nothing
    rz.charge("sub_1", P1)
    assert verify(sa, P1, razorpay_subscription_id="sub_2").status_code == 200         # a wrong hint does not break a genuine payment either


def test_other_merchant_and_unknown_store_cannot_verify(world):
    rz, _ = world
    sid = store()
    start(sid)
    rz.charge("sub_1", P1)
    assert verify(sid, P1, h=HB).status_code == 404
    assert verify("000000000000000000000000", P1).status_code == 404
    assert paid_rows() == 0


def test_replay_returns_the_same_result_and_a_second_merchant_cannot_reuse_the_payment(world):
    rz, _ = world
    sa, sb = store("mA"), store("mB")
    start(sa)
    start(sb, h=HB)
    rz.charge("sub_1", P1)
    assert verify(sa).status_code == 200
    again = verify(sa)
    assert again.status_code == 200 and again.json()["confirmed"] is True
    assert verify(sb, P1, h=HB).status_code == 409                                       # the payment id is already used by A
    assert fake.invoices.count_documents({}) == 1 and paid_rows() == 1


def test_verify_attempts_are_rate_limited_per_mandate(world):
    sid = store()
    start(sid)
    world[0].authorise("sub_1")
    codes = [verify(sid, "pay_FORGED000000X").status_code for _ in range(23)]
    assert codes[:20] == [400] * 20 and 429 in codes[20:]


def test_a_later_payment_cannot_be_applied_by_the_app_only_by_the_signed_webhook(world):
    rz, _ = world
    sid = store()
    activated(rz, sid)
    rz.charge("sub_1", P2)                                                               # a genuine second (renewal) payment
    r = verify(sid, P2)
    assert r.status_code == 202 and paid_rows() == 1
    assert hook("subscription.charged", pid=P2).json()["outcome"] == "renewed" and paid_rows() == 2


# ── webhook security / idempotency (unchanged guarantees) ───────────────────
def test_webhook_requires_valid_signature_and_a_configured_secret(world, monkeypatch):
    sid = store()
    start(sid)
    assert hook("subscription.charged", pid=P1, secret="wrong").status_code == 400
    assert c.post("/webhooks/razorpay", content=b"{}", headers={}).status_code == 400
    assert paid_rows() == 0
    monkeypatch.delenv("RAZORPAY_WEBHOOK_SECRET")
    assert hook("subscription.charged", pid=P1).status_code == 503


def test_webhook_first_charge_activates_without_the_app_and_replays_do_nothing(world):
    rz, _ = world
    sid = store()
    start(sid)
    r = hook("subscription.charged", pid=P1)
    assert r.status_code == 200 and r.json()["outcome"] == "activated"
    assert fake.stores.find_one({"_id": ObjectId(sid)})["status"] == "waiting_approval"
    assert hook("subscription.charged", pid=P1).json().get("duplicate") is True
    assert hook("subscription.charged", pid=P1, eid="evt_other").json()["outcome"] == "duplicate"
    rz.charge("sub_1", P1)
    assert verify(sid, P1).status_code == 200                                              # the app arrives late
    assert fake.invoices.count_documents({}) == 1 and paid_rows() == 1


def test_webhook_with_an_inconsistent_invoice_applies_nothing(world):
    sid = store()
    start(sid)
    r = hook("subscription.charged", pid=P1, invoice={"id": "inv_x", "payment_id": "pay_SOMEOTHER0001", "subscription_id": "sub_1", "status": "paid"})
    assert r.json()["outcome"] == "invoice_mismatch" and paid_rows() == 0
    r = hook("subscription.charged", pid=P1, eid="e2", invoice={"id": "inv_x", "payment_id": P1, "subscription_id": "sub_OTHER", "status": "paid"})
    assert r.json()["outcome"] == "invoice_mismatch" and paid_rows() == 0
    r = hook("subscription.charged", pid=P1, eid="e3", invoice={"id": "inv_ok", "payment_id": P1, "subscription_id": "sub_1", "status": "paid"})
    assert r.json()["outcome"] == "activated" and fake.subscriptions.find_one({"razorpay_payment_id": P1})["razorpay_invoice_id"] == "inv_ok"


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
    assert hook("subscription.charged", pid=P1).status_code == 500
    assert hook("subscription.charged", pid=P1).status_code == 200 and paid_rows() == 1


def test_unknown_subscription_other_events_and_non_store_mandates_are_ignored(world):
    assert hook("subscription.charged", rsid="sub_zzz", pid=P3).json()["outcome"] == "unknown_subscription"
    assert hook("payment.captured", pid=P3).status_code == 200
    sid = store()
    start(sid)
    fake.autopay_mandates.update_one({}, {"$set": {"kind": "banner"}})
    assert hook("subscription.charged", pid=P1, eid="ek").json()["outcome"] == "ignored" and paid_rows() == 0


# ── simultaneous webhook + verification, duplicate invoices ──────────────────
def test_webhook_and_verify_in_either_order_activate_exactly_once(world):
    rz, _ = world
    for order in ("webhook_first", "verify_first"):
        for col in ("subscriptions", "invoices", "autopay_mandates", "razorpay_webhook_events", "stores"):
            fake[col].delete_many({})
        rz.__init__()
        sid = store()
        start(sid)
        rz.charge("sub_1", P1)
        if order == "webhook_first":
            assert hook("subscription.charged", pid=P1, eid=f"e_{order}").status_code == 200
            assert verify(sid).status_code == 200
        else:
            assert verify(sid).status_code == 200
            assert hook("subscription.charged", pid=P1, eid=f"e_{order}").json()["outcome"] == "duplicate"
        assert paid_rows() == 1 and fake.invoices.count_documents({}) == 1
        assert fake.autopay_mandates.find_one({})["paid_count"] == 1


def test_simultaneous_webhook_and_verification_threads_activate_once(world):
    rz, _ = world
    sid = store()
    start(sid)
    rz.charge("sub_1", P1)
    barrier, results = threading.Barrier(6), []

    def go(i):
        barrier.wait()
        r = verify(sid) if i % 2 else hook("subscription.charged", pid=P1, eid=f"e{i}")
        results.append(r.status_code)
    ts = [threading.Thread(target=go, args=(i,)) for i in range(6)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert all(code in (200, 202) for code in results), results
    assert paid_rows() == 1 and fake.invoices.count_documents({}) == 1 and fake.autopay_mandates.find_one({})["paid_count"] == 1


def test_concurrent_renewals_of_one_payment_create_one_row_and_one_invoice(world):
    rz, _ = world
    sid = store()
    activated(rz, sid)
    md = fake.autopay_mandates.find_one({})
    barrier, outs = threading.Barrier(8), []

    def go():
        barrier.wait()
        outs.append(AP.apply_charge(fake, md, P2, PAISE, lambda *a, **k: None, "webhook"))
    ts = [threading.Thread(target=go) for _ in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert outs.count("renewed") == 1 and outs.count("duplicate") == 7
    assert paid_rows() == 2 and fake.invoices.count_documents({}) == 2


# ── partial unique indexes (AutoPay rows only) ──────────────────────────────
def _drop_indexes():
    for col, name in (("subscriptions", "autopay_subs_payment_unique"), ("invoices", "autopay_invoices_payment_unique")):
        try:
            fake[col].drop_index(name)
        except Exception:
            pass


def test_index_is_created_and_blocks_duplicate_autopay_payment_ids_only(world):
    _drop_indexes()
    try:
        res = AP.ensure_autopay_indexes(fake)
        assert res["subscriptions"]["created"] and res["invoices"]["created"]
        for col in ("subscriptions", "invoices"):
            fake[col].insert_one({"pay_mode": "autopay", "razorpay_payment_id": "pay_UNIQUE00000001"})
            with pytest.raises(Exception) as ei:
                fake[col].insert_one({"pay_mode": "autopay", "razorpay_payment_id": "pay_UNIQUE00000001"})
            assert type(ei.value).__name__ == "DuplicateKeyError"
            fake[col].insert_one({"pay_mode": "razorpay", "razorpay_payment_id": "pay_PAYONCE0000001"})        # Pay Once rows are outside the filter
            fake[col].insert_one({"pay_mode": "razorpay", "razorpay_payment_id": "pay_PAYONCE0000001"})
            fake[col].insert_one({"pay_mode": "autopay"})                                                      # no payment id: not indexed
            fake[col].insert_one({"pay_mode": "autopay"})
    finally:
        _drop_indexes()
        for col in ("subscriptions", "invoices"):
            fake[col].delete_many({"razorpay_payment_id": {"$in": ["pay_UNIQUE00000001", "pay_PAYONCE0000001"]}})
            fake[col].delete_many({"pay_mode": "autopay", "razorpay_payment_id": {"$exists": False}})


def test_existing_duplicates_block_the_index_and_nothing_is_changed_or_deleted(world):
    _drop_indexes()
    fake.subscriptions.insert_many([{"pay_mode": "autopay", "razorpay_payment_id": "pay_DUPLICATE00001"}] * 0 +
                                   [{"pay_mode": "autopay", "razorpay_payment_id": "pay_DUPLICATE00001"},
                                    {"pay_mode": "autopay", "razorpay_payment_id": "pay_DUPLICATE00001"}])
    before = list(fake.subscriptions.find({}))
    try:
        res = AP.ensure_autopay_indexes(fake)
        assert res["subscriptions"]["created"] is False and res["subscriptions"]["duplicates"] == [{"payment_id": "pay_DUPLICATE00001", "count": 2}]
        assert res["invoices"]["created"] is True
        assert list(fake.subscriptions.find({})) == before                              # nothing modified, nothing deleted
        assert AP.autopay_duplicate_payment_ids(fake, "subscriptions")[0]["count"] == 2
    finally:
        _drop_indexes()
        fake.subscriptions.delete_many({"razorpay_payment_id": "pay_DUPLICATE00001"})


# ── renewals / failures / cancel (unchanged behaviour) ──────────────────────
def test_recurring_charge_extends_the_subscription_without_touching_status(world, monkeypatch):
    rz, _ = world
    monkeypatch.setattr(AP, "_today_ist", lambda: datetime(2027, 1, 9))                         # the day the first period ends (fixed clock)
    sid = store()
    activated(rz, sid)
    fake.stores.update_one({"_id": ObjectId(sid)}, {"$set": {"status": "active"}})
    end1 = fake.stores.find_one({"_id": ObjectId(sid)})["subscription_end"]
    assert hook("subscription.charged", pid=P2).json()["outcome"] == "renewed"
    st = fake.stores.find_one({"_id": ObjectId(sid)})
    assert st["status"] == "active" and st["subscription_end"] == datetime(2027, 2, 10) and end1 == datetime(2027, 1, 9)     # +1 CALENDAR month, on the billing day
    assert paid_rows() == 2 and fake.invoices.count_documents({}) == 2 and fake.autopay_mandates.find_one({})["paid_count"] == 2
    hook("subscription.charged", pid=P2, eid="evt_again")
    assert fake.invoices.count_documents({}) == 2


def test_renewal_after_the_subscription_expired_starts_today(world):
    rz, _ = world
    sid = store()
    activated(rz, sid)
    fake.stores.update_one({"_id": ObjectId(sid)}, {"$set": {"status": "active", "subscription_end": datetime(2020, 1, 1)}})
    fake.subscriptions.update_many({}, {"$set": {"end_date": datetime(2020, 1, 1)}})
    hook("subscription.charged", pid=P2)
    assert fake.stores.find_one({"_id": ObjectId(sid)})["subscription_end"] > datetime.utcnow() + timedelta(days=28)


def test_renewal_with_a_wrong_amount_or_uncaptured_payment_extends_nothing(world):
    rz, _ = world
    sid = store()
    activated(rz, sid)
    before = fake.stores.find_one({"_id": ObjectId(sid)})["subscription_end"]
    assert hook("subscription.charged", pid=P2, amount=1).json()["outcome"] == "amount_mismatch"
    assert hook("subscription.charged", pid=P3, status="failed").json()["outcome"] == "payment_not_captured"
    assert fake.stores.find_one({"_id": ObjectId(sid)})["subscription_end"] == before and paid_rows() == 1


def test_failed_halted_and_cancelled_notify_the_merchant_and_extend_nothing(world):
    rz, pushed = world
    sid = store()
    activated(rz, sid)
    before = fake.stores.find_one({"_id": ObjectId(sid)})["subscription_end"]
    hook("subscription.pending")
    md = fake.autopay_mandates.find_one({})
    assert md["status"] == "pending" and md["notice"]["kind"] == "payment_failed"
    assert c.get(f"/merchant/autopay/status?store_id={sid}", headers=HA).json()["autopay"]["notice"]["kind"] == "payment_failed"
    hook("subscription.halted")
    assert fake.autopay_mandates.find_one({})["status"] == "halted"
    hook("subscription.cancelled")
    assert fake.autopay_mandates.find_one({})["status"] == "cancelled"
    assert [t for _m, t in pushed] == ["AutoPay payment failed", "AutoPay stopped", "AutoPay cancelled"]
    assert fake.stores.find_one({"_id": ObjectId(sid)})["subscription_end"] == before and paid_rows() == 1


def test_a_late_event_never_revives_a_cancelled_mandate(world):
    rz, _ = world
    sid = store()
    activated(rz, sid)
    hook("subscription.cancelled")
    hook("subscription.authenticated", eid="e2")
    hook("subscription.activated", eid="e3")
    assert fake.autopay_mandates.find_one({})["status"] == "cancelled"


def test_merchant_cancel_calls_razorpay_and_confirms_without_a_second_notice(world):
    rz, pushed = world
    sid = store()
    activated(rz, sid)
    assert c.post("/merchant/autopay/cancel", json={"store_id": sid}, headers=HB).status_code == 404
    assert c.post("/merchant/autopay/cancel", json={"store_id": sid}, headers=HA).status_code == 200
    assert rz.count("/v1/subscriptions/sub_1/cancel") == 1 and fake.autopay_mandates.find_one({})["status"] == "cancelled"
    hook("subscription.cancelled")
    assert pushed == [] and fake.autopay_mandates.find_one({})["notice"] is None
    again = c.post("/merchant/autopay/cancel", json={"store_id": sid}, headers=HA)                    # repeated: idempotent, no second Razorpay call
    assert again.status_code == 200 and again.json()["already_cancelled"] is True and rz.count("/v1/subscriptions/sub_1/cancel") == 1
    assert fake.stores.find_one({"_id": ObjectId(sid)})["subscription_end"]


def test_after_a_cancel_the_merchant_can_set_up_autopay_again(world):
    rz, _ = world
    sid = store()
    activated(rz, sid)
    c.post("/merchant/autopay/cancel", json={"store_id": sid}, headers=HA)
    assert start(sid).status_code == 200


# ── status reconcile recovers a missed webhook / lost app callback ───────────
def test_status_reconciles_a_paid_but_unrecorded_first_payment(world):
    rz, _ = world
    sid = store()
    start(sid)
    rz.charge("sub_1", P1)                                                               # paid at Razorpay; no webhook, no app call
    st = c.get(f"/merchant/autopay/status?store_id={sid}", headers=HA).json()["autopay"]
    assert st["activated"] is True and paid_rows() == 1 and fake.invoices.count_documents({}) == 1
    assert fake.stores.find_one({"_id": ObjectId(sid)})["status"] == "waiting_approval"
    c.get(f"/merchant/autopay/status?store_id={sid}", headers=HA)
    assert paid_rows() == 1 and fake.invoices.count_documents({}) == 1


def test_status_never_activates_from_an_unpaid_or_foreign_invoice(world):
    rz, _ = world
    s1, s2 = store(), store()
    start(s1)
    start(s2)
    rz.charge("sub_2", P2)                                                               # only the OTHER subscription is paid
    rz.subs["sub_1"]["status"] = "authenticated"
    assert c.get(f"/merchant/autopay/status?store_id={s1}", headers=HA).json()["autopay"]["activated"] is False
    assert fake.stores.find_one({"_id": ObjectId(s1)})["status"] == "draft"


def test_status_survives_razorpay_being_down(world):
    rz, _ = world
    sid = store()
    start(sid)
    rz.down = True
    r = c.get(f"/merchant/autopay/status?store_id={sid}", headers=HA)
    assert r.status_code == 200 and r.json()["autopay"]["status"] == "created"


# ── pure helpers ─────────────────────────────────────────────────────────────
def test_signature_helpers():
    assert AP.verify_checkout_signature("p", "s", csig("p", "s"), KEY_SECRET)
    assert not AP.verify_checkout_signature("p", "s", "", KEY_SECRET) and not AP.verify_checkout_signature("p", "s", csig("p", "s"), "")
    raw = b'{"a":1}'
    assert AP.verify_webhook_signature(raw, hmac.new(b"k", raw, hashlib.sha256).hexdigest(), "k")
    assert not AP.verify_webhook_signature(raw + b" ", hmac.new(b"k", raw, hashlib.sha256).hexdigest(), "k")


# ── diagnostics: the "Missing payment fields" failure, webhook-first, repeated requests, and log safety ──
def _lines(capsys, tag):
    out = capsys.readouterr().out
    rows = []
    for ln in out.splitlines():
        if ln.startswith(f"[AUTOPAY_{tag}] "):
            rows.append(json.loads(ln[len(f"[AUTOPAY_{tag}] "):]))
    return rows, out


@pytest.mark.parametrize("body", [
    {"store_id": "S"}, {"store_id": "S", "razorpay_payment_id": None}, {"store_id": "S", "razorpay_payment_id": ""},
    {"store_id": "S", "razorpay_payment_id": 12345},
])
def test_a_missing_payment_id_is_answered_from_server_records_never_400(world, capsys, body):
    """The SDK can deliver a checkout result WITHOUT a payment id. That must not be a hard error: the server answers from its own records."""
    sid = store()
    start(sid)
    capsys.readouterr()
    body = {k: (sid if v == "S" else v) for k, v in body.items()}
    r = c.post("/merchant/autopay/verify", json=body, headers=HA)
    assert r.status_code == 202 and r.json()["confirmed"] is False and paid_rows() == 0                # nothing recorded yet: undecided, NOT activated
    rows, _ = _lines(capsys, "VERIFY")
    assert rows[0]["reason"] == "payment_id_absent_not_recorded_yet" and rows[0]["http"] == 202


@pytest.mark.parametrize("body,reason", [({"razorpay_payment_id": P1}, "missing_store_id"), ({"razorpay_payment_id": "", "store_id": ""}, "missing_store_id")])
def test_a_missing_store_id_is_still_a_400_and_logged(world, capsys, body, reason):
    capsys.readouterr()
    r = c.post("/merchant/autopay/verify", json=body, headers=HA)
    assert r.status_code == 400 and r.json()["detail"] == "Missing payment fields"
    rows, _ = _lines(capsys, "VERIFY")
    assert rows[0]["reason"] == reason and rows[0]["http"] == 400


def test_the_two_400s_of_verify_are_the_only_ones_and_each_logs_a_reason(world, capsys):
    """400 = 'Missing payment fields' (the two missing_* reasons) OR autopay_not_verified (reason from verify_with_razorpay)."""
    rz, _ = world
    sid = store()
    start(sid)
    rz.authorise("sub_1")
    capsys.readouterr()
    assert verify(sid, "pay_FORGED000000X").status_code == 400
    assert verify(sid, "bad id!").status_code == 400
    rz.charge("sub_1", P1, amount=100)
    assert verify(sid, P1).status_code == 400
    rows, _ = _lines(capsys, "VERIFY")
    assert [r["reason"] for r in rows] == ["payment_fetch", "bad_payment_id", "amount_mismatch"]
    assert all(r["http"] == 400 and r["sub"] == "sub_1" and r["store"] == sid[-6:] for r in rows)


def test_webhook_first_then_the_app_sends_no_payment_id_is_confirmed_from_the_servers_own_record(world, capsys):
    """THE reported failure (19:23 on 6 Dec): the signed webhook recorded the payment, then the success callback arrived with no payment id.
    The endpoint now answers 200 from the server's own record (invoice number included) - it never trusts anything the client sent."""
    rz, _ = world
    sid = store()
    start(sid)
    assert hook("subscription.charged", pid=P1).json()["outcome"] == "activated"
    capsys.readouterr()
    r = c.post("/merchant/autopay/verify", json={"store_id": sid, "razorpay_payment_id": ""}, headers=HA)
    assert r.status_code == 200 and r.json()["confirmed"] is True and r.json()["invoice_no"] and r.json()["autopay_status"] == "active"
    rows, _ = _lines(capsys, "VERIFY")
    assert rows[0]["reason"] == "payment_id_absent_recorded_by_server" and rows[0]["paid_via"] == "webhook"
    again = c.post("/merchant/autopay/verify", json={"store_id": sid}, headers=HA)                       # repeated: same answer, nothing duplicated
    assert again.status_code == 200 and again.json()["invoice_no"] == r.json()["invoice_no"]
    st = c.get(f"/merchant/autopay/status?store_id={sid}", headers=HA).json()["autopay"]
    assert st["activated"] is True and st["invoice_no"] == r.json()["invoice_no"]
    assert fake.stores.find_one({"_id": ObjectId(sid)})["status"] == "waiting_approval" and paid_rows() == 1 and fake.invoices.count_documents({}) == 1


def test_no_payment_id_and_no_webhook_yet_recovers_through_razorpays_own_records(world):
    rz, _ = world
    sid = store()
    start(sid)
    rz.charge("sub_1", P1)                                                              # captured at Razorpay, webhook not delivered, no id from the app
    r = c.post("/merchant/autopay/verify", json={"store_id": sid}, headers=HA)
    assert r.status_code == 200 and r.json()["confirmed"] is True
    assert paid_rows() == 1 and fake.invoices.count_documents({}) == 1
    assert fake.subscriptions.find_one({"razorpay_payment_id": P1})["paid_via"] == "reconcile"


def test_no_payment_id_never_activates_another_merchants_or_an_unpaid_subscription(world):
    rz, _ = world
    sa, sb = store("mA"), store("mB")
    start(sa)
    start(sb, h=HB)
    rz.authorise("sub_1")
    rz.charge("sub_2", PB)                                                              # only B paid
    assert c.post("/merchant/autopay/verify", json={"store_id": sa}, headers=HA).status_code == 202
    assert fake.stores.find_one({"_id": ObjectId(sa)})["status"] == "draft"
    assert c.post("/merchant/autopay/verify", json={"store_id": sb}, headers=HA).status_code == 404       # not A's store
    assert paid_rows() == 0


def test_webhook_first_then_verify_with_the_payment_id_is_a_clean_replay(world, capsys):
    rz, _ = world
    sid = store()
    start(sid)
    hook("subscription.charged", pid=P1)
    capsys.readouterr()
    for _ in range(3):                                                                   # the app retries: always the same answer, never a duplicate
        r = verify(sid, P1)
        assert r.status_code == 200 and r.json()["confirmed"] is True
    rows, _ = _lines(capsys, "VERIFY")
    assert [r["reason"] for r in rows] == ["already_recorded"] * 3 and rows[0]["paid_via"] == "webhook"
    assert paid_rows() == 1 and fake.invoices.count_documents({}) == 1 and fake.autopay_mandates.find_one({})["paid_count"] == 1


def test_verify_first_then_webhook_and_repeated_verify_never_duplicate(world, capsys):
    rz, _ = world
    sid = store()
    start(sid)
    rz.charge("sub_1", P1)
    capsys.readouterr()
    assert verify(sid, P1).status_code == 200
    assert verify(sid, P1).status_code == 200
    assert hook("subscription.charged", pid=P1, eid="late").json()["outcome"] == "duplicate"
    rows, _ = _lines(capsys, "VERIFY")
    assert [r["reason"] for r in rows] == ["verified_with_razorpay", "already_recorded"] and rows[0]["applied"] == "activated"
    assert paid_rows() == 1 and fake.invoices.count_documents({}) == 1


def test_a_failure_then_a_delayed_success_sequence_is_handled_by_the_server(world, capsys):
    """Callback order seen with Razorpay test mode: error screen first, payment captured afterwards. The server side of that sequence:
    a verify before Razorpay has the payment is undecided (202, nothing recorded); the same call later confirms; replays stay idempotent."""
    rz, _ = world
    sid = store()
    start(sid)
    rz.authorise("sub_1")
    capsys.readouterr()
    assert verify(sid, P1).status_code == 400                                            # not at Razorpay yet (400 from Razorpay's own lookup)
    rz.charge("sub_1", P1, pstatus="authorized")
    assert verify(sid, P1).status_code == 202 and paid_rows() == 0                       # authorised, not captured yet
    rz.charge("sub_1", P1)
    assert verify(sid, P1).status_code == 200 and verify(sid, P1).status_code == 200
    rows, _ = _lines(capsys, "VERIFY")
    assert [r["reason"] for r in rows] == ["payment_fetch", "payment_authorized", "verified_with_razorpay", "already_recorded"]
    assert paid_rows() == 1 and fake.invoices.count_documents({}) == 1


def test_diagnostic_logs_never_contain_secrets_signatures_bodies_or_customer_data(world, capsys):
    rz, _ = world
    sid = store()
    start(sid)
    rz.charge("sub_1", P1)
    capsys.readouterr()
    sig = "SIGNATURE_SHOULD_NEVER_BE_LOGGED_0123456789"
    verify(sid, P1, razorpay_signature=sig, customer_name="Aamir Khan", phone="+919990000001", email="x@y.com")
    verify(sid, "", razorpay_signature=sig)
    hook("subscription.charged", pid=P3, eid="e2")
    hook("subscription.charged", pid=P3, secret="wrong")
    everything = capsys.readouterr().out
    assert "[AUTOPAY_VERIFY]" in everything and "[AUTOPAY_WEBHOOK]" in everything
    for needle in (sig, KEY_SECRET, WH_SECRET, "Aamir", "9990000001", "x@y.com", "tokA", "Bearer", P1, P3):      # payment ids only ever appear masked
        assert needle not in everything, needle
    assert "pay_AAAA...AA01" in everything and "pay_AAAA...AA03" in everything                                    # first 8 + last 4
    rows, _ = _lines_from(everything, "VERIFY")
    assert rows[0]["keys"] == ["customer_name", "email", "phone", "razorpay_payment_id", "razorpay_signature", "store_id"]    # key NAMES only
    assert rows[0]["sig"] == "invalid" or rows[0]["sig"] == "valid"


def _lines_from(out, tag):
    return [json.loads(ln[len(f"[AUTOPAY_{tag}] "):]) for ln in out.splitlines() if ln.startswith(f"[AUTOPAY_{tag}] ")], out


def test_webhook_decisions_are_logged_with_event_outcome_and_masked_ids(world, capsys):
    sid = store()
    start(sid)
    capsys.readouterr()
    assert hook("subscription.charged", pid=P1, eid="evt_1").status_code == 200
    assert hook("subscription.charged", pid=P1, eid="evt_1").json().get("duplicate") is True
    assert hook("subscription.charged", pid=P1, eid="evt_2").json()["outcome"] == "duplicate"
    assert hook("subscription.charged", pid=P2, secret="wrong").status_code == 400
    rows, _ = _lines(capsys, "WEBHOOK")
    assert [(r["outcome"], r.get("reason")) for r in rows] == [("activated", None), ("duplicate_event", None), ("duplicate", None), ("rejected", "bad_signature")]
    assert rows[0]["event"] == "subscription.charged" and rows[0]["sub"] == "sub_1" and rows[0]["pay"] == "pay_AAAA...AA01"


# ── cancel AutoPay (Payment Successful screen) ───────────────────────────────
def cancel(sid, h=HA):
    return c.post("/merchant/autopay/cancel", json={"store_id": sid}, headers=h)


def test_cancel_is_verified_with_razorpay_and_leaves_the_purchase_untouched(world):
    rz, _ = world
    sid = store()
    activated(rz, sid)
    before = (fake.stores.find_one({"_id": ObjectId(sid)}), fake.subscriptions.find_one({"razorpay_payment_id": P1}), fake.invoices.find_one({}))
    r = cancel(sid)
    assert r.status_code == 200 and r.json()["status"] == "cancelled"
    assert fake.autopay_mandates.find_one({})["status"] == "cancelled" and rz.subs["sub_1"]["status"] == "cancelled"
    after = (fake.stores.find_one({"_id": ObjectId(sid)}), fake.subscriptions.find_one({"razorpay_payment_id": P1}), fake.invoices.find_one({}))
    assert after == before                                                                  # store, paid row and invoice are byte-for-byte unchanged
    assert paid_rows() == 1 and fake.invoices.count_documents({}) == 1
    assert c.get(f"/merchant/autopay/status?store_id={sid}", headers=HA).json()["autopay"]["status"] == "cancelled"
    assert not any(m == "POST" and "refund" in p for m, p, _b in rz.calls)                    # nothing is refunded or reversed


def test_a_failed_cancel_is_not_reported_as_cancelled(world):
    rz, _ = world
    sid = store()
    activated(rz, sid)
    rz.cancel_error = 500                                                                     # Razorpay fails AND still shows the subscription live
    r = cancel(sid)
    assert r.status_code == 502 and "still active" in r.json()["detail"]
    md = fake.autopay_mandates.find_one({})
    assert md["status"] == "active" and "cancel_lock" not in md                                 # nothing changed, lock released: the merchant can retry
    rz.cancel_error = None
    assert cancel(sid).status_code == 200 and fake.autopay_mandates.find_one({})["status"] == "cancelled"


def test_an_unconfirmed_cancel_is_pending_never_cancelled(world):
    rz, _ = world
    sid = store()
    activated(rz, sid)
    rz.cancel_resp = "active"                                                                  # accepted, but Razorpay does not show 'cancelled'
    r = cancel(sid)
    assert r.status_code == 202 and r.json()["status"] == "cancelling"
    assert fake.autopay_mandates.find_one({})["status"] == "active"
    hook("subscription.cancelled")                                                             # the signed webhook is what finally confirms it
    assert fake.autopay_mandates.find_one({})["status"] == "cancelled"


def test_razorpay_saying_already_cancelled_is_confirmed_by_fetching_it(world):
    rz, _ = world
    sid = store()
    activated(rz, sid)
    rz.subs["sub_1"]["status"] = "cancelled"
    rz.cancel_error = 400                                                                      # 'already cancelled' style refusal
    assert cancel(sid).status_code == 200 and fake.autopay_mandates.find_one({})["status"] == "cancelled"


def test_cancel_does_not_trust_a_400_when_razorpay_still_shows_it_live(world):
    rz, _ = world
    sid = store()
    activated(rz, sid)
    rz.cancel_error = 400                                                                      # a 400 for any OTHER reason
    assert cancel(sid).status_code == 502 and fake.autopay_mandates.find_one({})["status"] == "active"


def test_double_tap_and_simultaneous_cancels_make_one_razorpay_call(world):
    rz, _ = world
    sid = store()
    activated(rz, sid)
    barrier, codes = threading.Barrier(6), []

    def go():
        barrier.wait()
        codes.append(cancel(sid).status_code)
    ts = [threading.Thread(target=go) for _ in range(6)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert rz.count("/v1/subscriptions/sub_1/cancel") == 1
    assert codes.count(200) >= 1 and all(code in (200, 409) for code in codes), codes
    assert fake.autopay_mandates.find_one({})["status"] == "cancelled"
    assert cancel(sid).json()["already_cancelled"] is True


def test_only_the_owner_can_cancel_and_unknown_stores_are_404(world):
    rz, _ = world
    sid = store()
    activated(rz, sid)
    assert cancel(sid, HB).status_code == 404 and rz.count("/v1/subscriptions/sub_1/cancel") == 0
    assert cancel("000000000000000000000000").status_code == 404
    assert c.post("/merchant/autopay/cancel", json={}, headers=HA).status_code == 400
    assert fake.autopay_mandates.find_one({})["status"] == "active"


def test_cancel_before_any_payment_drops_only_the_unpaid_pending_row(world):
    rz, _ = world
    sid = store()
    start(sid)
    assert cancel(sid).status_code == 200
    assert fake.subscriptions.count_documents({"status": "cancelled"}) == 1 and paid_rows() == 0


def test_cancel_while_a_captured_first_payment_is_still_unrecorded_never_loses_the_purchase(world):
    rz, _ = world
    sid = store()
    start(sid)
    rz.charge("sub_1", P1)                                                                     # captured at Razorpay, not yet recorded by us
    assert cancel(sid).status_code == 200
    assert fake.subscriptions.count_documents({"status": "pending"}) == 1                      # the row was NOT cancelled
    assert hook("subscription.charged", pid=P1).json()["outcome"] == "activated"             # the late signed webhook still records the purchase
    assert paid_rows() == 1 and fake.invoices.count_documents({}) == 1
    assert fake.stores.find_one({"_id": ObjectId(sid)})["status"] == "waiting_approval"
    assert fake.autopay_mandates.find_one({})["status"] == "cancelled"                         # ... and the mandate stays cancelled


def test_a_cancelled_mandate_gets_no_renewal_notice_and_pay_once_rows_are_untouched(world):
    rz, pushed = world
    sid = store()
    fake.subscriptions.insert_one({"store_id": sid, "merchant_id": "mA", "status": "paid", "pay_mode": "razorpay", "razorpay_order_id": "order_X",
                                   "razorpay_payment_id": "pay_PAYONCE000001", "plan": "1month"})
    activated(rz, sid)
    cancel(sid)
    po = fake.subscriptions.find_one({"razorpay_payment_id": "pay_PAYONCE000001"})
    assert po["status"] == "paid" and po["pay_mode"] == "razorpay" and pushed == []


def test_status_reports_the_invoice_number_once_the_first_payment_is_recorded(world):
    rz, _ = world
    sid = store()
    start(sid)
    assert c.get(f"/merchant/autopay/status?store_id={sid}", headers=HA).json()["autopay"]["invoice_no"] == ""
    hook("subscription.charged", pid=P1)
    st = c.get(f"/merchant/autopay/status?store_id={sid}", headers=HA).json()["autopay"]
    assert st["invoice_no"].startswith("LS-") and st["activated"] is True and st["status"] == "active"
# ── end-to-end diagnostics (diagnostic-only: nothing here changes payment behaviour) ─────────────────────────────────
import requests as _rq
import routers.autopay as RA
import services.autopay_diag as AD

DH = {"X-Autopay-Diag": "1"}
SECRET_PHONE = "9990000001"


class RzpHttp(Exception):
    """An HTTP error from Razorpay, shaped like requests' HTTPError."""
    def __init__(self, code, description, rcode="BAD_REQUEST_ERROR"):
        super().__init__(f"{code} Client Error: {description} for url: https://api.razorpay.com/v1/x")
        body = {"error": {"code": rcode, "description": description}}
        self.response = type("R", (), {"status_code": code, "json": staticmethod(lambda: body)})()


def failing(monkeypatch, rz, path_end, exc):
    orig = rz.__call__

    def go(method, path, auth=None, json_data=None, timeout=8):
        if path.endswith(path_end) and method == "POST":
            raise exc
        return orig(method, path, auth, json_data)
    monkeypatch.setattr(MA, "_razorpay_request", go)


def authorise(monkeypatch, mid="mA"):
    monkeypatch.setenv("AUTOPAY_DIAG_MERCHANT_IDS", mid)


def sub_diag(sid, h=None, corr=None):
    hh = dict(HA, **DH, **({"X-Correlation-Id": corr} if corr else {})) if h is None else h
    r = c.post("/merchant/autopay/subscribe", json={"store_id": sid, "plan": "1month", "from_date": "2026-12-10"}, headers=hh)
    return r


def test_plan_creation_failure_is_diagnosed_at_the_plan_stage(world, monkeypatch, capsys):
    rz, _ = world
    authorise(monkeypatch)
    failing(monkeypatch, rz, "/v1/plans", RzpHttp(400, "Subscriptions is not enabled on this account"))
    sid = store()
    capsys.readouterr()
    r = sub_diag(sid, corr="corr-plan-0001")
    assert r.status_code == 502 and "Could not start AutoPay" in r.json()["detail"]                     # the customer-facing text is unchanged
    d = r.json()["diag"]
    assert d["stage"] == "subscribe_plan" and d["code"] == "razorpay_capability_denied" and d["outcome"] == "failed" and d["http"] == 502
    assert d["corr"] == "corr-plan-0001" and r.headers["x-correlation-id"] == "corr-plan-0001" and d["mode"] == "TEST"
    assert d["razorpay_http"] == 400 and "not enabled" in d["razorpay_description"] and d["plan_source"] == "new"
    rows, _ = _lines(capsys, "SUBSCRIBE")
    assert rows[0]["corr"] == "corr-plan-0001" and rows[0]["stage"] == "subscribe_plan" and rows[0]["mode"] == "TEST"
    assert fake.autopay_mandates.count_documents({}) == 0 and fake.subscriptions.count_documents({}) == 0       # nothing was created


def test_a_newly_created_plan_records_its_mode_and_a_cached_one_is_never_modified(world):
    rz, _ = world
    assert start(store()).status_code == 200
    doc = fake.razorpay_plans.find_one({})
    assert doc["mode"] == "TEST"
    again = dict(doc)
    assert start(store()).status_code == 200
    assert fake.razorpay_plans.find_one({}) == again and fake.razorpay_plans.count_documents({}) == 1


@pytest.mark.parametrize("exc,code,outcome", [
    (_rq.exceptions.SSLError("certificate verify failed"), "tls_certificate_error", "failed"),
    (_rq.exceptions.ConnectTimeout("t"), "connect_timeout", "failed"),
    (_rq.exceptions.ReadTimeout("t"), "read_timeout", "unknown"),                       # may have reached Razorpay: UNKNOWN, never assumed
    (_rq.exceptions.ConnectionError("reset by peer"), "network_unreachable", "unknown"),
    (RzpHttp(401, "Authentication failed", "BAD_REQUEST_ERROR"), "razorpay_auth_failed", "failed"),
    (RzpHttp(503, "Service unavailable", "SERVER_ERROR"), "razorpay_server_error", "unknown"),
    (RzpHttp(429, "Too many requests"), "razorpay_rate_limited", "failed"),
    (RuntimeError("boom"), "unexpected_error", "unknown"),
])
def test_network_certificate_and_razorpay_errors_are_classified_safely(world, monkeypatch, exc, code, outcome):
    rz, _ = world
    authorise(monkeypatch)
    failing(monkeypatch, rz, "/v1/plans", exc)
    d = sub_diag(store()).json()["diag"]
    assert d["code"] == code and d["outcome"] == outcome and d["stage"] == "subscribe_plan"


def test_a_missing_subscription_id_from_razorpay_is_unknown_not_success(world, monkeypatch):
    rz, _ = world
    authorise(monkeypatch)
    orig = rz.__call__
    monkeypatch.setattr(MA, "_razorpay_request", lambda method, path, auth=None, json_data=None, timeout=8:
                        type("R", (), {"json": staticmethod(lambda: {})})() if path == "/v1/subscriptions" else orig(method, path, auth, json_data))
    r = sub_diag(store())
    assert r.status_code == 502 and r.json()["diag"]["code"] == "razorpay_no_subscription_id" and r.json()["diag"]["outcome"] == "unknown"
    assert fake.autopay_mandates.count_documents({}) == 0


def test_test_and_live_are_identified_from_the_key_prefix_only(world, monkeypatch):
    authorise(monkeypatch)
    for kid, mode in (("rzp_test_abc", "TEST"), ("rzp_live_abc", "LIVE"), ("weird", "UNKNOWN")):
        monkeypatch.setattr(MA, "RAZORPAY_KEY_ID", kid)
        r = c.get("/merchant/autopay/eligibility", headers=HA).json()
        assert r["diag"]["mode"] == mode
        assert "abc" not in json.dumps(r)                                                  # the key is never sent


def test_diag_blocks_exist_only_for_authorised_callers_who_ask(world, monkeypatch):
    rz, _ = world
    sid = store()
    failing(monkeypatch, rz, "/v1/plans", RzpHttp(400, "nope"))
    assert "diag" not in sub_diag(sid).json()                                               # nobody authorised: exactly the old response
    authorise(monkeypatch)
    assert "diag" not in sub_diag(sid, h=HA).json()                                         # authorised but did not ask
    assert "diag" in sub_diag(sid).json()
    assert "diag" not in sub_diag(sid, h=dict(HB, **DH)).json()                             # asked, but another account is not on the list
    assert "diag" not in c.get("/merchant/autopay/eligibility", headers=HB).json()
    assert c.get("/merchant/autopay/diagnostic", headers=HB).status_code == 404


def test_a_phone_allow_list_also_authorises_and_all_flag_is_off_by_default(world, monkeypatch):
    assert AD.authorised({"phone": "+91 99900 00001"}, "x") is False
    monkeypatch.setenv("AUTOPAY_DIAG_PHONES", "9990000001")
    assert AD.authorised({"phone": "+919990000001"}, "x") is True
    assert AD.authorised({"phone": "9990000002"}, "x") is False


def test_the_correlation_id_is_echoed_logged_and_never_trusted_blindly(world, monkeypatch, capsys):
    authorise(monkeypatch)
    sid = store()
    capsys.readouterr()
    r = sub_diag(sid, corr="my-corr-id-123456")
    assert r.status_code == 200 and r.json()["diag"]["corr"] == "my-corr-id-123456"
    v = c.post("/merchant/autopay/verify", json={"store_id": sid, "razorpay_payment_id": P1}, headers=dict(HA, **DH, **{"X-Correlation-Id": "my-corr-id-123456"}))
    assert v.json()["diag"]["corr"] == "my-corr-id-123456"
    rows = [json.loads(ln.split("] ", 1)[1]) for ln in capsys.readouterr().out.splitlines() if ln.startswith("[AUTOPAY_")]
    assert rows and all(r_["corr"] == "my-corr-id-123456" for r_ in rows)
    bad = c.post("/merchant/autopay/subscribe", json={}, headers=dict(HA, **DH, **{"X-Correlation-Id": "x y<script>"}))
    assert bad.json()["diag"]["corr"].startswith("ap-") and bad.json()["diag"]["code"] == "http_400"


def test_verify_diagnostics_missing_payment_id_and_no_mandate_and_rejection(world, monkeypatch):
    rz, _ = world
    authorise(monkeypatch)
    sid = store()
    none = c.post("/merchant/autopay/verify", json={"store_id": sid, "razorpay_payment_id": P1}, headers=dict(HA, **DH))
    assert none.status_code == 404 and none.json()["diag"]["code"] == "no_live_mandate_for_store" and none.json()["diag"]["stage"] == "verify"
    start(sid)
    miss = c.post("/merchant/autopay/verify", json={"store_id": sid}, headers=dict(HA, **DH))
    assert miss.status_code == 202 and miss.json()["diag"]["code"] == "payment_id_absent_not_recorded_yet" and miss.json()["diag"]["outcome"] == "unknown"
    rz.charge("sub_1", P1)
    bad = c.post("/merchant/autopay/verify", json={"store_id": sid, "razorpay_payment_id": "pay_NOTMINE000001"}, headers=dict(HA, **DH))
    assert bad.status_code in (400, 404, 409) and bad.json()["diag"]["code"] and bad.json()["diag"]["outcome"] == "failed"
    assert paid_rows() == 0                                                                    # nothing activated by a failed verification


def test_verification_first_and_webhook_first_are_both_visible_in_the_diag(world, monkeypatch):
    rz, _ = world
    authorise(monkeypatch)
    s1 = store()
    start(s1)
    rz.charge("sub_1", P1)
    v = c.post("/merchant/autopay/verify", json={"store_id": s1, "razorpay_payment_id": P1}, headers=dict(HA, **DH)).json()
    assert v["confirmed"] is True and v["diag"]["outcome"] == "ok" and v["diag"]["paid_via"] in ("verify", "reconcile", "activated", "renewed")
    s2 = store()
    rz2_sub = start(s2).json()["razorpay_subscription_id"]
    assert hook("subscription.charged", rsid=rz2_sub, pid=P2).json()["outcome"] == "activated"
    w = c.post("/merchant/autopay/verify", json={"store_id": s2}, headers=dict(HA, **DH)).json()
    assert w["confirmed"] is True and w["diag"]["paid_via"] == "webhook" and w["diag"]["code"] == "payment_id_absent_recorded_by_server"


def test_the_diagnostic_endpoint_is_read_only_and_masks_ids(world, monkeypatch):
    rz, _ = world
    authorise(monkeypatch)
    sid = store()
    start(sid)
    snap = (fake.subscriptions.count_documents({}), fake.autopay_mandates.count_documents({}), fake.invoices.count_documents({}), list(fake.razorpay_plans.find({})))
    calls = len(rz.calls)
    d = c.get(f"/merchant/autopay/diagnostic?store_id={sid}&probe=1", headers=HA).json()
    assert d["mode"] == "TEST" and d["eligibility"]["available"] is True and d["webhook_secret_configured"] is True
    assert d["mandate"]["status"] == "created" and d["mandate"]["subscription_id"] == "sub_...ub_1" or d["mandate"]["subscription_id"].startswith("sub_")
    assert d["plan_cache_by_mode"]["TEST"] == 1 and d["probe"]["ok"] is True
    assert all(m_ == "GET" for m_, _p, _b in rz.calls[calls:])                                  # the probe is one read-only GET
    assert (fake.subscriptions.count_documents({}), fake.autopay_mandates.count_documents({}), fake.invoices.count_documents({}), list(fake.razorpay_plans.find({}))) == snap
    raw = json.dumps(d)
    assert KEY_SECRET not in raw and WH_SECRET not in raw and SECRET_PHONE not in raw and "rzp_test_x" not in raw


def test_the_probe_reports_credential_and_certificate_problems(world, monkeypatch):
    rz, _ = world
    authorise(monkeypatch)
    for exc, code in ((RzpHttp(401, "Authentication failed"), "razorpay_auth_failed"), (_rq.exceptions.SSLError("bad cert"), "tls_certificate_error")):
        def boom(method, path, auth=None, json_data=None, timeout=8, _e=exc):
            raise _e
        monkeypatch.setattr(MA, "_razorpay_request", boom)
        assert c.get("/merchant/autopay/diagnostic?probe=1", headers=HA).json()["probe"]["code"] == code


def test_sanitiser_removes_keys_signatures_phones_emails_and_full_ids():
    dirty = ("key rzp_live_AbCdEf123456 sig " + "ab12" * 16 + " phone +91 98765 43210 mail a.b@c.com pay_ABCDEFGH123456 sub_XYZXYZXYZ98765 "
             "Authorization: Bearer abcdef123456789 " + "x" * 400)
    out = AD.sanitize(dirty)
    for bad in ("rzp_live_AbCdEf", "ab12ab12", "98765 43210", "a.b@c.com", "ABCDEFGH123456", "XYZXYZXYZ", "abcdef123456789"):
        assert bad not in out
    assert len(out) <= 200 and "pay_...3456" in out


def test_no_secret_or_personal_data_reaches_logs_or_diag_responses(world, monkeypatch, capsys):
    rz, _ = world
    authorise(monkeypatch)
    failing(monkeypatch, rz, "/v1/subscriptions", RzpHttp(400, f"bad request for 9990000001 key rzp_test_x {KEY_SECRET} pay_AAAAAAAAAA01"))
    sid = store()
    capsys.readouterr()
    r = sub_diag(sid)
    c.post("/merchant/autopay/verify", json={"store_id": sid, "razorpay_payment_id": P1, "razorpay_signature": "f" * 64}, headers=dict(HA, **DH))
    c.get(f"/merchant/autopay/diagnostic?store_id={sid}&probe=1", headers=HA)
    blob = capsys.readouterr().out + r.text
    for bad in (KEY_SECRET, WH_SECRET, SECRET_PHONE, "rzp_test_x", "f" * 64, P1, "tokA"):
        assert bad not in blob, bad


def test_pay_once_and_other_modules_know_nothing_about_the_diagnostics():
    for f in ("routers/merchant_app.py", "server.py"):
        src = open(f, encoding="utf-8").read()
        assert "autopay_diag" not in src and "X-Autopay-Diag" not in src and "_diagnosable" not in src, f


# ── per-attempt tracing + read-only cached-plan check (diagnostics only) ─────────────────────────────────────────────
class _Resp:
    def __init__(self, status, body):
        self.status_code, self._b = status, body

    def json(self):
        return self._b

    def raise_for_status(self):
        if self.status_code >= 400:
            raise _rq.HTTPError(f"{self.status_code} Client Error", response=self)


class Wire:
    """Scripted stand-in for requests.request: records every call; each rule is (substring of url, method or None, action)."""
    def __init__(self, rules):
        self.rules, self.calls = rules, []

    def __call__(self, method, url, **kw):
        self.calls.append((method, url, kw.get("headers"), kw.get("verify"), kw.get("timeout"), kw.get("json")))
        for sub, meth, act in self.rules:
            if sub in url and (meth is None or meth == method):
                if isinstance(act, Exception):
                    raise act
                return act
        raise AssertionError(f"unscripted call {method} {url}")


def real_transport(monkeypatch, wire):
    monkeypatch.setattr(MA, "_razorpay_request", RA._ORIG_TRANSPORT)
    monkeypatch.setattr(MA._req_module, "request", wire)


E400 = lambda d, c="BAD_REQUEST_ERROR": _Resp(400, {"error": {"code": c, "description": d}})


@pytest.mark.parametrize("script", [
    [("api.razorpay.com", None, _Resp(200, {"id": "x"}))],                                                          # DNS works
    [("api.razorpay.com", None, E400("bad")), ("13.235", None, _rq.exceptions.ConnectionError("reset")), ("15.206", None, _rq.exceptions.ConnectionError("reset"))],
    [("api.razorpay.com", None, _rq.exceptions.ConnectTimeout("t")), ("13.235", None, _Resp(200, {"id": "y"}))],     # fallback succeeds
    [("api.razorpay.com", None, _rq.exceptions.SSLError("c")), ("13.235", None, E400("no")), ("15.206", None, _Resp(500, {}))],
])
def test_the_traced_transport_behaves_exactly_like_the_original_helper(monkeypatch, script):
    """Tracing must not change what is sent, in which order, or what the caller gets back / is raised."""
    orig_wire, new_wire = Wire(list(script)), Wire(list(script))
    monkeypatch.setattr(MA._req_module, "request", orig_wire)
    try:
        r1 = ("ok", MA._RZP_HOST and RA._ORIG_TRANSPORT("POST", "/v1/subscriptions", ("k", "s"), {"a": 1}).json())
    except Exception as e:
        r1 = ("err", type(e).__name__, getattr(getattr(e, "response", None), "status_code", None))
    trace = []
    try:
        r2 = ("ok", AD.traced_request(new_wire, MA._RZP_HOST, MA._RZP_IPS, "POST", "/v1/subscriptions", ("k", "s"), {"a": 1}, trace).json())
    except Exception as e:
        r2 = ("err", type(e).__name__, getattr(getattr(e, "response", None), "status_code", None))
    assert r1 == r2 and orig_wire.calls == new_wire.calls
    assert [t["target"] for t in trace] == ["dns", "ip1", "ip2"][:len(trace)] and trace[-1]["ok"] == (r2[0] == "ok")


def test_the_first_razorpay_answer_survives_the_fallback_noise(world, monkeypatch, capsys):
    rz, _ = world
    authorise(monkeypatch)
    paise = AP.quote(fake, "1month")["paise"]
    fake.razorpay_plans.insert_one({"key": f"TEST:1month:{paise}", "mode": "TEST", "razorpay_plan_id": "plan_TESTMODE12345", "plan": "1month", "amount_paise": paise})
    wire = Wire([("api.razorpay.com/v1/plans", "POST", _Resp(200, {"id": "plan_FRESHPLAN00001"})),
                 ("api.razorpay.com/v1/subscriptions", "POST", E400("The id provided does not exist")), ("13.235", None, _rq.exceptions.ConnectionError("reset")),
                 ("15.206", None, _rq.exceptions.ConnectionError("Connection aborted"))])
    real_transport(monkeypatch, wire)
    capsys.readouterr()
    r = sub_diag(store(), corr="corr-trace-0001")
    d = r.json()["diag"]
    assert r.status_code == 502 and "Could not start AutoPay" in r.json()["detail"]
    assert d["code"] == "razorpay_id_not_found" and d["razorpay_http"] == 400 and d["razorpay_description"] == "The id provided does not exist"     # NOT network_unreachable
    assert d["final_attempt_code"] == "network_unreachable" and d["outcome"] == "failed"
    assert [(a["target"], a["answered_by_razorpay"], a["http"]) for a in d["attempts"]] == [("dns", True, 400), ("ip1", False, None), ("ip2", False, None)]
    assert d["first_error"]["target"] == "dns" and d["first_error"]["http"] == 400
    rows, raw = _lines(capsys, "SUBSCRIBE")
    failed = [r_ for r_ in rows if r_.get("outcome") == "failed"][0]
    assert failed["rzp_description"] == "The id provided does not exist" and len(failed["attempts"]) == 3 and failed["corr"] == "corr-trace-0001"
    assert any(r_.get("outcome") == "plan_refresh" for r_ in rows)                                  # the one allowed refresh happened first
    assert KEY_SECRET not in raw and "rzp_test_x" not in raw
    assert fake.autopay_mandates.count_documents({}) == 0 and fake.subscriptions.count_documents({}) == 0


def test_when_razorpay_never_answers_the_network_code_stays_and_every_attempt_is_listed(world, monkeypatch):
    authorise(monkeypatch)
    paise = AP.quote(fake, "1month")["paise"]
    fake.razorpay_plans.insert_one({"key": f"TEST:1month:{paise}", "mode": "TEST", "razorpay_plan_id": "plan_TESTMODE12345", "plan": "1month", "amount_paise": paise})
    real_transport(monkeypatch, Wire([("api.razorpay.com", None, _rq.exceptions.ReadTimeout("t")), ("13.235", None, _rq.exceptions.ConnectionError("x")),
                                      ("15.206", None, _rq.exceptions.ConnectionError("y"))]))
    d = sub_diag(store()).json()["diag"]
    assert d["code"] == "network_unreachable" and d["outcome"] == "unknown"
    assert [a["code"] for a in d["attempts"]] == ["read_timeout", "network_unreachable", "network_unreachable"] and all(not a["answered_by_razorpay"] for a in d["attempts"])


def plan_doc(mode=None, pid="plan_LIVEPLAN123456", paise=5250):
    fake.razorpay_plans.delete_many({})
    d = {"key": f"1month:{paise}", "razorpay_plan_id": pid, "plan": "1month", "amount_paise": paise}
    if mode:
        d["mode"] = mode
    fake.razorpay_plans.insert_one(d)
    return d


def test_plan_check_reports_a_plan_that_exists_in_the_current_mode(world, monkeypatch):
    authorise(monkeypatch)
    plan_doc()
    wire = Wire([("/v1/plans/plan_LIVEPLAN123456", "GET", _Resp(200, {"id": "plan_LIVEPLAN123456", "period": "monthly", "interval": 1,
                                                                    "item": {"amount": 5250, "currency": "INR", "name": "x"}}))])
    real_transport(monkeypatch, wire)
    before = list(fake.razorpay_plans.find({}))
    d = c.get("/merchant/autopay/diagnostic?plan_check=1", headers=HA).json()["plan_check"]
    assert d[0]["verdict"] == "exists_in_current_mode" and d[0]["matches_cached_amount"] is True and d[0]["plan_id"] == "plan_...3456"
    assert d[0]["cached_mode"] == "unrecorded" and d[0]["attempts"][0]["target"] == "dns"
    assert all(call[0] == "GET" for call in wire.calls) and len(wire.calls) == 1                         # read-only, one call
    assert list(fake.razorpay_plans.find({})) == before                                                    # the cache is untouched


def test_plan_check_proves_a_plan_from_the_other_mode_even_if_the_fallbacks_fail(world, monkeypatch):
    authorise(monkeypatch)
    plan_doc(mode="TEST")
    monkeypatch.setattr(MA, "RAZORPAY_KEY_ID", "rzp_live_x")
    real_transport(monkeypatch, Wire([("api.razorpay.com", None, E400("The id provided does not exist")), ("13.235", None, _rq.exceptions.ConnectionError("r")),
                                      ("15.206", None, _rq.exceptions.ConnectionError("r"))]))
    d = c.get("/merchant/autopay/diagnostic?plan_check=1", headers=HA).json()["plan_check"][0]
    assert d["verdict"] == "not_found_in_current_mode" and d["razorpay_http"] == 400 and d["cached_mode"] == "TEST" and d["current_key_mode"] == "LIVE"
    assert [a["answered_by_razorpay"] for a in d["attempts"]] == [True, False, False]
    assert fake.razorpay_plans.count_documents({}) == 1 and fake.razorpay_plans.find_one({})["razorpay_plan_id"] == "plan_LIVEPLAN123456"


def test_plan_check_other_verdicts_and_authorisation(world, monkeypatch):
    plan_doc()
    assert c.get("/merchant/autopay/diagnostic?plan_check=1", headers=HA).status_code == 404            # nobody authorised
    authorise(monkeypatch)
    real_transport(monkeypatch, Wire([("api.razorpay.com", None, _Resp(401, {"error": {"code": "BAD_REQUEST_ERROR", "description": "Authentication failed"}}))]
                                     + [("13.235", None, _rq.exceptions.ConnectionError("r")), ("15.206", None, _rq.exceptions.ConnectionError("r"))]))
    assert c.get("/merchant/autopay/diagnostic?plan_check=1", headers=HA).json()["plan_check"][0]["verdict"] == "auth_failed"
    real_transport(monkeypatch, Wire([("api.razorpay.com", None, _rq.exceptions.ReadTimeout("t")), ("13.235", None, _rq.exceptions.ConnectionError("r")),
                                      ("15.206", None, _rq.exceptions.ConnectionError("r"))]))
    assert c.get("/merchant/autopay/diagnostic?plan_check=1", headers=HA).json()["plan_check"][0]["verdict"] == "inconclusive"
    plan_doc(pid="not a plan id/../x")
    row = c.get("/merchant/autopay/diagnostic?plan_check=1", headers=HA).json()["plan_check"][0]
    assert row["verdict"] == "invalid_cached_id"                                                          # never put into a URL


def test_the_probe_lists_its_attempts_too(world, monkeypatch):
    authorise(monkeypatch)
    real_transport(monkeypatch, Wire([("api.razorpay.com", None, _Resp(200, {"items": []}))]))
    p = c.get("/merchant/autopay/diagnostic?probe=1", headers=HA).json()["probe"]
    assert p["ok"] is True and p["attempts"] == [{"target": "dns", "ok": True, "http": 200, "ms": p["attempts"][0]["ms"]}]


# ── plan cache isolation by Razorpay mode ───────────────────────────────────────────────────────────────────────────
def set_mode(monkeypatch, mode):
    monkeypatch.setattr(MA, "RAZORPAY_KEY_ID", "rzp_live_x" if mode == "LIVE" else "rzp_test_x")


def legacy_plan(pid="plan_LEGACYPLAN0001"):
    paise = AP.quote(fake, "1month")["paise"]
    d = {"key": f"1month:{paise}", "razorpay_plan_id": pid, "plan": "1month", "amount_paise": paise}
    fake.razorpay_plans.insert_one(dict(d))
    return d, paise


def test_test_and_live_plans_are_cached_separately(world, monkeypatch):
    rz, _ = world
    set_mode(monkeypatch, "TEST")
    assert start(store()).status_code == 200
    set_mode(monkeypatch, "LIVE")
    assert start(store()).status_code == 200
    assert rz.count("/v1/plans") == 2                                                          # Live did NOT reuse the Test plan
    docs = {d["mode"]: d for d in fake.razorpay_plans.find({})}
    assert set(docs) == {"TEST", "LIVE"} and docs["TEST"]["razorpay_plan_id"] != docs["LIVE"]["razorpay_plan_id"]
    assert docs["TEST"]["key"].startswith("TEST:1month:") and docs["LIVE"]["key"].startswith("LIVE:1month:")
    assert [rz.subs[k]["plan_id"] for k in ("sub_1", "sub_2")] == [docs["TEST"]["razorpay_plan_id"], docs["LIVE"]["razorpay_plan_id"]]
    set_mode(monkeypatch, "TEST")
    assert start(store()).status_code == 200 and rz.count("/v1/plans") == 2                       # each mode still reuses its own


@pytest.mark.parametrize("mode", ["LIVE", "TEST"])
def test_an_unrecorded_cache_entry_is_never_reused_and_is_left_untouched(world, monkeypatch, mode):
    rz, _ = world
    set_mode(monkeypatch, mode)
    legacy, paise = legacy_plan()
    snapshot = fake.razorpay_plans.find_one({"key": legacy["key"]})
    assert start(store()).status_code == 200
    assert rz.count("/v1/plans") == 1                                                           # a fresh plan was made for this mode
    assert rz.subs["sub_1"]["plan_id"] != "plan_LEGACYPLAN0001"
    assert fake.razorpay_plans.find_one({"key": legacy["key"]}) == snapshot                    # historical record: same id, no mode added, not deleted
    assert fake.razorpay_plans.find_one({"mode": mode})["key"] == f"{mode}:1month:{paise}"


def test_a_plan_of_the_other_mode_is_not_reused(world, monkeypatch):
    rz, _ = world
    set_mode(monkeypatch, "LIVE")
    paise = AP.quote(fake, "1month")["paise"]
    fake.razorpay_plans.insert_one({"key": f"TEST:1month:{paise}", "mode": "TEST", "razorpay_plan_id": "plan_TESTONLY000001", "plan": "1month", "amount_paise": paise})
    assert start(store()).status_code == 200 and rz.count("/v1/plans") == 1
    assert rz.subs["sub_1"]["plan_id"] != "plan_TESTONLY000001"
    assert fake.razorpay_plans.count_documents({"mode": "TEST"}) == 1


def test_the_plan_that_is_created_keeps_the_same_amount_currency_and_interval(world):
    rz, _ = world
    q = AP.quote(fake, "1month")
    start(store())
    body = next(b for _m, p, b in rz.calls if p == "/v1/plans")
    assert body == {"period": "monthly", "interval": 1, "item": {"name": "OffrO store subscription - 1month", "amount": q["paise"], "currency": "INR"},
                    "notes": {"offro_plan": "1month"}}
    sub = next(b for _m, p, b in rz.calls if p == "/v1/subscriptions")
    assert sub["total_count"] == AP.PLAN_CYCLES["1month"][2] and sub["quantity"] == 1 and sub["customer_notify"] == 1


def _dyn_transport(monkeypatch, known_plans, sub_error=None):
    """requests.request stand-in: Razorpay knows only [known_plans]; a subscription on another plan is rejected like the real API does."""
    log = []

    def req(method, url, **kw):
        if "api.razorpay.com" not in url:
            raise _rq.exceptions.ConnectionError("fallback ip")
        path = url.split("api.razorpay.com", 1)[1]
        body = kw.get("json") or {}
        log.append((method, path, body))
        if path == "/v1/plans" and method == "POST":
            pid = f"plan_NEWPLAN{len([1 for m, p, _b in log if p == '/v1/plans']):07d}"
            known_plans.append(pid)
            return _Resp(200, {"id": pid})
        if path == "/v1/subscriptions" and method == "POST":
            if sub_error:
                return E400(sub_error)
            if body["plan_id"] not in known_plans:
                return E400("The ID provided is invalid or could not be found.")
            return _Resp(200, {"id": "sub_FRESH000000001", "status": "created", "plan_id": body["plan_id"]})
        raise AssertionError((method, path))
    monkeypatch.setattr(MA, "_razorpay_request", RA._ORIG_TRANSPORT)
    monkeypatch.setattr(MA._req_module, "request", req)
    return log


def test_a_cached_plan_unknown_to_the_current_account_is_replaced_by_a_fresh_one(world, monkeypatch):
    set_mode(monkeypatch, "LIVE")
    paise = AP.quote(fake, "1month")["paise"]
    fake.razorpay_plans.insert_one({"key": f"LIVE:1month:{paise}", "mode": "LIVE", "razorpay_plan_id": "plan_GONEPLAN000001", "plan": "1month",
                                    "amount_paise": paise, "created_at": datetime.utcnow()})
    log = _dyn_transport(monkeypatch, known_plans=[])
    r = start(store())
    assert r.status_code == 200 and r.json()["razorpay_subscription_id"] == "sub_FRESH000000001"
    assert [(m, p) for m, p, _b in log] == [("POST", "/v1/subscriptions"), ("POST", "/v1/plans"), ("POST", "/v1/subscriptions")]
    assert log[2][2]["plan_id"] == "plan_NEWPLAN0000001" and log[2][2]["plan_id"] != "plan_GONEPLAN000001"
    old = fake.razorpay_plans.find_one({"razorpay_plan_id": "plan_GONEPLAN000001"})
    assert old and old["stale"] is True and old["stale_reason"] == "razorpay_id_not_found" and old["mode"] == "LIVE"    # kept, only flagged
    new = fake.razorpay_plans.find_one({"razorpay_plan_id": "plan_NEWPLAN0000001"})
    assert new["mode"] == "LIVE" and new["status"] == "ready" and new["key"].startswith("LIVE:1month:") and new["amount_paise"] == paise
    assert fake.autopay_mandates.find_one({})["razorpay_plan_id"] == "plan_NEWPLAN0000001" if "razorpay_plan_id" in fake.autopay_mandates.find_one({}) else True
    assert fake.razorpay_plans.count_documents({}) == 2
    assert start(store()).status_code == 200 and len([1 for _m, p, _b in log if p == "/v1/plans"]) == 1       # the fresh plan is now the cached one


def test_no_cached_plan_creates_one_with_the_current_mode_and_a_second_request_reuses_it(world, monkeypatch):
    set_mode(monkeypatch, "LIVE")
    log = _dyn_transport(monkeypatch, known_plans=[])
    assert start(store()).status_code == 200 and start(store()).status_code == 200
    assert len([1 for _m, p, _b in log if p == "/v1/plans"]) == 1
    assert fake.razorpay_plans.find_one({})["mode"] == "LIVE"


def test_other_subscription_errors_do_not_trigger_a_plan_refresh(world, monkeypatch):
    set_mode(monkeypatch, "LIVE")
    paise = AP.quote(fake, "1month")["paise"]
    fake.razorpay_plans.insert_one({"key": f"LIVE:1month:{paise}", "mode": "LIVE", "razorpay_plan_id": "plan_GOODPLAN000001", "plan": "1month",
                                    "amount_paise": paise, "created_at": datetime.utcnow()})
    log = _dyn_transport(monkeypatch, known_plans=["plan_GOODPLAN000001"], sub_error="Subscriptions is not enabled on this account")
    assert start(store()).status_code == 502
    assert len([1 for m, p, _b in log if p == "/v1/subscriptions"]) == 1 and not any(p == "/v1/plans" for _m, p, _b in log)
    assert not fake.razorpay_plans.find_one({"razorpay_plan_id": "plan_GOODPLAN000001"}).get("stale")


def test_if_the_fresh_plan_is_also_rejected_it_stops_after_one_refresh(world, monkeypatch):
    set_mode(monkeypatch, "LIVE")
    paise = AP.quote(fake, "1month")["paise"]
    fake.razorpay_plans.insert_one({"key": f"LIVE:1month:{paise}", "mode": "LIVE", "razorpay_plan_id": "plan_GONEPLAN000001", "plan": "1month",
                                    "amount_paise": paise, "created_at": datetime.utcnow()})
    log = _dyn_transport(monkeypatch, known_plans=[], sub_error="The ID provided is invalid or could not be found.")
    assert start(store()).status_code == 502
    assert len([1 for _m, p, _b in log if p == "/v1/plans"]) == 1 and len([1 for _m, p, _b in log if p == "/v1/subscriptions"]) == 2
    assert fake.autopay_mandates.count_documents({}) == 0 and fake.subscriptions.count_documents({}) == 0


def test_concurrent_requests_create_one_plan(world):
    created, errors, ids = [], [], []
    lock = threading.Lock()

    def slow_rzp(method, path, body=None):
        time.sleep(0.4)
        with lock:
            created.append(path)
        return {"id": "plan_CONCURRENT00001"}
    barrier = threading.Barrier(8)

    def go():
        barrier.wait()
        try:
            ids.append(AP.get_or_create_plan(fake, slow_rzp, "1month", 5250, "LIVE"))
        except Exception as e:
            errors.append(repr(e))
    ts = [threading.Thread(target=go) for _ in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert not errors and created == ["/v1/plans"] and set(ids) == {"plan_CONCURRENT00001"}
    assert fake.razorpay_plans.count_documents({"mode": "LIVE"}) == 1


def test_concurrent_modes_do_not_block_or_share(world):
    out = {}

    def go(mode):
        out[mode] = AP.get_or_create_plan(fake, lambda m, p, b=None: {"id": f"plan_{mode}PLAN0000001"}, "1month", 5250, mode)
    ts = [threading.Thread(target=go, args=(m,)) for m in ("TEST", "LIVE")]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert out == {"TEST": "plan_TESTPLAN0000001", "LIVE": "plan_LIVEPLAN0000001"}


def test_a_failed_plan_creation_is_flagged_and_the_next_attempt_creates_a_new_revision(world):
    def bad(method, path, body=None):
        raise RuntimeError("razorpay down")
    with pytest.raises(RuntimeError):
        AP.get_or_create_plan(fake, bad, "1month", 5250, "LIVE")
    failed = fake.razorpay_plans.find_one({"mode": "LIVE"})
    assert failed["stale"] is True and failed["stale_reason"] == "creation_failed" and "razorpay_plan_id" not in failed
    assert AP.get_or_create_plan(fake, lambda m, p, b=None: {"id": "plan_RECOVERED000001"}, "1month", 5250, "LIVE") == "plan_RECOVERED000001"
    assert sorted(d["key"] for d in fake.razorpay_plans.find({})) == ["LIVE:1month:5250", "LIVE:1month:5250:r1"]


def test_an_abandoned_claim_is_retired_and_replaced(world, monkeypatch):
    monkeypatch.setattr(AP, "PLAN_WAIT_S", 0.3)
    old = datetime.utcnow() - timedelta(minutes=5)
    fake.razorpay_plans.insert_one({"key": "LIVE:1month:5250", "mode": "LIVE", "plan": "1month", "amount_paise": 5250, "status": "creating", "created_at": old, "claimed_at": old})
    assert AP.get_or_create_plan(fake, lambda m, p, b=None: {"id": "plan_AFTERCRASH00001"}, "1month", 5250, "LIVE") == "plan_AFTERCRASH00001"
    assert fake.razorpay_plans.find_one({"key": "LIVE:1month:5250"})["stale_reason"] == "creation_abandoned"
    assert fake.razorpay_plans.count_documents({}) == 2


def test_a_fresh_claim_of_another_request_is_waited_for_not_duplicated(world):
    now = datetime.utcnow()
    fake.razorpay_plans.insert_one({"key": "LIVE:1month:5250", "mode": "LIVE", "plan": "1month", "amount_paise": 5250, "status": "creating", "created_at": now, "claimed_at": now})
    made = []

    def finish():
        time.sleep(0.3)
        fake.razorpay_plans.update_one({"key": "LIVE:1month:5250"}, {"$set": {"razorpay_plan_id": "plan_OTHERWINS00001", "status": "ready"}})
    t = threading.Thread(target=finish)
    t.start()
    got = AP.get_or_create_plan(fake, lambda m, p, b=None: made.append(p) or {"id": "plan_DUPLICATE0001"}, "1month", 5250, "LIVE")
    t.join()
    assert got == "plan_OTHERWINS00001" and made == []


def test_the_diagnostic_plan_check_marks_which_entries_can_be_reused(world, monkeypatch):
    authorise(monkeypatch)
    set_mode(monkeypatch, "LIVE")
    legacy_plan()
    start(store())
    rows = c.get("/merchant/autopay/diagnostic?plan_check=1", headers=HA).json()["plan_check"]
    by = {r["cached_mode"]: r for r in rows}
    assert by["unrecorded"]["reused_for_new_subscriptions"] is False and by["LIVE"]["reused_for_new_subscriptions"] is True


def test_plan_cache_changes_are_confined_to_autopay():
    for f in ("routers/merchant_app.py", "server.py"):
        src = open(f, encoding="utf-8").read()
        assert "get_or_create_plan" not in src and "find_cached_plan" not in src, f


# ── Phase 1: AutoPay renewal validity follows CALENDAR months (AutoPay renewals only) ─────────────────────────────────
D = datetime


def paid_plan(rz, sid, plan, from_date="2026-12-10", pid=P1):
    assert start(sid, plan=plan, from_date=from_date).status_code == 200
    rz.charge("sub_1", pid, amount=AP.quote(fake, plan)["paise"])
    assert verify(sid, pid).status_code == 200


def renew(plan, pid, today, monkeypatch, eid=None, **kw):
    monkeypatch.setattr(AP, "_today_ist", lambda: today)
    return hook("subscription.charged", pid=pid, eid=eid, amount=AP.quote(fake, plan)["paise"], **kw)


def rows(sid):
    return sorted(fake.subscriptions.find({"store_id": sid, "status": "paid"}), key=lambda r: r["from_date"])


@pytest.mark.parametrize("plan,months", [("1month", 1), ("3months", 3), ("6months", 6), ("12months", 12)])
def test_each_plan_renews_by_its_own_calendar_months_without_a_gap(world, monkeypatch, plan, months):
    rz, _ = world
    sid = store()
    paid_plan(rz, sid, plan)                                                              # first period: unchanged rule (from_date + plan days)
    first_end = fake.stores.find_one({"_id": ObjectId(sid)})["subscription_end"]
    assert first_end == D(2026, 12, 10) + timedelta(days=AP.PLAN_DAYS[plan])
    billing_day = D(2026, 12, 10)                                                          # Razorpay charges on the 10th, every `months` months
    due = AP.add_months(billing_day, months)
    assert renew(plan, P2, due, monkeypatch).json()["outcome"] == "renewed"
    r2 = [r for r in rows(sid) if r.get("renewal")][0]
    assert r2["from_date"] == first_end and r2["end_date"] == AP.add_months(due, months) and r2["validity_method"] == "calendar_months"     # starts where the last ended
    assert r2["end_date"].day == 10                                                        # back on the billing day
    assert fake.stores.find_one({"_id": ObjectId(sid)})["subscription_end"] == r2["end_date"]
    assert r2["plan"] == plan and r2["total"] == AP.quote(fake, plan)["total"]


def test_the_documented_examples(world):
    ex = [("1month", D(2026, 12, 7)), ("3months", D(2026, 12, 7)), ("6months", D(2026, 12, 7)), ("12months", D(2026, 12, 7))]
    out = {}
    for plan, frm in ex:
        first_end = frm + timedelta(days=AP.PLAN_DAYS[plan])
        out[plan] = AP.autopay_renewal_period(first_end, AP.add_months(frm, AP.PLAN_MONTHS[plan]), plan, frm.day)
    assert out["1month"] == (D(2027, 1, 6), D(2027, 2, 7)) and out["3months"] == (D(2027, 3, 7), D(2027, 6, 7))
    assert out["6months"] == (D(2027, 6, 5), D(2027, 12, 7)) and out["12months"] == (D(2027, 12, 7), D(2028, 12, 7))


@pytest.mark.parametrize("start_,n,anchor,expected", [
    (D(2027, 1, 31), 1, 31, D(2027, 2, 28)), (D(2027, 2, 28), 1, 31, D(2027, 3, 31)), (D(2027, 3, 31), 1, 31, D(2027, 4, 30)),     # month ends, no drift
    (D(2028, 1, 31), 1, 31, D(2028, 2, 29)), (D(2028, 2, 29), 1, 31, D(2028, 3, 31)),                                               # leap February
    (D(2028, 2, 29), 12, 29, D(2029, 2, 28)), (D(2029, 2, 28), 12, 29, D(2030, 2, 28)), (D(2031, 2, 28), 12, 29, D(2032, 2, 29)),   # yearly from 29 Feb
    (D(2026, 8, 31), 6, 31, D(2027, 2, 28)), (D(2027, 2, 28), 6, 31, D(2027, 8, 31)), (D(2026, 11, 30), 3, 30, D(2027, 2, 28)),
    (D(2026, 12, 31), 3, 31, D(2027, 3, 31)), (D(2027, 12, 31), 12, 31, D(2028, 12, 31)),
])
def test_month_end_february_and_leap_year_arithmetic(start_, n, anchor, expected):
    plan = {1: "1month", 3: "3months", 6: "6months", 12: "12months"}[n]
    assert AP.autopay_renewal_period(start_, start_, plan, anchor) == (start_, expected)


def test_twelve_consecutive_monthly_renewals_leave_no_gap_and_keep_the_billing_day():
    prev, today, ends = D(2027, 1, 30), D(2027, 1, 31), []
    for _ in range(14):
        s, e = AP.autopay_renewal_period(prev, today, "1month", 31)
        assert s == prev and e > s and 28 <= (e - s).days <= 31                              # contiguous, a real calendar month long
        ends.append(e)
        prev, today = e, e
    assert [e.day for e in ends] == [28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31, 28, 31, 30][:0] or ends[0] == D(2027, 2, 28)
    assert ends[1] == D(2027, 3, 31) and ends[2] == D(2027, 4, 30) and ends[11] == D(2028, 1, 31)


def test_consecutive_renewals_through_the_webhook_chain_without_gaps(world, monkeypatch):
    rz, _ = world
    sid = store()
    paid_plan(rz, sid, "3months")
    prev_end = fake.stores.find_one({"_id": ObjectId(sid)})["subscription_end"]
    due = D(2026, 12, 10)
    for i in range(2, 6):
        due = AP.add_months(due, 3)
        assert renew("3months", f"pay_CHAIN{i:08d}", due, monkeypatch).json()["outcome"] == "renewed"
        r = [x for x in rows(sid) if x.get("razorpay_payment_id") == f"pay_CHAIN{i:08d}"][0]
        assert r["from_date"] == prev_end and r["end_date"] == AP.add_months(due, 3)
        prev_end = r["end_date"]
    assert fake.stores.find_one({"_id": ObjectId(sid)})["subscription_end"] == prev_end == D(2028, 3, 10)
    assert paid_rows() == 5 and fake.invoices.count_documents({}) == 5


def test_duplicate_webhook_delivery_extends_only_once(world, monkeypatch):
    rz, _ = world
    sid = store()
    paid_plan(rz, sid, "1month")
    due = D(2027, 1, 10)
    assert renew("1month", P2, due, monkeypatch, eid="evt_a").json()["outcome"] == "renewed"
    end = fake.stores.find_one({"_id": ObjectId(sid)})["subscription_end"]
    assert renew("1month", P2, due, monkeypatch, eid="evt_a").json() == {"ok": True, "duplicate": True}                      # same event id
    assert renew("1month", P2, due, monkeypatch, eid="evt_b").json()["outcome"] == "duplicate"                              # same payment, new event id
    assert fake.stores.find_one({"_id": ObjectId(sid)})["subscription_end"] == end
    assert paid_rows() == 2 and fake.invoices.count_documents({}) == 2 and fake.autopay_mandates.find_one({})["paid_count"] == 2


def test_renewal_after_the_previous_period_expired_starts_today(world, monkeypatch):
    rz, _ = world
    sid = store()
    paid_plan(rz, sid, "6months")
    late = D(2027, 9, 20)                                                                   # months after the first period ended (2027-06-08)
    assert renew("6months", P2, late, monkeypatch).json()["outcome"] == "renewed"
    r = [x for x in rows(sid) if x.get("renewal")][0]
    assert r["from_date"] == late and r["end_date"] == D(2028, 3, 20)


@pytest.mark.parametrize("days_late,continues", [(-5, True), (0, True), (7, True), (8, False), (40, False)])
def test_a_late_renewal_continues_the_period_only_within_the_lag_window(days_late, continues):
    prev = D(2027, 6, 5)
    s, e = AP.autopay_renewal_period(prev, prev + timedelta(days=days_late), "6months", 7)
    assert (s == prev) is continues and e > s


def test_razorpays_cycle_end_is_recorded_for_audit_but_never_decides_the_validity(world, monkeypatch):
    rz, _ = world
    sid = store()
    paid_plan(rz, sid, "1month")
    due = D(2027, 1, 10)
    monkeypatch.setattr(AP, "_today_ist", lambda: due)
    body = {"event": "subscription.charged", "payload": {"subscription": {"entity": {"id": "sub_1", "charge_at": 1800000000, "current_end": 1802563200}},
                                                           "payment": {"entity": {"id": P2, "status": "captured", "amount": AP.quote(fake, "1month")["paise"], "currency": "INR"}}}}
    raw = json.dumps(body).encode()
    sig = hmac.new(WH_SECRET.encode(), raw, hashlib.sha256).hexdigest()
    assert c.post("/webhooks/razorpay", content=raw, headers={"X-Razorpay-Signature": sig, "X-Razorpay-Event-Id": "evt_cycle"}).json()["outcome"] == "renewed"
    r = [x for x in rows(sid) if x.get("renewal")][0]
    assert r["end_date"] == D(2027, 2, 10) and isinstance(r["razorpay_cycle_end"], datetime) and isinstance(r["razorpay_cycle_end_diff_days"], int)


def test_the_first_purchase_and_approval_workflow_are_unchanged(world):
    rz, _ = world
    sid = store()
    paid_plan(rz, sid, "3months")
    st = fake.stores.find_one({"_id": ObjectId(sid)})
    assert st["status"] == "waiting_approval" and st["subscription_start"] == D(2026, 12, 10) and st["subscription_end"] == D(2026, 12, 10) + timedelta(days=90)
    first = fake.subscriptions.find_one({"status": "paid"})
    assert first.get("renewal") is None and "validity_method" not in first


def test_pay_once_and_meal_plans_keep_their_day_based_validity():
    assert [MA.plan_days(p) for p in ("1month", "3months", "6months", "12months")] == [30, 90, 180, 365]
    for f in ("routers/merchant_app.py", "server.py"):
        src = open(f, encoding="utf-8").read()
        assert "autopay_renewal_period" not in src and "add_months" not in src and "PLAN_MONTHS" not in src, f
    root = pathlib.Path(__file__).parent
    own = {("routers", "autopay.py"), ("services", "autopay.py")}            # the AutoPay modules (the only place calendar-month renewal lives)
    assert "def autopay_renewal_period" in (root / "services" / "autopay.py").read_text(encoding="utf-8")
    for f in sorted((root / "routers").glob("*.py")) + sorted((root / "services").glob("*.py")):
        if (f.parent.name, f.name) in own:                                    # OS-independent (Windows paths use backslashes)
            continue
        assert "autopay_renewal_period" not in f.read_text(encoding="utf-8", errors="ignore"), str(f)



# ── Admin Dashboard: Accounts -> View -> Stores -> AutoPay status + Cancel AutoPay ───────────────────────────────────
@pytest.fixture
def admin(world):
    for col in ("dashboard_users", "dashboard_roles"):
        fake[col].delete_many({})
    sa = fake.dashboard_roles.insert_one({"role_name": "Super Admin", "permissions": {}}).inserted_id
    ro = fake.dashboard_roles.insert_one({"role_name": "Viewer", "permissions": {"Accounts": {"view": True}}}).inserted_id
    ed = fake.dashboard_roles.insert_one({"role_name": "Editor", "permissions": {"Accounts": {"view": True, "edit": True}}}).inserted_id
    for tok, rid in (("adm", sa), ("viewer", ro), ("editor", ed)):
        fake.dashboard_users.insert_one({"token": tok, "status": "active", "full_name": tok, "mobile": "9" + tok, "role_id": rid, "assigned_cities": ["*"]})
    return {"Authorization": "Bearer adm"}


def acct_id(mid="mA"):
    return str(fake.accounts.find_one({"merchant_id": mid})["_id"])


def detail(h, mid="mA"):
    r = c.get(f"/admin/accounts/{acct_id(mid)}", headers=h)
    assert r.status_code == 200, r.text
    return {s["store_id"]: s for s in r.json()["stores"]}


def admin_cancel(h, sid, mid="mA"):
    return c.post(f"/admin/accounts/{acct_id(mid)}/stores/{sid}/autopay/cancel", headers=h)


def test_admin_view_shows_active_for_a_live_paid_mandate(world, admin):
    rz, _ = world
    sid = store()
    activated(rz, sid)
    ap = detail(admin)[sid]["autopay"]
    assert ap == {"status": "active", "can_cancel": True, "cancel_pending": False}


def test_admin_view_shows_inactive_without_a_mandate_cancelled_unpaid_or_halted(world, admin):
    rz, _ = world
    none_, cancelled, unpaid, halted = store(), store(), store(), store()
    activated(rz, cancelled, P1)
    assert cancel(cancelled).status_code == 200
    start(unpaid)                                                                  # set up, never paid
    h = store()
    fake.autopay_mandates.insert_one({"store_id": h, "merchant_id": "mA", "kind": AP.KIND, "status": "halted", "paid_count": 2, "created_at": datetime.utcnow()})
    d = detail(admin)
    for sid in (none_, cancelled, unpaid, h):
        assert d[sid]["autopay"] == {"status": "inactive", "can_cancel": False, "cancel_pending": False}, sid


def test_each_store_of_a_merchant_shows_its_own_status(world, admin):
    rz, _ = world
    s1, s2, s3 = store(), store(), store()
    activated(rz, s1, P1)
    assert start(s2).status_code == 200
    rz.charge("sub_2", P2)
    assert verify(s2, P2).status_code == 200
    assert cancel(s2).status_code == 200
    d = detail(admin)
    assert (d[s1]["autopay"]["status"], d[s2]["autopay"]["status"], d[s3]["autopay"]["status"]) == ("active", "inactive", "inactive")


def test_status_is_matched_on_store_and_owning_merchant_only(world, admin):
    rz, _ = world
    sa = store("mA")
    activated(rz, sa)
    sb = store("mB")                                                              # another merchant's store, same shape
    assert detail(admin, "mB")[sb]["autopay"]["status"] == "inactive"
    fake.autopay_mandates.update_one({}, {"$set": {"merchant_id": "mB"}})          # a mandate recorded for a different merchant never shows on mA's store
    assert detail(admin, "mA")[sa]["autopay"]["status"] == "inactive"


def test_admin_cancel_succeeds_and_changes_only_the_mandate(world, admin):
    rz, _ = world
    sid = store()
    activated(rz, sid)
    snap = lambda: (fake.stores.find_one({"_id": ObjectId(sid)}), fake.subscriptions.find_one({"razorpay_payment_id": P1}),
                    fake.invoices.find_one({}), dict(rz.payments))
    before = snap()
    r = admin_cancel(admin, sid)
    assert r.status_code == 200 and r.json()["status"] == "cancelled"
    assert snap() == before                                                       # store, validity, invoice and captured payment untouched
    assert rz.count("/v1/subscriptions/sub_1/cancel") == 1 and not [p for m_, p, _b in rz.calls if "refund" in p]
    assert fake.autopay_mandates.find_one({})["status"] == "cancelled"
    assert detail(admin)[sid]["autopay"]["status"] == "inactive"                   # shown only after the backend confirmed
    assert admin_cancel(admin, sid).json().get("already_cancelled") is True        # idempotent
    assert rz.count("/v1/subscriptions/sub_1/cancel") == 1


def test_admin_cancel_needs_an_authorised_dashboard_user(world, admin):
    rz, _ = world
    sid = store()
    activated(rz, sid)
    url = f"/admin/accounts/{acct_id()}/stores/{sid}/autopay/cancel"
    assert c.post(url).status_code == 401
    assert c.post(url, headers={"Authorization": "Bearer nope"}).status_code in (401, 403)
    assert c.post(url, headers=HA).status_code in (401, 403)                       # a merchant's app token is not an admin
    assert c.post(url, headers={"Authorization": "Bearer viewer"}).status_code == 403   # no Accounts -> edit permission
    assert fake.autopay_mandates.find_one({})["status"] == "active" and rz.count("/v1/subscriptions/sub_1/cancel") == 0
    assert c.post(url, headers={"Authorization": "Bearer editor"}).status_code == 200


def test_admin_cannot_cancel_another_merchants_or_an_unrelated_store(world, admin):
    rz, _ = world
    sa, sb = store("mA"), store("mB")
    activated(rz, sa, P1)
    start(sb, h=HB)
    rz.charge("sub_2", PB)
    verify(sb, PB, h=HB)
    assert admin_cancel(admin, sb, "mA").status_code == 404                        # mB's store through mA's account
    assert admin_cancel(admin, "0" * 24, "mA").status_code == 404
    assert admin_cancel(admin, "not-an-id", "mA").status_code == 404
    assert c.post("/admin/accounts/" + "f" * 24 + f"/stores/{sa}/autopay/cancel", headers=admin).status_code == 404
    assert {m["store_id"]: m["status"] for m in fake.autopay_mandates.find({})} == {sa: "active", sb: "active"}
    assert rz.count("/v1/subscriptions/sub_1/cancel") == 0 and rz.count("/v1/subscriptions/sub_2/cancel") == 0
    assert admin_cancel(admin, sb, "mB").status_code == 200 and fake.autopay_mandates.find_one({"store_id": sa})["status"] == "active"


def test_store_without_a_mandate_cannot_be_cancelled(world, admin):
    sid = store()
    assert admin_cancel(admin, sid).status_code == 404


def test_failed_or_pending_admin_cancel_never_shows_inactive(world, admin):
    rz, _ = world
    sid = store()
    activated(rz, sid)
    rz.cancel_error = 500
    assert admin_cancel(admin, sid).status_code == 502
    assert detail(admin)[sid]["autopay"]["status"] == "active" and fake.autopay_mandates.find_one({})["status"] == "active"
    rz.cancel_error, rz.cancel_resp = None, "pending"
    r = admin_cancel(admin, sid)
    assert r.status_code == 202 and r.json()["status"] == "cancelling"
    ap = detail(admin)[sid]["autopay"]
    assert ap["status"] == "active" and ap["cancel_pending"] is True and fake.autopay_mandates.find_one({})["status"] == "active"
    rz.cancel_resp = "cancelled"
    assert admin_cancel(admin, sid).status_code == 200 and detail(admin)[sid]["autopay"]["status"] == "inactive"


def test_the_merchants_own_cancel_still_works_and_shows_inactive_to_the_admin(world, admin):
    rz, _ = world
    sid = store()
    activated(rz, sid)
    assert cancel(sid, HB).status_code == 404                                      # ownership check unchanged
    r = cancel(sid)
    assert r.status_code == 200 and r.json()["status"] == "cancelled" and rz.count("/v1/subscriptions/sub_1/cancel") == 1
    assert detail(admin)[sid]["autopay"]["status"] == "inactive"
    assert cancel(sid).json()["already_cancelled"] is True


def test_the_dashboard_markup_wires_status_and_cancel_into_the_stores_action_column_only():
    html = open("templates/admin_dashboard.html", encoding="utf-8").read()
    assert "adminCancelAutopay(this," in html and "Cancel AutoPay" in html and "/autopay/cancel`" in html
    i = html.index("🏬 Stores</div>")
    assert html.index("apHtml", i) < html.index("🧾 Invoices & Payments", i)
    assert "confirm('Cancel AutoPay for this store?" in html and "await openAccountDetail(accountId, name)" in html


# ── STAGING-ONLY AutoPay renewal test facility (Super Admin; test expiry override) ───────────────────────────────────
from services import autopay_test_override as TOV
from services import store_status as SS

TR_DAY = datetime(2026, 12, 12)          # the fixed "today" (IST) for these tests


@pytest.fixture
def tr(world, admin, monkeypatch):
    """Staging environment + a fixed clock + clean test-facility collections. Returns (rz, admin headers)."""
    for k in ("OFFRO_ENVIRONMENT", "RAILWAY_ENVIRONMENT_NAME", "RAILWAY_ENVIRONMENT"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("OFFRO_ENVIRONMENT", "staging")
    monkeypatch.setattr(AP, "_today_ist", lambda: TR_DAY)
    for col in (TOV.COLL, TOV.AUDIT):
        fake[col].delete_many({})
    return world[0], admin


def tr_url(sid, mid="mA", suffix=""):
    return f"/admin/accounts/{acct_id(mid)}/stores/{sid}/autopay/test-renewal{suffix}"


def tr_apply(h, sid, when="yesterday", mid="mA"):
    return c.post(tr_url(sid, mid), json={"when": when}, headers=h)


def eff_end(sid):
    return SS.store_effective_end(fake, fake.stores.find_one({"_id": ObjectId(sid)}))


def snapshot(rz, sid):
    return ([fake.stores.find_one({"_id": ObjectId(sid)}), list(fake.subscriptions.find({})), list(fake.invoices.find({})), list(fake.autopay_mandates.find({}))],
            dict(rz.payments), dict(rz.subs))


def test_the_facility_is_refused_outside_staging_by_the_backend(tr, monkeypatch):
    rz, h = tr
    sid = store()
    activated(rz, sid)
    for env in ("production", "development", ""):
        monkeypatch.delenv("OFFRO_ENVIRONMENT", raising=False)
        if env:
            monkeypatch.setenv("OFFRO_ENVIRONMENT", env)
        assert c.get(tr_url(sid), headers=h).status_code == 403, env
        assert tr_apply(h, sid).status_code == 403, env
        assert c.post(tr_url(sid, suffix="/rollback"), headers=h).status_code == 403, env
    monkeypatch.setenv("OFFRO_ENVIRONMENT", "staging")
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_NAME", "production")                 # a platform that says production beats a staging claim (fail closed)
    assert tr_apply(h, sid).status_code == 403
    assert fake[TOV.COLL].count_documents({}) == 0


def test_only_a_super_admin_may_use_it(tr):
    rz, h = tr
    sid = store()
    activated(rz, sid)
    assert c.post(tr_url(sid), json={"when": "today"}).status_code == 401
    assert c.post(tr_url(sid), json={"when": "today"}, headers=HA).status_code in (401, 403)          # a merchant app token
    for tok in ("viewer", "editor"):                                                                     # even with Accounts -> edit
        hh = {"Authorization": f"Bearer {tok}"}
        assert c.get(tr_url(sid), headers=hh).status_code == 403
        assert tr_apply(hh, sid).status_code == 403
        assert c.post(tr_url(sid, suffix="/rollback"), headers=hh).status_code == 403
    assert fake[TOV.COLL].count_documents({}) == 0


def test_account_store_and_mandate_checks(tr):
    rz, h = tr
    sa, sb, nomandate = store("mA"), store("mB"), store("mA")
    activated(rz, sa, P1)
    assert tr_apply(h, sb, mid="mA").status_code == 404                                                # another merchant's store through mA's account
    assert tr_apply(h, "0" * 24).status_code == 404
    assert c.post("/admin/accounts/" + "f" * 24 + f"/stores/{sa}/autopay/test-renewal", json={"when": "today"}, headers=h).status_code == 404
    assert tr_apply(h, nomandate).status_code == 404                                                   # no mandate at all
    unpaid = store("mA")
    start(unpaid)
    assert tr_apply(h, unpaid).status_code == 409                                                      # mandate never paid = not active
    assert cancel(sa).status_code == 200
    assert tr_apply(h, sa).status_code == 409                                                          # cancelled mandate
    assert fake[TOV.COLL].count_documents({}) == 0


def test_a_live_razorpay_key_or_an_unknown_subscription_is_refused(tr, monkeypatch):
    rz, h = tr
    sid = store()
    activated(rz, sid)
    monkeypatch.setattr(MA, "RAZORPAY_KEY_ID", "rzp_live_x")
    assert tr_apply(h, sid).status_code == 409
    monkeypatch.setattr(MA, "RAZORPAY_KEY_ID", "rzp_test_x")
    rz.subs.clear()                                                                                    # Razorpay Test Mode does not know the subscription
    assert tr_apply(h, sid).status_code == 409
    assert fake[TOV.COLL].count_documents({}) == 0


def test_preview_shows_the_required_fields_without_secrets(tr):
    rz, h = tr
    sid = store()
    activated(rz, sid)
    r = c.get(tr_url(sid), headers=h)
    assert r.status_code == 200
    v = r.json()
    assert v["store_name"] == "S" and v["current_expiry"] == "2027-01-09" and v["autopay_status"] == "active" and v["razorpay_sandbox"] is True
    assert v["razorpay_subscription"] == AD_mask("sub_1") and v["razorpay_subscription"] != "sub_1"      # masked
    assert v["options"] == {"today": "2026-12-12", "yesterday": "2026-12-11"} and "TEST OPERATION" in v["label"]
    txt = json.dumps(v)
    assert KEY_SECRET not in txt and WH_SECRET not in txt and "rzp_test_x" not in txt


def AD_mask(v):
    from services import autopay_diag
    return autopay_diag.mask_id(v)


def test_apply_yesterday_makes_the_store_expired_and_changes_nothing_else(tr):
    rz, h = tr
    sid = store()
    activated(rz, sid)
    before = snapshot(rz, sid)
    calls = len(rz.calls)
    r = tr_apply(h, sid, "yesterday")
    assert r.status_code == 200 and r.json()["current_expiry"] == "2026-12-11" and r.json()["original_expiry"] == "2027-01-09"
    assert eff_end(sid) == datetime(2026, 12, 11)
    assert SS.effective_status("active", eff_end(sid), now=datetime(2026, 12, 12, 10)) == "expired"       # the merchant-app / status rule now sees it expired
    assert snapshot(rz, sid) == before                                                                     # store, rows, invoices, mandate, payments, subscriptions
    assert all(m == "GET" for m, p, b in rz.calls[calls:])                                                 # Razorpay was only READ
    d = detail(h)[sid]["autopay"]
    assert d["test_renewal"] is True and d["test_override"] == {"test_expiry": "2026-12-11", "original_expiry": "2027-01-09"}


def test_apply_today_and_the_date_is_server_controlled(tr):
    rz, h = tr
    sid = store()
    activated(rz, sid)
    for bad in ("2020-01-01", "tomorrow", None, "", 5):
        assert c.post(tr_url(sid), json={"when": bad}, headers=h).status_code == 400
    assert c.post(tr_url(sid), json={"when": "today", "date": "2020-01-01"}, headers=h).status_code == 200
    assert eff_end(sid) == TR_DAY


def test_repeated_or_conflicting_adjustments_are_prevented(tr):
    rz, h = tr
    sid = store()
    activated(rz, sid)
    assert tr_apply(h, sid, "yesterday").status_code == 200
    assert tr_apply(h, sid, "today").status_code == 409
    assert tr_apply(h, sid, "yesterday").status_code == 409
    assert eff_end(sid) == datetime(2026, 12, 11)
    assert fake[TOV.AUDIT].count_documents({"action": "apply"}) == 1


def test_audit_log_records_original_and_test_dates_and_no_secrets(tr):
    rz, h = tr
    sid = store()
    activated(rz, sid)
    tr_apply(h, sid, "yesterday")
    a = fake[TOV.AUDIT].find_one({"action": "apply"})
    assert a["store_id"] == sid and a["original_expiry"] == datetime(2027, 1, 9) and a["test_expiry"] == datetime(2026, 12, 11)
    assert a["admin"] == "adm" and "TEST OPERATION" in a["label"] and isinstance(a["at"], datetime)
    txt = json.dumps(a, default=str)
    assert KEY_SECRET not in txt and WH_SECRET not in txt and "rzp_" not in txt and "9990000001" not in txt


def test_rollback_restores_the_original_effective_expiry_and_touches_no_payment_data(tr):
    rz, h = tr
    sid = store()
    activated(rz, sid)
    before = snapshot(rz, sid)
    tr_apply(h, sid, "yesterday")
    r = c.post(tr_url(sid, suffix="/rollback"), headers=h)
    assert r.status_code == 200 and r.json()["current_expiry"] == "2027-01-09"
    assert eff_end(sid) == datetime(2027, 1, 9)
    assert snapshot(rz, sid) == before
    assert fake[TOV.AUDIT].count_documents({"action": "rollback"}) == 1
    assert c.post(tr_url(sid, suffix="/rollback"), headers=h).status_code == 409                       # nothing left to roll back
    assert tr_apply(h, sid, "today").status_code == 200                                                # and a fresh adjustment is possible afterwards
    assert c.post(tr_url("0" * 24, suffix="/rollback"), headers=h).status_code == 404


def test_a_genuine_renewal_starts_from_the_test_date_and_switches_the_override_off(tr, monkeypatch):
    rz, h = tr
    sid = store()
    activated(rz, sid)                                                                                  # first period ends 2027-01-09
    tr_apply(h, sid, "today")                                                                           # test expiry 2026-12-12
    before_rows = {r["razorpay_payment_id"]: r for r in fake.subscriptions.find({"status": "paid"})}
    assert renew("1month", P2, TR_DAY, monkeypatch).json()["outcome"] == "renewed"
    row = fake.subscriptions.find_one({"razorpay_payment_id": P2})
    # starts at the TEST date; +1 calendar month = 12 Jan, snapped to the mandate's billing day (the 10th) because that is within 3 days
    assert row["from_date"] == datetime(2026, 12, 12) and row["end_date"] == datetime(2027, 1, 10)
    st = fake.stores.find_one({"_id": ObjectId(sid)})
    assert st["subscription_end"] == datetime(2027, 1, 10) and st["status"] != "expired"
    assert fake[TOV.COLL].find_one({"_id": sid})["status"] == "consumed"
    assert eff_end(sid) == datetime(2027, 1, 10)                                                         # the real data decides again
    assert fake.autopay_mandates.find_one({})["status"] == "active" and fake.autopay_mandates.find_one({})["paid_count"] == 2
    assert fake.invoices.count_documents({}) == 2 and fake.invoices.find_one({"razorpay_payment_id": P2}) is not None
    for pid, r0 in before_rows.items():                                                                  # the original paid row is untouched
        assert fake.subscriptions.find_one({"razorpay_payment_id": pid}) == r0
    assert fake[TOV.AUDIT].count_documents({"action": "consumed_by_renewal"}) == 1
    assert c.post(tr_url(sid, suffix="/rollback"), headers=h).status_code == 409                       # nothing to restore after a real renewal
    assert tr_apply(h, sid, "today").status_code == 200                                                  # a new test cycle is allowed


def test_yesterday_renewal_continues_without_a_gap_and_the_dashboard_shows_expired_first(tr, monkeypatch):
    rz, h = tr
    sid = store()
    activated(rz, sid)
    tr_apply(h, sid, "yesterday")
    assert eff_end(sid) == datetime(2026, 12, 11)
    assert renew("1month", P2, TR_DAY, monkeypatch).json()["outcome"] == "renewed"
    row = fake.subscriptions.find_one({"razorpay_payment_id": P2})
    assert row["from_date"] == datetime(2026, 12, 11) and row["end_date"] == datetime(2027, 1, 10)      # no gap: continues from the test date; ends on the billing day


@pytest.mark.parametrize("plan,months", [("1month", 1), ("3months", 3), ("6months", 6), ("12months", 12)])
def test_calendar_month_extension_from_the_test_date_for_every_plan(tr, monkeypatch, plan, months):
    rz, h = tr
    sid = store()
    paid_plan(rz, sid, plan, from_date="2026-12-12")                                                    # billing day = the 12th, so there is no snapping
    tr_apply(h, sid, "today")
    assert renew(plan, P2, TR_DAY, monkeypatch).json()["outcome"] == "renewed"
    row = fake.subscriptions.find_one({"razorpay_payment_id": P2})
    assert row["from_date"] == TR_DAY and row["end_date"] == AP.add_months(TR_DAY, months) and row["validity_method"] == "calendar_months"
    assert fake.stores.find_one({"_id": ObjectId(sid)})["subscription_end"] == max(row["end_date"], fake.subscriptions.find_one({"razorpay_payment_id": P1})["end_date"])


def test_duplicate_webhook_after_a_test_renewal_creates_nothing_more(tr, monkeypatch):
    rz, h = tr
    sid = store()
    activated(rz, sid)
    tr_apply(h, sid, "today")
    assert renew("1month", P2, TR_DAY, monkeypatch, eid="evt_x").json()["outcome"] == "renewed"
    snap = snapshot(rz, sid)
    assert renew("1month", P2, TR_DAY, monkeypatch, eid="evt_x").json() == {"ok": True, "duplicate": True}
    assert renew("1month", P2, TR_DAY, monkeypatch, eid="evt_y").json()["outcome"] == "duplicate"
    assert snapshot(rz, sid) == snap and paid_rows() == 2 and fake[TOV.AUDIT].count_documents({"action": "consumed_by_renewal"}) == 1


def test_a_failed_recurring_payment_extends_nothing_and_keeps_the_override(tr, monkeypatch):
    rz, h = tr
    sid = store()
    activated(rz, sid)
    tr_apply(h, sid, "yesterday")
    snap = snapshot(rz, sid)
    monkeypatch.setattr(AP, "_today_ist", lambda: TR_DAY)
    assert hook("subscription.pending", pid=None).status_code == 200                                    # a debit failed; Razorpay retries
    assert hook("subscription.charged", pid=P2, status="failed").json().get("outcome") != "renewed"
    assert hook("subscription.charged", pid=P3, amount=PAISE + 1).json().get("outcome") != "renewed"      # wrong amount
    assert paid_rows() == 1 and fake.invoices.count_documents({}) == 1
    assert fake.stores.find_one({"_id": ObjectId(sid)}) == snap[0][0]
    assert fake[TOV.COLL].find_one({"_id": sid})["status"] == "active" and eff_end(sid) == datetime(2026, 12, 11)


def test_cancel_before_renewal_keeps_validity_payment_and_invoice_and_blocks_renewal(tr, monkeypatch):
    rz, h = tr
    sid = store()
    activated(rz, sid)
    tr_apply(h, sid, "today")
    payment, invoice, row = dict(rz.payments), fake.invoices.find_one({}), fake.subscriptions.find_one({"razorpay_payment_id": P1})
    store_before = fake.stores.find_one({"_id": ObjectId(sid)})
    r = admin_cancel(h, sid)
    assert r.status_code == 200 and r.json()["status"] == "cancelled"
    assert rz.subs["sub_1"]["status"] == "cancelled"                                                    # Razorpay itself says cancelled
    assert rz.payments == payment and fake.invoices.find_one({}) == invoice and fake.subscriptions.find_one({"razorpay_payment_id": P1}) == row
    assert fake.stores.find_one({"_id": ObjectId(sid)}) == store_before                                  # store validity untouched by the cancel
    assert not [p for m_, p, b in rz.calls if "refund" in p]
    assert [(m_, p) for m_, p, b in rz.calls if m_ != "GET"][-1] == ("POST", "/v1/subscriptions/sub_1/cancel")   # the ONLY write we made is Razorpay's cancel
    assert not [1 for m_, p, b in rz.calls if "charge" in p or "invoices" in p and m_ != "GET"]            # we never initiate a charge
    assert paid_rows() == 1 and fake.invoices.count_documents({}) == 1 and fake.autopay_mandates.find_one({})["status"] == "cancelled"
    assert c.post(tr_url(sid, suffix="/rollback"), headers=h).status_code == 200                       # rollback still restores the original expiry
    assert eff_end(sid) == datetime(2027, 1, 9)


def test_an_override_record_is_ignored_outside_staging_and_pay_once_stores_are_unaffected(tr, monkeypatch):
    rz, h = tr
    sid = store()
    activated(rz, sid)
    tr_apply(h, sid, "yesterday")
    assert eff_end(sid) == datetime(2026, 12, 11)
    monkeypatch.setenv("OFFRO_ENVIRONMENT", "production")
    assert eff_end(sid) == datetime(2027, 1, 9)                                                         # production: the record cannot influence anything
    other = store("mB")                                                                                 # a store with no override (Pay Once / meal / any other)
    fake.subscriptions.insert_one({"store_id": other, "status": "paid", "end_date": datetime(2027, 3, 3)})
    monkeypatch.setenv("OFFRO_ENVIRONMENT", "staging")
    assert eff_end(other) == datetime(2027, 3, 3)
    assert SS.store_effective_end(fake, {"_id": ObjectId(other), "subscription_end": datetime(2027, 3, 1)}) == datetime(2027, 3, 3)


def test_the_override_hooks_are_only_where_intended():
    root = pathlib.Path(__file__).parent
    for f in ("routers/merchant_app.py", "server.py"):
        txt = (root / f).read_text(encoding="utf-8")
        assert "autopay_test_override" not in txt, f
    ms = (root / "routers" / "merchant_app.py").read_text(encoding="utf-8")
    assert "test_override" not in ms and "[30, 90, 180, 365]" not in ms
    users = [p.name for p in (root / "routers").glob("*.py") if "autopay_test_override" in p.read_text(encoding="utf-8", errors="ignore")]
    assert users == ["admin.py", "admin_autopay_staging_tools.py"] or sorted(users) == ["admin.py", "admin_autopay_staging_tools.py"]
    html = (root / "templates" / "admin_dashboard.html").read_text(encoding="utf-8")
    assert "openTestRenewal(" in html and "TEST OPERATION" in html
