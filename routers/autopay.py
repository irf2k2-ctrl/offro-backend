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


def _public_mandate(md):
    if not md:
        return None
    n = md.get("notice")
    return {"razorpay_subscription_id": md.get("razorpay_subscription_id"), "status": md.get("status"), "plan": md.get("plan"),
            "amount": md.get("total"), "paid_count": md.get("paid_count", 0), "store_id": md.get("store_id"),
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


@merchant_router.post("/autopay/subscribe")
def autopay_subscribe(data: dict, m=Depends(get_merchant)):
    if not _india_inr(m):
        raise HTTPException(400, "AutoPay is available for India (INR) only.")
    kid, ksec = _keys()
    if not (kid and ksec) or not AP.enabled():
        raise HTTPException(503, "AutoPay is not available right now. You can still pay once.")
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

    try:
        plan_id = AP.get_or_create_plan(db, _rzp, plan, q["paise"])
        _period, _interval, count = AP.PLAN_CYCLES[plan]
        rs = _rzp("POST", "/v1/subscriptions", {"plan_id": plan_id, "total_count": count, "quantity": 1, "customer_notify": 1,
                                                  "notes": {"offro_merchant_id": str(mid), "offro_store_id": store_id, "offro_plan": plan}})
    except HTTPException:
        raise
    except Exception:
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
    md = {"razorpay_subscription_id": rsid, "razorpay_plan_id": plan_id, "merchant_id": mid, "store_id": store_id, "plan": plan,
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
    pid, rsid, sig, store_id = (data.get("razorpay_payment_id"), data.get("razorpay_subscription_id"),
                                data.get("razorpay_signature"), data.get("store_id"))
    if not all(isinstance(v, str) and v for v in (pid, rsid, sig, store_id)):
        raise HTTPException(400, "Missing payment fields")
    _kid, ksec = _keys()
    if not ksec:
        raise HTTPException(503, "Payment verification unavailable")
    if not AP.verify_checkout_signature(pid, rsid, sig, ksec):
        raise HTTPException(400, "Payment signature mismatch")
    mid = _mid(m)
    md = db.autopay_mandates.find_one({"razorpay_subscription_id": rsid, "merchant_id": mid})
    if not md or str(md.get("store_id")) != store_id:
        raise HTTPException(404, "AutoPay record not found")
    row = db.subscriptions.find_one({"_id": md["subscription_row_id"]}) or {}
    if row.get("status") == "paid" or db.subscriptions.find_one({"razorpay_payment_id": pid}):
        return {"message": "Payment already verified.", "invoice_no": row.get("invoice_no", ""), "store_status": "waiting_approval", "confirmed": True}
    # A valid signature alone is not enough: Razorpay itself must say this payment was captured and the subscription is live.
    try:
        pay = _rzp("GET", f"/v1/payments/{pid}")
        rsub = _rzp("GET", f"/v1/subscriptions/{rsid}")
    except Exception:
        return JSONResponse(status_code=202, content={"confirmed": False, "message": "We are confirming your payment. Your subscription will update shortly."})
    if str(pay.get("status")) != "captured" or str(rsub.get("status")) not in ("authenticated", "active") or rsub.get("plan_id") != md.get("razorpay_plan_id"):
        return JSONResponse(status_code=202, content={"confirmed": False, "message": "We are confirming your payment. Your subscription will update shortly."})
    if str(pay.get("currency", "INR")).upper() != "INR":
        raise HTTPException(400, "Unexpected payment currency")
    out = AP.apply_charge(db, md, pid, pay.get("amount"), _log_tx, "client_verified")
    if out == "amount_mismatch":
        raise HTTPException(409, "Payment amount does not match this subscription. Please contact support.")
    AP._set_status(db, db.autopay_mandates.find_one({"_id": md["_id"]}), "active" if rsub.get("status") == "active" else "authenticated")
    cur = db.subscriptions.find_one({"_id": md["subscription_row_id"]}) or {}
    return {"message": "Payment verified! Store pending admin approval.", "invoice_no": cur.get("invoice_no", ""),
            "store_status": "waiting_approval", "confirmed": True}


@merchant_router.post("/autopay/cancel")
def autopay_cancel(data: dict, m=Depends(get_merchant)):
    store_id = data.get("store_id")
    if not isinstance(store_id, str) or not store_id:
        raise HTTPException(400, "store_id required")
    mid = _mid(m)
    md = db.autopay_mandates.find_one({"store_id": store_id, "merchant_id": mid, "status": {"$in": list(AP.LIVE_STATES) + ["created", "halted"]}})
    if not md:
        raise HTTPException(404, "No active AutoPay found for this store.")
    try:
        _rzp("POST", f"/v1/subscriptions/{md['razorpay_subscription_id']}/cancel", {"cancel_at_cycle_end": 0})
    except HTTPException:
        raise
    except Exception as e:
        # Razorpay answers 400 when it is already cancelled/completed; anything else leaves the mandate untouched so the merchant can retry
        if "400" not in str(e):
            raise HTTPException(502, "Could not cancel AutoPay right now. Please try again.")
    db.autopay_mandates.update_one({"_id": md["_id"]}, {"$set": {"status": "cancelled", "cancel_requested": True, "notice": None,
                                                                   "cancelled_at": datetime.utcnow(), "updated_at": datetime.utcnow()}})
    db.subscriptions.update_one({"_id": md["subscription_row_id"], "status": "pending"}, {"$set": {"status": "cancelled"}})
    _log_tx(mid, "subscription", f"AutoPay cancelled - {md.get('plan')}", amount=0, meta={"store_id": store_id, "autopay": True})
    return {"ok": True, "status": "cancelled", "message": "AutoPay cancelled. Your current subscription stays active until its end date."}


@merchant_router.get("/autopay/status")
def autopay_status(store_id: str, m=Depends(get_merchant)):
    mid = _mid(m)
    md = db.autopay_mandates.find_one({"store_id": store_id, "merchant_id": mid, "status": {"$ne": "abandoned"}}, sort=[("created_at", -1)])
    return {"autopay": _public_mandate(md)}


@webhook_router.post("/webhooks/razorpay")
async def razorpay_webhook(request: Request):
    raw = await request.body()
    secret = AP.webhook_secret()
    if not secret:
        return JSONResponse(status_code=503, content={"detail": "webhook not configured"})
    if len(raw) > 1_000_000 or not AP.verify_webhook_signature(raw, request.headers.get("x-razorpay-signature", ""), secret):
        return JSONResponse(status_code=400, content={"detail": "invalid signature"})
    try:
        payload = json.loads(raw)
    except Exception:
        return JSONResponse(status_code=400, content={"detail": "invalid body"})
    event = str(payload.get("event") or "")
    event_id = request.headers.get("x-razorpay-event-id", "").strip()
    if not event_id:        # Razorpay always sends it; a body-derived id keeps retries of the same payload idempotent otherwise
        import hashlib
        event_id = "body:" + hashlib.sha256(raw).hexdigest()
    if not AP.claim_event(db, event_id, event):
        return {"ok": True, "duplicate": True}
    try:
        outcome = AP.handle_event(db, payload, _log_tx)
    except Exception as e:
        AP.finish_event(db, event_id, "", error=f"{type(e).__name__}: {e}")
        return JSONResponse(status_code=500, content={"detail": "processing error"})     # non-2xx: Razorpay retries
    AP.finish_event(db, event_id, outcome)
    return {"ok": True, "outcome": outcome}
