"""Razorpay UPI AutoPay for merchant store subscriptions (India / INR only) - see services/autopay.py for the whole flow.

  GET  /merchant/autopay/eligibility          is AutoPay offered to this merchant?
  POST /merchant/autopay/subscribe            create the Razorpay subscription + pending OffrO records (no discount codes)
  POST /merchant/autopay/verify               checkout confirmation: signature + server-side fetch from Razorpay
  POST /merchant/autopay/cancel               cancel the mandate (Razorpay + OffrO)
  GET  /merchant/autopay/status               current mandate + any failure / cancellation notice for a store
  POST /webhooks/razorpay                     signed, idempotent Razorpay webhook (the authority for recurring charges)
Pay Once (/merchant/subscribe, /merchant/subscribe/verify) is not touched."""
import json
from datetime import datetime, timedelta

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from database import db
from routers.merchant_app import get_merchant, _mid, _log_tx, _razorpay_request, RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET
import routers.merchant_app as _MA
from services import autopay as AP
from services import country_context as _cc

merchant_router = APIRouter(prefix="/merchant", tags=["Merchant AutoPay"])
# request keys that identify a NON-store payment; AutoPay refuses them outright
_NON_STORE_KEYS = ("banner_id", "banner_order_id", "product_id", "product_order_id", "booking_id", "appointment_id", "service_id",
                   "daily_service_id", "order_id", "meal_plan_id", "customer_id", "user_id")
webhook_router = APIRouter(tags=["Razorpay Webhook"])


def _keys():
    # read at call time: tests (and a key rotation) patch routers.merchant_app
    return _MA.RAZORPAY_KEY_ID, _MA.RAZORPAY_KEY_SECRET


def _rzp(method, path, body=None):
    kid, ksec = _keys()
    if not (kid and ksec):
        raise HTTPException(503, "Payment gateway is not configured.")
    return _MA._razorpay_request(method, path, auth=(kid, ksec), json_data=body).json()


def _india_inr(m) -> bool:
    try:
        return _cc.resolve(m) is None
    except HTTPException:            # another country whose pricing is not usable: certainly not India / INR
        return False


AP_CONFIRMING = "We are confirming your payment. Your subscription will update shortly."


def _alog(kind: str, **fields) -> None:
    """One structured JSON line per AutoPay verify / webhook decision (Railway shows only access logs, not why FastAPI refused).
    SAFE BY CONSTRUCTION: callers pass reason codes, status words, key NAMES, lengths and masked / shortened ids only - never a secret,
    signature value, request body, phone, name or other customer data."""
    try:
        print(f"[AUTOPAY_{kind}] " + json.dumps(fields, default=str, sort_keys=True), flush=True)
    except Exception:
        pass


def _tail(v, n=6):
    return str(v)[-n:] if v else None


def _mask_pay(v):
    if not isinstance(v, str) or not v:
        return None
    return v if len(v) <= 12 else f"{v[:8]}...{v[-4:]}"


def _first_invoice_no(md):
    """Invoice number of the FIRST (activation) payment once the server has recorded it, else ''."""
    row = db.subscriptions.find_one({"_id": md.get("subscription_row_id")}) or {}
    return row.get("invoice_no", "") if row.get("status") == "paid" else ""


def _public_mandate(md):
    if not md:
        return None
    n = md.get("notice")
    return {"razorpay_subscription_id": md.get("razorpay_subscription_id"), "status": md.get("status"), "plan": md.get("plan"),
            "amount": md.get("total"), "paid_count": md.get("paid_count", 0), "activated": int(md.get("paid_count", 0) or 0) >= 1, "invoice_no": _first_invoice_no(md),
            "store_id": md.get("store_id"),
            "next_charge_at": md.get("next_charge_at"),
            "notice": ({"kind": n.get("kind"), "title": n.get("title"), "message": n.get("message")} if n else None)}


@merchant_router.get("/autopay/eligibility")
def autopay_eligibility(m=Depends(get_merchant)):
    kid, ksec = _keys()
    if not _india_inr(m):
        return {"available": False, "reason": "country"}
    if not (kid and ksec) or not AP.enabled():
        return {"available": False, "reason": "not_configured"}
    return {"available": True, "max_amount": AP.MAX_UPI_AUTOPAY_PAISE / 100, "plans": list(AP.PLAN_CYCLES)}


def _log_subscribe_failure(e, stage, plan, kid, cached):
    """Why AutoPay could not start (the app only ever sees one generic 502). Logs the failing stage, exception class, Razorpay's HTTP status and
    its public error code / description (e.g. 'The id provided does not exist'), the key MODE (live/test - never the key itself) and whether a
    cached Plan id was used. Never a key, secret, header, request body or customer data."""
    resp = getattr(e, "response", None)
    code = desc = None
    try:
        err = (resp.json() or {}).get("error") or {}
        code, desc = str(err.get("code"))[:40], str(err.get("description"))[:200]
    except Exception:
        pass
    _alog("SUBSCRIBE", outcome="failed", stage=stage, plan=plan, exc=type(e).__name__, http=getattr(resp, "status_code", None),
          rzp_code=code, rzp_description=desc, key_mode=("live" if str(kid).startswith("rzp_live_") else "test" if str(kid).startswith("rzp_test_") else "unknown"),
          plan_cached=bool(cached), plan_id_tail=_tail((cached or {}).get("razorpay_plan_id"), 6))


@merchant_router.post("/autopay/subscribe")
def autopay_subscribe(data: dict, m=Depends(get_merchant)):
    if not _india_inr(m):
        raise HTTPException(400, "AutoPay is available for India (INR) only.")
    kid, ksec = _keys()
    if not (kid and ksec) or not AP.enabled():
        raise HTTPException(503, "AutoPay is not available right now. You can still pay once.")
    # AutoPay pays for ONE thing only: a Store subscription. Anything else (banner, product, booking, appointment, daily service,
    # customer meal plan) is refused here, whatever else the request contains.
    kind = data.get("kind", AP.KIND)
    if kind != AP.KIND or any(k in data for k in _NON_STORE_KEYS):
        raise HTTPException(400, "AutoPay is available for Store subscriptions only.")
    if str(data.get("discount_code") or "").strip():
        raise HTTPException(400, "Discount codes cannot be used with AutoPay. Use Pay Once to apply a discount code.")
    store_id, plan, from_date_str = data.get("store_id"), data.get("plan"), data.get("from_date")
    if not all(isinstance(v, str) and v for v in (store_id, plan, from_date_str)):
        raise HTTPException(400, "store_id, plan, from_date required")
    mid = _mid(m)
    try:
        store = db.stores.find_one({"_id": ObjectId(store_id), "merchant_id": mid})
    except Exception:
        store = None
    if not store:
        raise HTTPException(404, "Store not found")
    try:
        q = AP.quote(db, plan)
    except ValueError:
        raise HTTPException(400, "Invalid plan")
    if q["paise"] <= 0 or q["paise"] > AP.MAX_UPI_AUTOPAY_PAISE:
        raise HTTPException(400, "AutoPay is not available for this plan amount. Use Pay Once.")
    try:
        from_date = datetime.strptime(from_date_str, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(400, "Invalid from_date")

    # one live mandate per store: a second AutoPay (double tap, two devices) is refused, never charged twice
    live = db.autopay_mandates.find_one({"store_id": store_id, "merchant_id": mid, "status": {"$in": list(AP.LIVE_STATES)}})
    if live:
        raise HTTPException(409, {"code": "autopay_exists", "message": "AutoPay is already set up for this store. Cancel it first to change the plan."})
    stale = db.autopay_mandates.find_one({"store_id": store_id, "merchant_id": mid, "status": "created"})
    if stale and stale.get("plan") == plan and stale.get("amount_paise") == q["paise"]:
        # an unfinished attempt for the same plan: reuse it (no second Razorpay subscription / pending row)
        return _response(stale, q, m, store, kid)
    if stale:
        db.autopay_mandates.update_one({"_id": stale["_id"]}, {"$set": {"status": "abandoned", "updated_at": datetime.utcnow()}})
        db.subscriptions.update_one({"_id": stale.get("subscription_row_id"), "status": "pending"}, {"$set": {"status": "cancelled"}})
        try:
            _rzp("POST", f"/v1/subscriptions/{stale['razorpay_subscription_id']}/cancel", {"cancel_at_cycle_end": 0})
        except Exception:
            pass

    stage = "plan"
    try:
        plan_id = AP.get_or_create_plan(db, _rzp, plan, q["paise"])
        stage = "subscription"
        _period, _interval, count = AP.PLAN_CYCLES[plan]
        rs = _rzp("POST", "/v1/subscriptions", {"plan_id": plan_id, "total_count": count, "quantity": 1, "customer_notify": 1,
                                                  "notes": {"offro_merchant_id": str(mid), "offro_store_id": store_id, "offro_plan": plan,
                                                             "offro_kind": AP.KIND}})
    except HTTPException:
        raise
    except Exception as e:
        _log_subscribe_failure(e, stage, plan, kid, db.razorpay_plans.find_one({"key": f"{plan}:{q['paise']}"}))
        raise HTTPException(502, "Could not start AutoPay right now. Please try again or use Pay Once.")
    rsid = rs.get("id")
    if not rsid:
        raise HTTPException(502, "Could not start AutoPay right now. Please try again or use Pay Once.")

    end_date = from_date + timedelta(days=AP.PLAN_DAYS[plan])
    row = db.subscriptions.insert_one({
        "store_id": store_id, "merchant_id": mid, "plan": plan, "from_date": from_date, "end_date": end_date, "price": q["price"],
        "gst": q["gst"], "gst_percent": q["gst_percent"], "total": q["total"], "razorpay_order_id": None, "razorpay_subscription_id": rsid,
        "status": "pending", "pay_mode": "autopay", "discount_code": "", "discount_type": None, "discount_scope": None, "discount_value": 0,
        "discount_amount": 0, "original_amount": q["price"], "final_amount": q["price"], "created_at": datetime.utcnow(),
        "currency_code": "INR", "currency_symbol": "₹", "tax_label": "GST"})
    md = {"kind": AP.KIND, "razorpay_subscription_id": rsid, "razorpay_plan_id": plan_id, "merchant_id": mid, "store_id": store_id, "plan": plan,
          "amount_paise": q["paise"], "price": q["price"], "gst": q["gst"], "gst_percent": q["gst_percent"], "total": q["total"],
          "subscription_row_id": row.inserted_id, "status": "created", "paid_count": 0, "cancel_requested": False, "notice": None,
          "created_at": datetime.utcnow(), "updated_at": datetime.utcnow()}
    md["_id"] = db.autopay_mandates.insert_one(md).inserted_id
    return _response(md, q, m, store, kid)


def _response(md, q, m, store, kid):
    return {"ok": True, "razorpay_key": kid, "razorpay_subscription_id": md["razorpay_subscription_id"], "amount": md["amount_paise"],
            "amount_display": md["total"], "plan": md["plan"], "plan_label": q["label"], "store_name": store.get("store_name"),
            "merchant_phone": m.get("phone"), "merchant_name": m.get("name"), "currency_code": "INR"}


@merchant_router.post("/autopay/verify")
def autopay_verify(data: dict, m=Depends(get_merchant)):
    """Checkout confirmation. The app sends the Razorpay payment id (and the signature when the plugin returns one). NOTHING the client
    sends decides the outcome: the subscription comes from OUR mandate for this merchant + store, and the payment is checked against
    Razorpay's own subscription / payment / invoice records (services.autopay.verify_with_razorpay). The signature is supporting evidence only.
    Every exit writes one [AUTOPAY_VERIFY] JSON line (reason code + non-sensitive ids). 400 can only come from: missing_payment_id /
    missing_store_id (generic text "Missing payment fields") or a rejected verification (code autopay_not_verified, reason in the log)."""
    pid, store_id = data.get("razorpay_payment_id"), data.get("store_id")
    ctx = {"keys": sorted(str(k)[:30] for k in list(data.keys())[:15]), "store": _tail(store_id), "pay": _mask_pay(pid),
           "pay_len": len(pid) if isinstance(pid, str) else None, "pay_type": type(pid).__name__}

    def log(outcome, reason, http, **more):
        _alog("VERIFY", outcome=outcome, reason=reason, http=http, **ctx, **more)

    pid_ok, store_ok = isinstance(pid, str) and bool(pid), isinstance(store_id, str) and bool(store_id)
    if not store_ok:
        log("rejected", "missing_store_id", 400)
        raise HTTPException(400, "Missing payment fields")
    mid = _mid(m)
    ctx["merchant"] = _tail(mid, 4)
    md = db.autopay_mandates.find_one({"store_id": store_id, "merchant_id": mid, "status": {"$in": ["created", "authenticated", "active", "pending"]}},
                                      sort=[("created_at", -1)])
    if not md or md.get("kind", AP.KIND) != AP.KIND:
        log("rejected", "no_live_mandate_for_store", 404)
        raise HTTPException(404, "AutoPay record not found")
    rsid = md["razorpay_subscription_id"]
    ctx.update(sub=rsid, mandate=md.get("status"), paid_count=md.get("paid_count", 0))
    if not pid_ok:
        # The Razorpay SDK can deliver a checkout result WITHOUT a payment id (seen on the error-screen -> captured path). Nothing the client
        # sent is used: answer purely from OUR records (the signed webhook / a Razorpay re-check), exactly like GET /autopay/status.
        if not AP.rate_ok(db, md):
            log("rejected", "rate_limited", 429)
            raise HTTPException(429, "Too many attempts. Please wait a few minutes and try again.")
        AP.reconcile(db, _rzp, md, _log_tx)
        md = db.autopay_mandates.find_one({"_id": md["_id"]}) or md
        info = _public_mandate(md)
        if info["activated"]:
            log("confirmed", "payment_id_absent_recorded_by_server", 200, paid_via=(db.subscriptions.find_one({"_id": md.get("subscription_row_id")}) or {}).get("paid_via"))
            return {"message": "Payment verified! Store pending admin approval.", "invoice_no": info["invoice_no"], "store_status": "waiting_approval",
                    "confirmed": True, "autopay_status": md.get("status")}
        log("pending", "payment_id_absent_not_recorded_yet", 202)
        return JSONResponse(status_code=202, content={"confirmed": False, "message": AP_CONFIRMING})
    # supporting evidence (never required, never decisive)
    sig, hint = data.get("razorpay_signature"), data.get("razorpay_subscription_id")
    _kid, ksec = _keys()
    if isinstance(sig, str) and sig and ksec:
        evidence = "valid" if AP.verify_checkout_signature(pid, rsid, sig, ksec) else "invalid"
    else:
        evidence = "missing"
    ctx["sig"] = evidence
    ctx["hint_differs"] = bool(isinstance(hint, str) and hint and hint != rsid)
    db.autopay_mandates.update_one({"_id": md["_id"]}, {"$set": {"last_verify": {"signature": evidence, "at": datetime.utcnow()}}})

    used = db.subscriptions.find_one({"razorpay_payment_id": pid})
    if used:
        if used.get("razorpay_subscription_id") == rsid and used.get("merchant_id") == mid:
            log("confirmed", "already_recorded", 200, paid_via=used.get("paid_via"))      # webhook (or an earlier call) recorded it first
            return {"message": "Payment already verified.", "invoice_no": used.get("invoice_no", ""), "store_status": "waiting_approval", "confirmed": True,
                    "autopay_status": md.get("status")}
        log("rejected", "payment_id_used_elsewhere", 409)
        raise HTTPException(409, "This payment has already been used.")      # a Pay Once / other-subscription / other-merchant payment id
    if not AP.rate_ok(db, md):
        log("rejected", "rate_limited", 429)
        raise HTTPException(429, "Too many attempts. Please wait a few minutes and try again.")
    row = db.subscriptions.find_one({"_id": md["subscription_row_id"]}) or {}
    ctx["row"] = row.get("status")
    if row.get("status") != "pending":      # the first payment is already recorded; later charges are renewals and come from the signed webhook only
        log("pending", "first_payment_already_recorded", 202, paid_via=row.get("paid_via"))
        return JSONResponse(status_code=202, content={"confirmed": False, "message": AP_CONFIRMING})
    try:
        v = AP.verify_with_razorpay(_rzp, md, pid)
    except HTTPException:
        raise
    except Exception:
        v = {"state": "pending", "reason": "error", "invoice_id": None, "amount": None}
    if v["state"] == "rejected":
        log("rejected", v["reason"], 400)
        raise HTTPException(400, {"code": "autopay_not_verified", "message": "This payment could not be verified for this store's AutoPay."})
    if v["state"] == "pending":
        log("pending", v["reason"], 202)
        return JSONResponse(status_code=202, content={"confirmed": False, "message": AP_CONFIRMING})
    out = AP.apply_charge(db, md, pid, v["amount"], _log_tx, "client_verified", v["invoice_id"])
    if out == "amount_mismatch":
        log("rejected", "amount_mismatch_on_apply", 409)
        raise HTTPException(409, "Payment amount does not match this subscription. Please contact support.")
    AP._set_status(db, db.autopay_mandates.find_one({"_id": md["_id"]}), "authenticated")
    cur = db.subscriptions.find_one({"razorpay_payment_id": pid}) or {}
    log("confirmed", "verified_with_razorpay" if out in ("activated", "renewed") else "already_recorded", 200, applied=out, invoice=v.get("invoice_id"))
    now_md = db.autopay_mandates.find_one({"_id": md["_id"]}) or md
    return {"message": "Payment verified! Store pending admin approval.", "invoice_no": cur.get("invoice_no", ""),
            "store_status": "waiting_approval", "confirmed": True, "autopay_status": now_md.get("status")}


@merchant_router.post("/autopay/cancel")
def autopay_cancel(data: dict, m=Depends(get_merchant)):
    """Cancel the merchant's OWN AutoPay mandate for one store. Stops FUTURE automatic payments only: the captured payment, the invoice, the
    paid subscription period and the store's status are never touched. 'cancelled' is reported only after Razorpay's own record says so.
    Idempotent (already cancelled -> 200) and single-flight (a second simultaneous request gets 409, never a second Razorpay call)."""
    store_id = data.get("store_id")
    if not isinstance(store_id, str) or not store_id:
        raise HTTPException(400, "store_id required")
    mid = _mid(m)
    md = db.autopay_mandates.find_one({"store_id": store_id, "merchant_id": mid, "status": {"$ne": "abandoned"}}, sort=[("created_at", -1)])
    if not md or md.get("kind", AP.KIND) != AP.KIND:
        raise HTTPException(404, "No AutoPay found for this store.")
    if md.get("status") == "cancelled":
        _alog("CANCEL", outcome="already_cancelled", http=200, store=_tail(store_id), sub=md.get("razorpay_subscription_id"))
        return {"ok": True, "status": "cancelled", "already_cancelled": True,
                "message": "AutoPay is already cancelled. Your current subscription stays active until its end date."}
    if md.get("status") == "completed":
        raise HTTPException(409, "This AutoPay has already completed all its payments.")
    now = datetime.utcnow()
    claim = db.autopay_mandates.update_one(
        {"_id": md["_id"], "status": {"$in": list(AP.LIVE_STATES) + ["created", "halted"]},
         "$or": [{"cancel_lock": {"$exists": False}}, {"cancel_lock": None}, {"cancel_lock": {"$lt": now - timedelta(seconds=60)}}]},
        {"$set": {"cancel_lock": now}})
    if claim.modified_count != 1:
        cur = db.autopay_mandates.find_one({"_id": md["_id"]}) or {}
        if cur.get("status") == "cancelled":
            return {"ok": True, "status": "cancelled", "already_cancelled": True, "message": "AutoPay is already cancelled."}
        _alog("CANCEL", outcome="rejected", reason="cancel_in_progress", http=409, store=_tail(store_id), sub=md.get("razorpay_subscription_id"))
        raise HTTPException(409, {"code": "cancel_in_progress", "message": "A cancellation is already in progress. Please wait a moment."})
    try:
        state, paid_count = AP.cancel_at_razorpay(_rzp, md["razorpay_subscription_id"])
    except HTTPException:
        db.autopay_mandates.update_one({"_id": md["_id"]}, {"$unset": {"cancel_lock": ""}})
        raise
    except Exception as e:
        db.autopay_mandates.update_one({"_id": md["_id"]}, {"$unset": {"cancel_lock": ""}})
        _alog("CANCEL", outcome="failed", reason=str(e)[:40], http=502, store=_tail(store_id), sub=md.get("razorpay_subscription_id"))
        raise HTTPException(502, "Could not cancel AutoPay right now. Your AutoPay is still active - please try again.")
    if state != "cancelled":
        db.autopay_mandates.update_one({"_id": md["_id"]}, {"$unset": {"cancel_lock": ""}, "$set": {"cancel_pending_at": now}})
        _alog("CANCEL", outcome=state, http=202 if state == "pending" else 409, store=_tail(store_id), sub=md.get("razorpay_subscription_id"))
        if state == "completed":
            raise HTTPException(409, "This AutoPay has already completed all its payments.")
        return JSONResponse(status_code=202, content={"ok": True, "status": "cancelling",
                                                      "message": "Your cancellation request was received but is not confirmed yet. We will update the status shortly."})
    db.autopay_mandates.update_one({"_id": md["_id"]}, {"$set": {"status": "cancelled", "cancel_requested": True, "notice": None,
                                                                   "cancelled_at": datetime.utcnow(), "updated_at": datetime.utcnow()},
                                                         "$unset": {"cancel_lock": "", "cancel_pending_at": ""}})
    # Only a first payment that Razorpay has NOT charged yet is dropped. If money was already captured (paid_count >= 1) the pending row is left
    # alone so the signed webhook can still record it: cancelling the mandate must never lose a paid purchase.
    if int(paid_count or 0) == 0 and int(md.get("paid_count", 0) or 0) == 0:
        db.subscriptions.update_one({"_id": md["subscription_row_id"], "status": "pending"}, {"$set": {"status": "cancelled"}})
    _log_tx(mid, "subscription", f"AutoPay cancelled - {md.get('plan')}", amount=0, meta={"store_id": store_id, "autopay": True})
    _alog("CANCEL", outcome="cancelled", http=200, store=_tail(store_id), sub=md.get("razorpay_subscription_id"))
    return {"ok": True, "status": "cancelled",
            "message": "AutoPay cancelled. Your current subscription stays active until its end date."}


@merchant_router.get("/autopay/status")
def autopay_status(store_id: str, m=Depends(get_merchant)):
    mid = _mid(m)
    md = db.autopay_mandates.find_one({"store_id": store_id, "merchant_id": mid, "status": {"$ne": "abandoned"}}, sort=[("created_at", -1)])
    if md and md.get("kind", AP.KIND) == AP.KIND and md.get("status") in ("created", "authenticated"):
        AP.reconcile(db, _rzp, md, _log_tx)               # recovers a missed webhook; verified with the same Razorpay checks, never raises
        md = db.autopay_mandates.find_one({"_id": md["_id"]}) or md
    return {"autopay": _public_mandate(md)}


@webhook_router.post("/webhooks/razorpay")
async def razorpay_webhook(request: Request):
    raw = await request.body()
    secret = AP.webhook_secret()
    if not secret:
        _alog("WEBHOOK", outcome="rejected", reason="secret_not_configured", http=503)
        return JSONResponse(status_code=503, content={"detail": "webhook not configured"})
    if len(raw) > 1_000_000 or not AP.verify_webhook_signature(raw, request.headers.get("x-razorpay-signature", ""), secret):
        _alog("WEBHOOK", outcome="rejected", reason="bad_signature", http=400, body_len=len(raw))
        return JSONResponse(status_code=400, content={"detail": "invalid signature"})
    try:
        payload = json.loads(raw)
    except Exception:
        _alog("WEBHOOK", outcome="rejected", reason="invalid_body", http=400)
        return JSONResponse(status_code=400, content={"detail": "invalid body"})
    event = str(payload.get("event") or "")
    event_id = request.headers.get("x-razorpay-event-id", "").strip()
    if not event_id:        # Razorpay always sends it; a body-derived id keeps retries of the same payload idempotent otherwise
        import hashlib
        event_id = "body:" + hashlib.sha256(raw).hexdigest()
    wsub = ((((payload.get("payload") or {}).get("subscription") or {}).get("entity")) or {}).get("id")
    wpay = ((((payload.get("payload") or {}).get("payment") or {}).get("entity")) or {}).get("id")
    wctx = {"event": event, "eid": event_id[:40], "sub": wsub, "pay": _mask_pay(wpay)}
    if not AP.claim_event(db, event_id, event):
        _alog("WEBHOOK", outcome="duplicate_event", http=200, **wctx)
        return {"ok": True, "duplicate": True}
    try:
        outcome = AP.handle_event(db, payload, _log_tx)
    except Exception as e:
        AP.finish_event(db, event_id, "", error=f"{type(e).__name__}: {e}")
        _alog("WEBHOOK", outcome="error", reason=type(e).__name__, http=500, **wctx)
        return JSONResponse(status_code=500, content={"detail": "processing error"})     # non-2xx: Razorpay retries
    AP.finish_event(db, event_id, outcome)
    _alog("WEBHOOK", outcome=outcome, http=200, **wctx)        # e.g. activated / renewed / duplicate / amount_mismatch / authenticated
    return {"ok": True, "outcome": outcome}
