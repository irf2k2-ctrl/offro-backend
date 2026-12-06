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
"""
import base64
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


def get_or_create_plan(db, rzp, plan: str, paise: int) -> str:
    """The Razorpay Plan id for (plan, amount); created once and cached, so an admin price change simply creates a new Plan."""
    key = f"{plan}:{paise}"
    hit = db.razorpay_plans.find_one({"key": key})
    if hit and hit.get("razorpay_plan_id"):
        return hit["razorpay_plan_id"]
    period, interval, _count = PLAN_CYCLES[plan]
    res = rzp("POST", "/v1/plans", {"period": period, "interval": interval,
                                    "item": {"name": f"OffrO store subscription - {plan}", "amount": paise, "currency": "INR"},
                                    "notes": {"offro_plan": plan}})
    pid = (res or {}).get("id")
    if not pid:
        raise RuntimeError("razorpay_plan_failed")
    db.razorpay_plans.update_one({"key": key}, {"$setOnInsert": {"key": key, "razorpay_plan_id": pid, "plan": plan, "amount_paise": paise,
                                                                 "created_at": datetime.utcnow()}}, upsert=True)
    return (db.razorpay_plans.find_one({"key": key}) or {}).get("razorpay_plan_id") or pid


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


# ── charges ──────────────────────────────────────────────────────────────────
def _activate_first(db, mandate, row, payment_id, log_tx):
    """First paid cycle: SAME business rule as Pay Once - the store goes to 'waiting_approval' for the admin."""
    store_oid = ObjectId(str(mandate["store_id"]))
    store = db.stores.find_one({"_id": store_oid}) or {}
    db.stores.update_one({"_id": store_oid}, {"$set": {"status": "waiting_approval", "subscription_plan": row["plan"],
                                                       "subscription_start": row["from_date"], "subscription_end": row["end_date"],
                                                       "razorpay_payment_id": payment_id}})
    invoice_no = f"LS-{datetime.utcnow().strftime('%Y%m%d')}-{str(row['_id'])[-6:].upper()}"
    db.subscriptions.update_one({"_id": row["_id"]}, {"$set": {"invoice_no": invoice_no}})
    _invoice(db, row, mandate, payment_id, invoice_no, store.get("store_name", ""), row["from_date"], row["end_date"])
    log_tx(mandate["merchant_id"], "subscription", f"Subscribed '{store.get('store_name','')}' - {row['plan']} (AutoPay)", amount=row["total"],
           meta={"store_id": mandate["store_id"], "plan": row["plan"], "invoice": invoice_no, "autopay": True})
    return invoice_no


def _invoice(db, row, mandate, payment_id, invoice_no, store_name, from_date, end_date):
    if db.invoices.find_one({"razorpay_payment_id": payment_id}):
        return
    acct = db.accounts.find_one({"merchant_id": str(mandate["merchant_id"])}) or {}
    db.invoices.insert_one({
        "invoice_no": invoice_no, "merchant_id": mandate["merchant_id"], "merchant_name": acct.get("name"), "merchant_phone": acct.get("phone"),
        "store_id": mandate["store_id"], "store_name": store_name, "plan": row["plan"], "base_price": row["price"],
        "original_amount": row["price"], "discount_code": "", "discount_type": None, "discount_scope": None, "discount_value": 0,
        "discount_amount": 0, "final_amount": row["price"], "gst": row["gst"], "total": row["total"], "from_date": from_date, "end_date": end_date,
        "razorpay_payment_id": payment_id, "pay_mode": "autopay", "created_at": datetime.utcnow(),
        "currency_code": "INR", "currency_symbol": "₹", "tax_label": "GST"})


def apply_charge(db, mandate: dict, payment_id: str, amount_paise: int, log_tx, source: str) -> str:
    """Record ONE successful Razorpay charge exactly once. -> 'activated' | 'renewed' | 'duplicate' | 'amount_mismatch'."""
    if not payment_id:
        return "ignored"
    if db.subscriptions.find_one({"razorpay_payment_id": payment_id}):
        return "duplicate"
    if amount_paise is not None and int(amount_paise) != int(mandate["amount_paise"]):
        print(f"[AUTOPAY] amount mismatch for {mandate.get('razorpay_subscription_id')}: not applied")
        return "amount_mismatch"
    row = db.subscriptions.find_one({"_id": mandate["subscription_row_id"]})
    result = None
    if row and row.get("status") == "pending":
        claimed = db.subscriptions.update_one({"_id": row["_id"], "status": "pending"},
                                              {"$set": {"status": "paid", "razorpay_payment_id": payment_id, "paid_at": datetime.utcnow(),
                                                        "paid_via": source}})
        if claimed.modified_count != 1:
            return "duplicate"
        result = "activated"
        _activate_first(db, mandate, {**row, "status": "paid"}, payment_id, log_tx)
    else:
        store_oid = ObjectId(str(mandate["store_id"]))
        store = db.stores.find_one({"_id": store_oid}) or {}
        from services import store_status as _ss
        prev_end = _ss.store_effective_end(db, store) if store else None
        today = _today_ist()
        start = prev_end if (prev_end is not None and prev_end >= today) else today
        end = start + timedelta(days=PLAN_DAYS[mandate["plan"]])
        doc = {"store_id": str(mandate["store_id"]), "merchant_id": mandate["merchant_id"], "plan": mandate["plan"], "from_date": start,
               "end_date": end, "price": mandate["price"], "gst": mandate["gst"], "gst_percent": mandate["gst_percent"],
               "total": mandate["total"], "final_amount": mandate["price"], "original_amount": mandate["price"], "discount_code": "",
               "discount_amount": 0, "status": "paid", "pay_mode": "autopay", "renewal": True, "razorpay_order_id": None,
               "razorpay_subscription_id": mandate["razorpay_subscription_id"], "razorpay_payment_id": payment_id,
               "paid_at": datetime.utcnow(), "paid_via": source, "created_at": datetime.utcnow(),
               "currency_code": "INR", "currency_symbol": "₹", "tax_label": "GST"}
        up = db.subscriptions.update_one({"razorpay_payment_id": payment_id}, {"$setOnInsert": doc}, upsert=True)
        if up.upserted_id is None:
            return "duplicate"
        new = db.subscriptions.find_one({"_id": up.upserted_id})
        invoice_no = f"LS-{datetime.utcnow().strftime('%Y%m%d')}-{str(new['_id'])[-6:].upper()}"
        db.subscriptions.update_one({"_id": new["_id"]}, {"$set": {"invoice_no": invoice_no}})
        _invoice(db, new, mandate, payment_id, invoice_no, store.get("store_name", ""), start, end)
        cur = _ss.parse_dt(store.get("subscription_end"))
        if cur is None or end > cur:        # only the end date / plan move forward; the store's status is NOT changed by a renewal
            db.stores.update_one({"_id": store_oid}, {"$set": {"subscription_end": end, "subscription_plan": mandate["plan"]}})
        log_tx(mandate["merchant_id"], "subscription", f"AutoPay renewal '{store.get('store_name','')}' - {mandate['plan']}", amount=mandate["total"],
               meta={"store_id": mandate["store_id"], "plan": mandate["plan"], "invoice": invoice_no, "autopay": True})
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
        out = apply_charge(db, mandate, pay.get("id"), pay.get("amount"), log_tx, "webhook")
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
