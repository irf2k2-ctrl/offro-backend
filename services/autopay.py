"""services/autopay.py - Razorpay UPI AutoPay (Subscriptions API) for MERCHANT store subscriptions in India (INR).

Pay Once (orders + /merchant/subscribe + /merchant/subscribe/verify) is NOT touched by this module.

Money flow
  1. merchant picks AutoPay -> POST /merchant/autopay/subscribe creates (or reuses) a Razorpay Plan for (plan, amount) and a Razorpay
     Subscription, plus a PENDING `subscriptions` row (pay_mode "autopay") and an `autopay_mandates` record.
  2. the app opens Razorpay checkout with subscription_id; the merchant approves the UPI mandate in PhonePe / any UPI app. The first
     cycle is charged at that moment.
  3. the FIRST charge is confirmed by (a) POST /merchant/autopay/verify (signature + a server-side fetch of the payment and the
     subscription from Razorpay) and/or (b) the signed `subscription.charged` webhook. Whichever arrives first activates; the other is a no-op.
     The first-time store then follows the EXISTING approval rule (store -> "waiting_approval", admin approves).
  4. every later `subscription.charged` webhook adds a PAID renewal row + invoice and moves the store's subscription_end forward
     (store status untouched). A failed / pending / halted / cancelled event never extends anything and notifies the merchant.
Idempotency: webhook event id (razorpay_webhook_events) AND the Razorpay payment id (one subscriptions row / one invoice per payment).

CHECKOUT CONFIRMATION (verify_with_razorpay): the Flutter plugin (razorpay_flutter) documents its signature only for Orders, so the client signature is
SUPPORTING evidence only and a missing one never fails verification. Nothing is activated on a client-supplied payment id / signature. The server
(1) takes the subscription from ITS OWN mandate record (never from the client), (2) fetches the subscription, the payment and the subscription's
invoices from Razorpay and requires: subscription authenticated/active on OUR plan with OUR merchant/store notes; payment captured, our exact amount, INR;
and a PAID invoice of THAT subscription whose payment_id is this payment. A payment of another subscription / merchant / a Pay Once order fails (3).

SCOPE: Store subscriptions only (KIND). Banners, products, bookings, daily services and customer meal plans never reach this module.
"""
import base64
import calendar
import hashlib
import hmac
import json
import os
import re
import time
from datetime import datetime, timedelta
from typing import Optional

from bson import ObjectId

# plan id -> (Razorpay period, interval, total_count = number of cycles the mandate allows). Cycles are capped around 10 years.
PLAN_CYCLES = {
    "1month":   ("monthly", 1, 120),
    "3months":  ("monthly", 3, 40),
    "6months":  ("monthly", 6, 20),
    "12months": ("yearly", 1, 10),
}
PLAN_DAYS = {"1month": 30, "3months": 90, "6months": 180, "12months": 365}   # same as routers/merchant_app.plan_days
PLAN_MONTHS = {"1month": 1, "3months": 3, "6months": 6, "12months": 12}   # billing cycle length in CALENDAR months (what Razorpay charges by)
RENEW_LAG_DAYS = 7      # a renewal that lands up to this many days after the previous end still continues it (no gap); later = starts today
KIND = "store_subscription"            # the ONLY thing AutoPay may pay for
MAX_UPI_AUTOPAY_PAISE = 1_500_000      # UPI AutoPay debits above INR 15,000 need extra authentication on every debit
LIVE_STATES = ("authenticated", "active", "pending")      # a mandate in one of these blocks a second AutoPay for the same store


def webhook_secret() -> str:
    return os.environ.get("RAZORPAY_WEBHOOK_SECRET", "").strip()


def enabled() -> bool:
    """AutoPay is offered only when the webhook secret is configured (without it recurring charges could never be reconciled)."""
    return bool(webhook_secret()) and os.environ.get("AUTOPAY_DISABLED", "").strip().lower() not in ("1", "true", "yes")


def verify_checkout_signature(payment_id: str, subscription_id: str, signature: str, secret: str) -> bool:
    """Razorpay checkout signature for subscriptions: HMAC-SHA256(payment_id + '|' + subscription_id, key_secret)."""
    if not (payment_id and subscription_id and signature and secret):
        return False
    exp = hmac.new(secret.encode(), f"{payment_id}|{subscription_id}".encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(exp, str(signature))


def verify_webhook_signature(raw_body: bytes, signature: str, secret: str) -> bool:
    """X-Razorpay-Signature = hex HMAC-SHA256 of the EXACT raw request body with the webhook secret."""
    if not (raw_body is not None and signature and secret):
        return False
    exp = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(exp, str(signature))


def _today_ist() -> datetime:
    n = datetime.utcnow() + timedelta(hours=5, minutes=30)
    return datetime(n.year, n.month, n.day)


# ── quote / plans ────────────────────────────────────────────────────────────
def quote(db, plan: str) -> dict:
    """India price for [plan] incl. GST, with NO discount (AutoPay never carries a discount code)."""
    doc = db.pricing.find_one({}) or {}
    gst = doc.get("gst_percent", 18)
    plans = {p["id"]: p for p in doc.get("plans", [
        {"id": "1month", "label": "1 Month", "price": 499}, {"id": "3months", "label": "3 Months", "price": 1299},
        {"id": "6months", "label": "6 Months", "price": 2299}, {"id": "12months", "label": "12 Months", "price": 3999}])}
    if plan not in PLAN_CYCLES or plan not in plans:
        raise ValueError("invalid_plan")
    price = plans[plan]["price"]
    gst_amt = round(price * gst / 100, 2)
    total = round(price + gst_amt, 2)
    return {"plan": plan, "label": plans[plan].get("label", plan), "price": price, "gst_percent": gst, "gst": gst_amt, "total": total,
            "paise": int(round(total * 100))}


PLAN_WAIT_S, PLAN_ABANDON_S = 15.0, 60.0     # how long a request waits for another request that is creating the same Plan / when a claim is considered abandoned


def plan_key(mode: str, plan: str, paise: int, rev: int = 0) -> str:
    """Mode-scoped cache key. Historical keys ('1month:5250') carry no mode and are never read again - they are kept untouched."""
    return f"{mode}:{plan}:{paise}" + (f":r{rev}" if rev else "")


def find_cached_plan(db, mode: str, plan: str, paise: int):
    """The usable cached Plan for THIS Razorpay mode (Test and Live never share one). Entries without a recorded mode, entries of the other mode,
    placeholders still being created and entries marked stale are ignored. Read-only."""
    return db.razorpay_plans.find_one({"mode": mode, "plan": plan, "amount_paise": paise, "razorpay_plan_id": {"$nin": [None, ""]}, "stale": {"$ne": True}},
                                      sort=[("created_at", -1)])


def mark_plan_stale(db, plan_id: str, mode: str, reason: str) -> None:
    """Razorpay says this Plan id does not exist for the current account: stop reusing it. The record (and its id) is KEPT - only flagged."""
    db.razorpay_plans.update_one({"razorpay_plan_id": plan_id, "mode": mode, "stale": {"$ne": True}},
                                 {"$set": {"stale": True, "stale_reason": reason, "stale_at": datetime.utcnow()}})


def get_or_create_plan(db, rzp, plan: str, paise: int, mode: str) -> str:
    """The Razorpay Plan id for (mode, plan, amount): created once per mode and cached, so an admin price change simply creates a new Plan.
    A claim document (unique key) makes concurrent requests create ONE Plan: the others wait for it. Existing records are never overwritten."""
    base = {"mode": mode, "plan": plan, "amount_paise": paise}
    period, interval, _count = PLAN_CYCLES[plan]
    for _round in range(6):
        hit = find_cached_plan(db, mode, plan, paise)
        if hit:
            return hit["razorpay_plan_id"]
        # The revision counts only SETTLED entries (stale or finished): a live claim of another request keeps the same key, so the unique key makes
        # concurrent requests collide (and wait) instead of each creating its own Plan.
        rev = db.razorpay_plans.count_documents({**base, "$or": [{"stale": True}, {"razorpay_plan_id": {"$nin": [None, ""]}}]})
        now = datetime.utcnow()
        claim = {"key": plan_key(mode, plan, paise, rev), **base, "status": "creating", "created_at": now, "claimed_at": now}
        try:
            db.razorpay_plans.insert_one(dict(claim))
        except Exception as e:
            if not _is_dup(e):
                raise
            # Another request holds this claim (or the revision already exists): wait for its Plan, else retire an abandoned claim and go again.
            deadline = time.monotonic() + PLAN_WAIT_S
            while time.monotonic() < deadline:
                hit = find_cached_plan(db, mode, plan, paise)
                if hit:
                    return hit["razorpay_plan_id"]
                time.sleep(0.1)
            db.razorpay_plans.update_many({**base, "status": "creating", "razorpay_plan_id": {"$exists": False},
                                           "claimed_at": {"$lt": datetime.utcnow() - timedelta(seconds=PLAN_ABANDON_S)}},
                                          {"$set": {"stale": True, "stale_reason": "creation_abandoned", "stale_at": datetime.utcnow()}})
            continue
        try:
            res = rzp("POST", "/v1/plans", {"period": period, "interval": interval,
                                            "item": {"name": f"OffrO store subscription - {plan}", "amount": paise, "currency": "INR"},
                                            "notes": {"offro_plan": plan}})
            pid = (res or {}).get("id")
            if not pid:
                raise RuntimeError("razorpay_plan_failed")
        except Exception:
            db.razorpay_plans.update_one({"key": claim["key"], "razorpay_plan_id": {"$exists": False}},
                                         {"$set": {"stale": True, "stale_reason": "creation_failed", "stale_at": datetime.utcnow()}})
            raise
        db.razorpay_plans.update_one({"key": claim["key"]}, {"$set": {"razorpay_plan_id": pid, "status": "ready", "mode": mode}})
        return pid
    raise RuntimeError("razorpay_plan_busy")



# ── independent verification against Razorpay's own records ─────────────────
_PAY_RE = re.compile(r"^pay_[A-Za-z0-9]{8,30}$")
_VERIFY_MAX, _VERIFY_WINDOW = 20, timedelta(minutes=10)


def _http_status(e) -> Optional[int]:
    return getattr(getattr(e, "response", None), "status_code", None)


def _is_dup(e) -> bool:
    return type(e).__name__ == "DuplicateKeyError"


def rate_ok(db, mandate) -> bool:
    """At most 20 verification attempts per mandate per 10 minutes (each one costs Razorpay API calls made with OUR key)."""
    now = datetime.utcnow()
    db.autopay_mandates.update_one({"_id": mandate["_id"], "$or": [{"verify_window": {"$exists": False}},
                                                                    {"verify_window": {"$lt": now - _VERIFY_WINDOW}}]},
                                   {"$set": {"verify_window": now, "verify_attempts": 0}})
    db.autopay_mandates.update_one({"_id": mandate["_id"]}, {"$inc": {"verify_attempts": 1}})
    cur = db.autopay_mandates.find_one({"_id": mandate["_id"]}) or {}
    return int(cur.get("verify_attempts", 0)) <= _VERIFY_MAX


def _invoice_ok(inv: dict, sid: str, pid: str, paise: int) -> bool:
    paid = inv.get("amount_paid")
    return (str(inv.get("status")) == "paid" and inv.get("payment_id") == pid
            and (inv.get("subscription_id") in (None, sid))
            and int(paid if paid is not None else inv.get("amount") or -1) == int(paise)
            and str(inv.get("currency") or "INR").upper() == "INR")


def verify_with_razorpay(rzp, mandate: dict, payment_id: str) -> dict:
    """Decide from Razorpay's own records whether [payment_id] is the captured first payment of THIS mandate's subscription.
    -> {"state": "confirmed"|"pending"|"rejected", "reason": str, "invoice_id": str|None, "amount": int|None}
    pending = cannot be decided yet (Razorpay unreachable / still processing): nothing is activated, the webhook or a later call completes it."""
    def out(state, reason, invoice_id=None, amount=None):
        return {"state": state, "reason": reason, "invoice_id": invoice_id, "amount": amount}
    if not isinstance(payment_id, str) or not _PAY_RE.match(payment_id):
        return out("rejected", "bad_payment_id")
    sid, paise = mandate["razorpay_subscription_id"], int(mandate["amount_paise"])
    try:
        sub = rzp("GET", f"/v1/subscriptions/{sid}") or {}
    except Exception as e:
        return out("rejected" if _http_status(e) in (400, 404) else "pending", "subscription_fetch")
    if sub.get("id") not in (None, sid):
        return out("rejected", "subscription_id_mismatch")
    st = str(sub.get("status"))
    if st in ("halted", "cancelled", "completed", "expired", "paused"):
        return out("rejected", "subscription_" + st)
    if st not in ("authenticated", "active"):
        return out("pending", "subscription_" + (st or "unknown"))
    if sub.get("plan_id") != mandate.get("razorpay_plan_id"):
        return out("rejected", "plan_mismatch")
    notes = sub.get("notes") or {}
    if (str(notes.get("offro_merchant_id")) != str(mandate["merchant_id"]) or str(notes.get("offro_store_id")) != str(mandate["store_id"])
            or notes.get("offro_kind") not in (None, KIND)):
        return out("rejected", "notes_mismatch")
    try:
        pay = rzp("GET", f"/v1/payments/{payment_id}") or {}
    except Exception as e:
        return out("rejected" if _http_status(e) in (400, 404) else "pending", "payment_fetch")
    if pay.get("id") not in (None, payment_id):
        return out("rejected", "payment_id_mismatch")
    ps = str(pay.get("status"))
    if ps in ("failed", "refunded"):
        return out("rejected", "payment_" + ps)
    if ps != "captured":
        return out("pending", "payment_" + (ps or "unknown"))
    if pay.get("error_code"):
        return out("rejected", "payment_error")
    if int(pay.get("amount") or -1) != paise:
        return out("rejected", "amount_mismatch")
    if str(pay.get("currency") or "").upper() != "INR":
        return out("rejected", "currency_mismatch")
    # Payment <-> subscription binding, route 1: the subscription's own invoices (GET /v1/invoices?subscription_id=).
    try:
        lst = rzp("GET", f"/v1/invoices?subscription_id={sid}&count=100") or {}
        items = lst.get("items") or []
    except Exception as e:
        if _http_status(e) not in (400, 404):
            return out("pending", "invoices_fetch")
        items = []
    for inv in items:
        if inv.get("payment_id") == payment_id:
            return (out("confirmed", "ok", inv.get("id"), paise) if _invoice_ok(inv, sid, payment_id, paise)
                    else out("rejected", "invoice_not_paid_or_amount"))
    # route 2: the payment's own invoice_id, fetched from Razorpay, must belong to THIS subscription.
    inv_id = pay.get("invoice_id")
    if inv_id:
        try:
            inv = rzp("GET", f"/v1/invoices/{inv_id}") or {}
        except Exception as e:
            return out("rejected" if _http_status(e) in (400, 404) else "pending", "invoice_fetch")
        if inv.get("subscription_id") == sid and _invoice_ok({**inv, "subscription_id": sid}, sid, payment_id, paise):
            return out("confirmed", "ok", inv_id, paise)
        return out("rejected", "payment_not_on_subscription")
    # No invoice links this payment to the subscription. If the subscription already has invoices, this payment is not one of them.
    return out("rejected" if items else "pending", "payment_not_on_subscription" if items else "no_invoice_yet")


# ── notifications (best effort, never raise) ────────────────────────────────
def _fcm_access_token(sa_json: str, pid: str):
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding
    import urllib.request as ureq
    sa = json.loads(sa_json)
    now = int(time.time())
    b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=")
    head = b64(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    body = b64(json.dumps({"iss": sa["client_email"], "scope": "https://www.googleapis.com/auth/firebase.messaging",
                           "aud": "https://oauth2.googleapis.com/token", "iat": now, "exp": now + 3600}).encode())
    pk = serialization.load_pem_private_key(sa["private_key"].encode(), password=None)
    sig = pk.sign(head + b"." + body, padding.PKCS1v15(), hashes.SHA256())
    jwt = (head + b"." + body + b"." + b64(sig)).decode()
    req = ureq.Request("https://oauth2.googleapis.com/token",
                       data=("grant_type=urn%3Aietf%3Aparams%3Aoauth%3Agrant-type%3Ajwt-bearer&assertion=" + jwt).encode(),
                       headers={"Content-Type": "application/x-www-form-urlencoded"})
    with ureq.urlopen(req, timeout=10) as r:
        return json.loads(r.read())["access_token"], sa.get("project_id", pid)


def push_to_merchant(db, merchant_id: str, title: str, body: str, data: Optional[dict] = None) -> bool:
    """FCM push to the merchant's saved device token. Returns False (and never raises) when push is not configured / no token."""
    try:
        sa_json = os.environ.get("FIREBASE_SERVICE_ACCOUNT_JSON", "").strip()
        pid = os.environ.get("FIREBASE_PROJECT_ID", "").strip()
        if not sa_json:
            return False
        q = [{"merchant_id": str(merchant_id)}]
        try:
            q.append({"_id": ObjectId(str(merchant_id))})
        except Exception:
            pass
        acct = db.accounts.find_one({"$or": q}, {"fcm_token": 1}) or {}
        tok = str(acct.get("fcm_token") or "").strip()
        if not tok:
            return False
        import urllib.request as ureq
        access, project = _fcm_access_token(sa_json, pid)
        msg = {"message": {"token": tok, "notification": {"title": title, "body": body},
                           "android": {"priority": "high", "notification": {"channel_id": "offro_high_importance", "sound": "default"}},
                           "apns": {"payload": {"aps": {"alert": {"title": title, "body": body}, "sound": "default"}}},
                           "data": {"type": "autopay", "title": title, "body": body, **{k: str(v) for k, v in (data or {}).items()}}}}
        req = ureq.Request(f"https://fcm.googleapis.com/v1/projects/{project}/messages:send", data=json.dumps(msg).encode(),
                           headers={"Authorization": f"Bearer {access}", "Content-Type": "application/json"})
        with ureq.urlopen(req, timeout=10):
            pass
        return True
    except Exception as e:                                   # a failed push must never fail a webhook
        print(f"[AUTOPAY] push failed: {type(e).__name__}")
        return False


_NOTICES = {
    "payment_failed": ("AutoPay payment failed", "Your OffrO AutoPay payment could not be processed. Razorpay will retry; your subscription is not extended until it succeeds."),
    "halted": ("AutoPay stopped", "Your OffrO AutoPay was stopped after repeated failed payments. Please renew your subscription or set up AutoPay again."),
    "cancelled": ("AutoPay cancelled", "Your OffrO AutoPay mandate was cancelled. Your subscription stays active until its end date."),
    "completed": ("AutoPay completed", "Your OffrO AutoPay has completed all its payments."),
}


def notify(db, mandate: dict, kind: str, push=None) -> None:
    title, msg = _NOTICES[kind]
    db.autopay_mandates.update_one({"_id": mandate["_id"]}, {"$set": {"notice": {"kind": kind, "title": title, "message": msg,
                                                                                "at": datetime.utcnow()}}})
    try:
        (push or push_to_merchant)(db, mandate.get("merchant_id"), title, msg, {"kind": kind, "store_id": mandate.get("store_id")})
    except Exception:
        pass


# ── renewal validity: calendar months (AutoPay renewals ONLY; Pay Once keeps plan_days) ─────────────────────────────
def add_months(d: datetime, months: int, day: Optional[int] = None) -> datetime:
    """Calendar-month arithmetic at midnight: clips to the month's last day (31 Jan + 1 month = 28/29 Feb), never overflows into the next month.
    [day] pins the day-of-month (still clipped) - used to stay on the billing day instead of drifting after a short month."""
    y, m0 = divmod(d.year * 12 + (d.month - 1) + int(months), 12)
    m = m0 + 1
    return datetime(y, m, min(int(day or d.day), calendar.monthrange(y, m)[1]))


def autopay_renewal_period(prev_end: Optional[datetime], today: datetime, plan: str, anchor_day: Optional[int] = None):
    """(start, end) of the period one successful AutoPay renewal buys.
    - previous period still running, or ended at most RENEW_LAG_DAYS ago: the new period CONTINUES it (start = previous end) -> no gap, no overlap;
    - ended longer ago: it starts today (the store really was uncovered).
    End = start + the plan's calendar months, snapped to the billing day-of-month (anchor_day) when that is within 3 days, so 31 Jan -> 28 Feb ->
    31 Mar -> 30 Apr does not drift to the 28th."""
    n = PLAN_MONTHS[plan]
    today = datetime(today.year, today.month, today.day)
    if prev_end is not None and datetime(prev_end.year, prev_end.month, prev_end.day) >= today - timedelta(days=RENEW_LAG_DAYS):
        start = datetime(prev_end.year, prev_end.month, prev_end.day)
        end = add_months(start, n)
        if anchor_day:
            snapped = add_months(start, n, anchor_day)
            if abs((snapped - end).days) <= 3:
                end = snapped
    else:
        start = today
        end = add_months(start, n)
    return start, end


def _anchor_day(db, mandate) -> Optional[int]:
    """The billing day-of-month = the day the FIRST paid period started on."""
    row = db.subscriptions.find_one({"_id": mandate.get("subscription_row_id")}) or {}
    d = row.get("from_date")
    return d.day if isinstance(d, datetime) else None


def _cycle_end_from_razorpay(raw) -> Optional[datetime]:
    """Razorpay's own end of the current billing cycle (epoch seconds, subscription entity `current_end`) as an IST date - AUDIT ONLY."""
    try:
        n = datetime.utcfromtimestamp(int(raw)) + timedelta(hours=5, minutes=30)
        return datetime(n.year, n.month, n.day)
    except Exception:
        return None


# ── charges ──────────────────────────────────────────────────────────────────
def _activate_first(db, mandate, row, payment_id, log_tx, rzp_invoice_id=None):
    """First paid cycle: SAME business rule as Pay Once - the store goes to 'waiting_approval' for the admin."""
    store_oid = ObjectId(str(mandate["store_id"]))
    store = db.stores.find_one({"_id": store_oid}) or {}
    db.stores.update_one({"_id": store_oid}, {"$set": {"status": "waiting_approval", "subscription_plan": row["plan"],
                                                       "subscription_start": row["from_date"], "subscription_end": row["end_date"],
                                                       "razorpay_payment_id": payment_id}})
    invoice_no = f"LS-{datetime.utcnow().strftime('%Y%m%d')}-{str(row['_id'])[-6:].upper()}"
    db.subscriptions.update_one({"_id": row["_id"]}, {"$set": {"invoice_no": invoice_no}})
    _invoice(db, row, mandate, payment_id, invoice_no, store.get("store_name", ""), row["from_date"], row["end_date"], rzp_invoice_id)
    log_tx(mandate["merchant_id"], "subscription", f"Subscribed '{store.get('store_name','')}' - {row['plan']} (AutoPay)", amount=row["total"],
           meta={"store_id": mandate["store_id"], "plan": row["plan"], "invoice": invoice_no, "autopay": True})
    return invoice_no


def _invoice(db, row, mandate, payment_id, invoice_no, store_name, from_date, end_date, rzp_invoice_id=None):
    if db.invoices.find_one({"razorpay_payment_id": payment_id}):
        return
    acct = db.accounts.find_one({"merchant_id": str(mandate["merchant_id"])}) or {}
    try:
      db.invoices.insert_one({
        "invoice_no": invoice_no, "merchant_id": mandate["merchant_id"], "merchant_name": acct.get("name"), "merchant_phone": acct.get("phone"),
        "store_id": mandate["store_id"], "store_name": store_name, "plan": row["plan"], "base_price": row["price"],
        "original_amount": row["price"], "discount_code": "", "discount_type": None, "discount_scope": None, "discount_value": 0,
        "discount_amount": 0, "final_amount": row["price"], "gst": row["gst"], "total": row["total"], "from_date": from_date, "end_date": end_date,
        "razorpay_payment_id": payment_id, "razorpay_invoice_id": rzp_invoice_id, "pay_mode": "autopay", "created_at": datetime.utcnow(),
        "currency_code": "INR", "currency_symbol": "₹", "tax_label": "GST"})
    except Exception as e:
        if not _is_dup(e):          # the partial unique index (AutoPay invoices) refused a second invoice for the same payment: fine
            raise


def apply_charge(db, mandate: dict, payment_id: str, amount_paise: int, log_tx, source: str, rzp_invoice_id=None, cycle_end=None) -> str:
    """Record ONE successful Razorpay charge exactly once. -> 'activated' | 'renewed' | 'duplicate' | 'amount_mismatch'."""
    if not payment_id:
        return "ignored"
    if mandate.get("kind", KIND) != KIND:
        return "ignored"                                       # AutoPay is for Store subscriptions only
    if db.subscriptions.find_one({"razorpay_payment_id": payment_id}):
        return "duplicate"
    if amount_paise is not None and int(amount_paise) != int(mandate["amount_paise"]):
        print(f"[AUTOPAY] amount mismatch for {mandate.get('razorpay_subscription_id')}: not applied")
        return "amount_mismatch"
    row = db.subscriptions.find_one({"_id": mandate["subscription_row_id"]})
    result = None
    if row and row.get("status") == "pending":
        try:
            claimed = db.subscriptions.update_one({"_id": row["_id"], "status": "pending"},
                                                  {"$set": {"status": "paid", "razorpay_payment_id": payment_id, "paid_at": datetime.utcnow(),
                                                            "paid_via": source, "razorpay_invoice_id": rzp_invoice_id}})
        except Exception as e:
            if _is_dup(e):
                return "duplicate"
            raise
        if claimed.modified_count != 1:
            return "duplicate"
        result = "activated"
        _activate_first(db, mandate, {**row, "status": "paid"}, payment_id, log_tx, rzp_invoice_id)
    else:
        store_oid = ObjectId(str(mandate["store_id"]))
        store = db.stores.find_one({"_id": store_oid}) or {}
        from services import store_status as _ss
        prev_end = _ss.store_effective_end(db, store) if store else None
        today = _today_ist()
        start, end = autopay_renewal_period(prev_end, today, mandate["plan"], _anchor_day(db, mandate))      # calendar months, no gap, month-end safe
        rzp_end = _cycle_end_from_razorpay(cycle_end)
        doc = {"store_id": str(mandate["store_id"]), "merchant_id": mandate["merchant_id"], "plan": mandate["plan"], "from_date": start,
               "end_date": end, "price": mandate["price"], "gst": mandate["gst"], "gst_percent": mandate["gst_percent"],
               "total": mandate["total"], "final_amount": mandate["price"], "original_amount": mandate["price"], "discount_code": "",
               "discount_amount": 0, "status": "paid", "pay_mode": "autopay", "renewal": True, "razorpay_order_id": None,
               "razorpay_subscription_id": mandate["razorpay_subscription_id"], "razorpay_payment_id": payment_id, "razorpay_invoice_id": rzp_invoice_id,
               "paid_at": datetime.utcnow(), "paid_via": source, "created_at": datetime.utcnow(),
               "currency_code": "INR", "currency_symbol": "₹", "tax_label": "GST",
               "validity_method": "calendar_months", "razorpay_cycle_end": rzp_end,
               "razorpay_cycle_end_diff_days": (rzp_end - end).days if rzp_end else None}
        try:
            up = db.subscriptions.update_one({"razorpay_payment_id": payment_id}, {"$setOnInsert": doc}, upsert=True)
        except Exception as e:
            if _is_dup(e):
                return "duplicate"
            raise
        if up.upserted_id is None:
            return "duplicate"
        new = db.subscriptions.find_one({"_id": up.upserted_id})
        invoice_no = f"LS-{datetime.utcnow().strftime('%Y%m%d')}-{str(new['_id'])[-6:].upper()}"
        db.subscriptions.update_one({"_id": new["_id"]}, {"$set": {"invoice_no": invoice_no}})
        _invoice(db, new, mandate, payment_id, invoice_no, store.get("store_name", ""), start, end, rzp_invoice_id)
        cur = _ss.parse_dt(store.get("subscription_end"))
        if cur is None or end > cur:        # only the end date / plan move forward; the store's status is NOT changed by a renewal
            db.stores.update_one({"_id": store_oid}, {"$set": {"subscription_end": end, "subscription_plan": mandate["plan"]}})
        log_tx(mandate["merchant_id"], "subscription", f"AutoPay renewal '{store.get('store_name','')}' - {mandate['plan']}", amount=mandate["total"],
               meta={"store_id": mandate["store_id"], "plan": mandate["plan"], "invoice": invoice_no, "autopay": True})
        from services import autopay_test_override as _tov     # staging test facility: a genuine recorded renewal switches the test override off
        _tov.consume(db, mandate["store_id"], payment_id)
        result = "renewed"
    db.autopay_mandates.update_one({"_id": mandate["_id"]}, {"$inc": {"paid_count": 1},
                                                               "$set": {"last_charge_at": datetime.utcnow(), "notice": None,
                                                                        "status": mandate.get("status") if mandate.get("status") in TERMINAL else "active",
                                                                        "updated_at": datetime.utcnow()}})
    return result


TERMINAL = ("cancelled", "completed", "abandoned")


def _set_status(db, mandate, status, extra=None):
    cur = mandate.get("status")
    if cur in TERMINAL:
        return False                                           # a late, out-of-order event never revives a finished mandate
    if status == "authenticated" and cur != "created":
        return False                                           # never go backwards (e.g. a late 'authenticated' after 'active')
    db.autopay_mandates.update_one({"_id": mandate["_id"]}, {"$set": {"status": status, "updated_at": datetime.utcnow(), **(extra or {})}})
    return True


# ── webhook ──────────────────────────────────────────────────────────────────
def claim_event(db, event_id: str, event: str) -> bool:
    """True when this event id should be processed now (first time, or a previous attempt ended in 'error')."""
    up = db.razorpay_webhook_events.update_one({"event_id": event_id},
                                               {"$setOnInsert": {"event_id": event_id, "event": event, "status": "processing",
                                                                 "received_at": datetime.utcnow()}}, upsert=True)
    if up.upserted_id is not None:
        return True
    re_ = db.razorpay_webhook_events.update_one({"event_id": event_id, "status": "error"},
                                                {"$set": {"status": "processing", "retried_at": datetime.utcnow()}})
    return re_.modified_count == 1


def finish_event(db, event_id: str, outcome: str, error: str = ""):
    db.razorpay_webhook_events.update_one({"event_id": event_id}, {"$set": {"status": "error" if error else "done", "outcome": outcome,
                                                                              "error": error[:300], "processed_at": datetime.utcnow()}})


def handle_event(db, payload: dict, log_tx, push=None) -> str:
    """Apply one verified Razorpay webhook payload. Returns an outcome string (stored on the event record)."""
    event = str(payload.get("event") or "")
    pl = payload.get("payload") or {}
    sub = ((pl.get("subscription") or {}).get("entity")) or {}
    sid = sub.get("id")
    if not event.startswith("subscription.") or not sid:
        return "ignored"
    mandate = db.autopay_mandates.find_one({"razorpay_subscription_id": sid})
    if not mandate:
        return "unknown_subscription"
    if mandate.get("kind", KIND) != KIND:
        return "ignored"
    if event == "subscription.authenticated":
        _set_status(db, mandate, "authenticated")
        return "authenticated"
    if event == "subscription.activated":
        _set_status(db, mandate, "active", {"next_charge_at": sub.get("charge_at")})
        return "active"
    if event == "subscription.charged":
        pay = ((pl.get("payment") or {}).get("entity")) or {}
        if str(pay.get("status") or "").lower() != "captured":
            return "payment_not_captured"
        if str(pay.get("currency") or "INR").upper() != "INR":
            return "currency_mismatch"
        inv = ((pl.get("invoice") or {}).get("entity")) or {}
        if inv and (inv.get("payment_id") not in (None, pay.get("id")) or inv.get("subscription_id") not in (None, sid)
                    or str(inv.get("status") or "paid") != "paid"):
            return "invoice_mismatch"                          # the signed payload itself is inconsistent: apply nothing
        out = apply_charge(db, mandate, pay.get("id"), pay.get("amount"), log_tx, "webhook", inv.get("id") or pay.get("invoice_id"),
                           cycle_end=sub.get("current_end"))
        if out in ("activated", "renewed"):
            db.autopay_mandates.update_one({"_id": mandate["_id"]}, {"$set": {"next_charge_at": sub.get("charge_at")}})
        return out
    if event == "subscription.pending":                        # a debit failed; Razorpay retries - NOTHING is extended
        _set_status(db, mandate, "pending")
        notify(db, mandate, "payment_failed", push)
        return "payment_failed"
    if event == "subscription.halted":
        _set_status(db, mandate, "halted")
        notify(db, mandate, "halted", push)
        return "halted"
    if event == "subscription.cancelled":
        _set_status(db, mandate, "cancelled")
        if not mandate.get("cancel_requested"):                # a merchant-initiated cancel is already confirmed on screen
            notify(db, mandate, "cancelled", push)
        return "cancelled"
    if event == "subscription.completed":
        _set_status(db, mandate, "completed")
        notify(db, mandate, "completed", push)
        return "completed"
    return "ignored"


# ── status reconcile (recovers a missed webhook; read-only towards Razorpay) ──
def reconcile(db, rzp, mandate: dict, log_tx) -> None:
    """Sync one unfinished mandate with Razorpay. Never raises. At most once every 15 s per mandate."""
    try:
        if mandate.get("status") not in ("created", "authenticated"):
            return
        now = datetime.utcnow()
        last = mandate.get("last_sync_at")
        if last and (now - last) < timedelta(seconds=15):
            return
        db.autopay_mandates.update_one({"_id": mandate["_id"]}, {"$set": {"last_sync_at": now}})
        sub = rzp("GET", f"/v1/subscriptions/{mandate['razorpay_subscription_id']}") or {}
        if str(sub.get("status")) not in ("authenticated", "active"):
            return
        row = db.subscriptions.find_one({"_id": mandate["subscription_row_id"]}) or {}
        if row.get("status") == "pending":
            lst = rzp("GET", f"/v1/invoices?subscription_id={mandate['razorpay_subscription_id']}&count=100") or {}
            for inv in lst.get("items") or []:
                pid = inv.get("payment_id")
                if pid and str(inv.get("status")) == "paid":
                    v = verify_with_razorpay(rzp, mandate, pid)
                    if v["state"] == "confirmed":
                        apply_charge(db, mandate, pid, v["amount"], log_tx, "reconcile", v["invoice_id"])
                        break
        fresh = db.autopay_mandates.find_one({"_id": mandate["_id"]}) or mandate
        _set_status(db, fresh, "active" if str(sub.get("status")) == "active" else "authenticated")
    except Exception as e:
        print(f"[AUTOPAY] reconcile skipped: {type(e).__name__}")


# ── indexes (AutoPay rows only; created only when the existing data has no conflict) ──
_PARTIAL = {"pay_mode": "autopay", "razorpay_payment_id": {"$type": "string"}}


def autopay_duplicate_payment_ids(db, collection: str) -> list:
    """READ-ONLY: AutoPay payment ids that appear more than once in [collection]. Checked before the unique index is created."""
    pipe = [{"$match": _PARTIAL}, {"$group": {"_id": "$razorpay_payment_id", "n": {"$sum": 1}}}, {"$match": {"n": {"$gt": 1}}}]
    return [{"payment_id": str(r["_id"]), "count": r["n"]} for r in db[collection].aggregate(pipe)]


def ensure_autopay_indexes(db) -> dict:
    """Partial UNIQUE index on razorpay_payment_id for AutoPay rows of `subscriptions` and `invoices`. Pay Once rows are outside the filter.
    If duplicate AutoPay payment ids already exist the index is NOT created and NOTHING is changed or deleted: the conflict is reported."""
    result = {}
    for col, name in (("subscriptions", "autopay_subs_payment_unique"), ("invoices", "autopay_invoices_payment_unique")):
        try:
            dups = autopay_duplicate_payment_ids(db, col)
            if dups:
                print(f"[AUTOPAY] index {name} NOT created: {len(dups)} duplicate AutoPay payment id(s) in {col}; no record was changed")
                result[col] = {"created": False, "duplicates": dups}
                continue
            db[col].create_index("razorpay_payment_id", name=name, unique=True, background=True, partialFilterExpression=_PARTIAL)
            result[col] = {"created": True, "duplicates": []}
        except Exception as e:
            print(f"[AUTOPAY] index {name} not created: {type(e).__name__}")
            result[col] = {"created": False, "error": type(e).__name__}
    return result


# ── cancellation, verified against Razorpay's own record ─────────────────────
def cancel_at_razorpay(rzp, sid: str):
    """Cancel the Razorpay subscription (mandate) NOW (cancel_at_cycle_end=0) and VERIFY the result against Razorpay.
    -> ("cancelled"|"pending"|"completed", paid_count). Raises RuntimeError when Razorpay's record cannot be confirmed or still shows it live.
    An error from the cancel call (e.g. 'already cancelled') is not trusted by itself: the subscription is fetched and its status decides."""
    err = None
    try:
        res = rzp("POST", f"/v1/subscriptions/{sid}/cancel", {"cancel_at_cycle_end": 0}) or {}
        if str(res.get("status")) == "cancelled":
            return "cancelled", res.get("paid_count")
    except Exception as e:
        err = e
    try:
        sub = rzp("GET", f"/v1/subscriptions/{sid}") or {}
    except Exception:
        raise RuntimeError("cancel_unverified")
    st = str(sub.get("status"))
    if st in ("cancelled", "expired"):
        return "cancelled", sub.get("paid_count")
    if st == "completed":
        return "completed", sub.get("paid_count")
    if err is None:
        return "pending", sub.get("paid_count")          # accepted but Razorpay does not show 'cancelled' yet: never reported as cancelled
    raise RuntimeError("cancel_failed")


def store_autopay(db, store):
    """AutoPay state of ONE store for the Admin Dashboard: matched on the store id AND the store's owning merchant, so another merchant's
    mandate can never show here. 'Active' = a live mandate whose first payment has been recorded; everything else (none, cancelled,
    completed, halted, never paid) is 'Inactive'. Read-only."""
    sid, owner = str(store.get("_id")), store.get("merchant_id") or ""
    md = db.autopay_mandates.find_one({"store_id": sid, "merchant_id": owner, "status": {"$ne": "abandoned"}}, sort=[("created_at", -1)]) if owner else None
    if not md or md.get("kind", KIND) != KIND:
        return {"status": "inactive", "can_cancel": False, "cancel_pending": False}
    active = md.get("status") in LIVE_STATES and int(md.get("paid_count", 0) or 0) >= 1
    return {"status": "active" if active else "inactive", "can_cancel": active, "cancel_pending": bool(active and md.get("cancel_pending_at"))}
