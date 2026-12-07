"""Razorpay UPI AutoPay for merchant store subscriptions (India / INR only) - see services/autopay.py for the whole flow.

  GET  /merchant/autopay/eligibility          is AutoPay offered to this merchant?
  POST /merchant/autopay/subscribe            create the Razorpay subscription + pending OffrO records (no discount codes)
  POST /merchant/autopay/verify               checkout confirmation: signature + server-side fetch from Razorpay
  POST /merchant/autopay/cancel               cancel the mandate (Razorpay + OffrO)
  GET  /merchant/autopay/status               current mandate + any failure / cancellation notice for a store
  POST /admin/accounts/{account_id}/stores/{store_id}/autopay/cancel   Admin Dashboard (Accounts -> View -> Stores): cancel ONE store's mandate
  POST /webhooks/razorpay                     signed, idempotent Razorpay webhook (the authority for recurring charges)
Pay Once (/merchant/subscribe, /merchant/subscribe/verify) is not touched."""
import contextvars
import functools
import json
import re
from datetime import datetime, timedelta

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from database import db
from routers.merchant_app import get_merchant, _mid, _log_tx, _razorpay_request, RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET
import routers.merchant_app as _MA
from services import autopay as AP
from services import autopay_diag as AD
from services import country_context as _cc
from routers.admin import get_current_admin, _check_perm, _guard_account

_CORR = contextvars.ContextVar("autopay_corr", default="-")      # correlation id of the current request (client-supplied or generated)
_REQ = contextvars.ContextVar("autopay_req", default=None)         # per-request mutable diagnostic scratch (stage, plan source, failure ...)


async def _begin(request: Request):
    """Router dependency (async so the values reach the sync endpoint): correlation id + whether the caller asked for diagnostics."""
    corr = AD.clean_corr(request.headers.get("x-correlation-id"))
    _CORR.set(corr)
    AD.register_secrets(*_keys(), AP.webhook_secret())
    _REQ.set({"corr": corr, "asked": request.headers.get("x-autopay-diag", "").strip() == "1", "stage": "request"})


merchant_router = APIRouter(prefix="/merchant", tags=["Merchant AutoPay"], dependencies=[Depends(_begin)])
# request keys that identify a NON-store payment; AutoPay refuses them outright
_NON_STORE_KEYS = ("banner_id", "banner_order_id", "product_id", "product_order_id", "booking_id", "appointment_id", "service_id",
                   "daily_service_id", "order_id", "meal_plan_id", "customer_id", "user_id")
webhook_router = APIRouter(tags=["Razorpay Webhook"])
admin_router = APIRouter(prefix="/admin", tags=["Admin AutoPay"], dependencies=[Depends(_begin)])


def _keys():
    # read at call time: tests (and a key rotation) patch routers.merchant_app
    return _MA.RAZORPAY_KEY_ID, _MA.RAZORPAY_KEY_SECRET


_ORIG_TRANSPORT = _MA._razorpay_request


def _rzp(method, path, body=None):
    kid, ksec = _keys()
    if not (kid and ksec):
        raise HTTPException(503, "Payment gateway is not configured.")
    if _MA._razorpay_request is not _ORIG_TRANSPORT:          # a test / stub replaced the transport: use it exactly as before
        return _MA._razorpay_request(method, path, auth=(kid, ksec), json_data=body).json()
    # Same transport behaviour as routers.merchant_app._razorpay_request, plus a per-attempt trace (diagnostics only).
    trace = []
    try:
        return AD.traced_request(_MA._req_module.request, _MA._RZP_HOST, _MA._RZP_IPS, method, path, (kid, ksec), body, trace).json()
    finally:
        r = _REQ.get()
        if r is not None:
            calls = r.setdefault("calls", [])
            calls.append({"op": method + " " + AD.sanitize(path.split("?")[0], 80), "attempts": trace})
            del calls[:-10]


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
        fields.setdefault("corr", _CORR.get())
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
    out = _eligibility(m, kid, ksec)
    if AD.authorised(m, _mid(m)):            # tells an authorised tester's app that diagnostics may be switched on; nothing else changes
        out["diag"] = {"authorised": True, "mode": AD.mode(kid), "environment": AD.environment()}
    return out


def _eligibility(m, kid, ksec):
    if not _india_inr(m):
        return {"available": False, "reason": "country"}
    if not (kid and ksec) or not AP.enabled():
        return {"available": False, "reason": "not_configured"}
    return {"available": True, "max_amount": AP.MAX_UPI_AUTOPAY_PAISE / 100, "plans": list(AP.PLAN_CYCLES)}


@merchant_router.get("/autopay/diagnostic")
def autopay_diagnostic(store_id: str = "", probe: int = 0, plan_check: int = 0, m=Depends(get_merchant)):
    """Read-only environment / configuration / state report for authorised testers (404 for everyone else). `probe=1` makes ONE read-only
    GET to Razorpay (list plans, count 1) to prove the credentials, TLS and Subscriptions capability - it creates and changes nothing."""
    mid = _mid(m)
    if not AD.authorised(m, mid):
        raise HTTPException(404, "Not found")
    kid, ksec = _keys()
    el = _eligibility(m, kid, ksec)
    cache = {"TEST": 0, "LIVE": 0, "unrecorded": 0}
    for d in db.razorpay_plans.find({"razorpay_plan_id": {"$nin": [None, ""]}}, {"mode": 1}).limit(200):
        cache[d.get("mode") if d.get("mode") in ("TEST", "LIVE") else "unrecorded"] += 1
    out = {"corr": _CORR.get(), "environment": AD.environment(), "mode": AD.mode(kid), "keys_configured": bool(kid and ksec),
           "eligibility": el, "webhook_secret_configured": bool(AP.webhook_secret()), "autopay_disabled_flag": not AP.enabled() and bool(AP.webhook_secret()),
           "plan_cache_by_mode": cache,
           "webhook_events": {"errors_total": db.razorpay_webhook_events.count_documents({"status": "error"}),
                              "received_total": db.razorpay_webhook_events.count_documents({})}}
    if store_id:
        md = db.autopay_mandates.find_one({"store_id": store_id, "merchant_id": mid}, sort=[("created_at", -1)])
        if md:
            row = db.subscriptions.find_one({"_id": md.get("subscription_row_id")}) or {}
            out["mandate"] = {"status": md.get("status"), "plan": md.get("plan"), "paid_count": md.get("paid_count", 0), "activated": int(md.get("paid_count", 0) or 0) >= 1,
                              "subscription_id": AD.mask_id(md.get("razorpay_subscription_id")), "plan_id": AD.mask_id(md.get("razorpay_plan_id")),
                              "first_payment_recorded_via": row.get("paid_via") if row.get("status") == "paid" else None,
                              "webhook_received_for_first_payment": row.get("paid_via") == "webhook" if row.get("status") == "paid" else None}
    if probe:
        try:
            res = _rzp("GET", "/v1/plans?count=1") or {}
            out["probe"] = {"ok": True, "http": 200, "razorpay_reachable": True, "plans_visible": len(res.get("items") or [])}
        except HTTPException as e:
            out["probe"] = {"ok": False, "code": "keys_not_configured", "http": e.status_code}
        except Exception as e:
            c = AD.classify(e)
            out["probe"] = {"ok": False, "code": c["code"], "outcome": c["outcome"], "razorpay_http": c["razorpay_http"], "razorpay_code": c["razorpay_code"],
                            "razorpay_description": c["razorpay_description"], "exception": c["exception"]}
        calls = (_REQ.get() or {}).get("calls") or []
        if calls:
            out["probe"]["attempts"] = calls[-1]["attempts"]
        _alog("DIAG", outcome="probe", probe=out["probe"], mode=out["mode"])
    if plan_check:
        out["plan_check"] = _plan_check(kid)
        _alog("DIAG", outcome="plan_check", results=[{k: v for k, v in r.items() if k != "plan"} for r in out["plan_check"]], mode=out["mode"])
    return out


def _plan_check(kid):
    """READ-ONLY: asks Razorpay (GET /v1/plans/<id>) whether each cached plan id exists under the CURRENT key (Test or Live). Creates, changes
    and deletes nothing at Razorpay and nothing in the database."""
    cur, res = AD.mode(kid), []
    for d in db.razorpay_plans.find({"razorpay_plan_id": {"$nin": [None, ""]}}).sort("created_at", -1).limit(5):
        pid = d.get("razorpay_plan_id")
        row = {"plan_id": AD.mask_id(pid), "cached_mode": d.get("mode") or "unrecorded", "stale": bool(d.get("stale")),
               "reused_for_new_subscriptions": bool(d.get("mode") == cur and not d.get("stale")), "cached_amount_paise": d.get("amount_paise"), "current_key_mode": cur,
               "created_at": str(d.get("created_at"))[:19] if d.get("created_at") else None}
        if not (isinstance(pid, str) and re.match(r"^plan_[A-Za-z0-9]{6,30}$", pid)):
            row.update(verdict="invalid_cached_id", attempts=[])
            res.append(row)
            continue
        try:
            p = _rzp("GET", f"/v1/plans/{pid}") or {}
            item = p.get("item") or {}
            row.update(verdict="exists_in_current_mode", razorpay_http=200, period=p.get("period"), interval=p.get("interval"), amount_paise=item.get("amount"),
                       currency=item.get("currency"), matches_cached_amount=(item.get("amount") == d.get("amount_paise")))
        except Exception as e:
            c = AD.classify(e)
            calls = (_REQ.get() or {}).get("calls") or []
            first = AD.first_razorpay_answer(calls[-1]["attempts"]) if calls else None
            if first:
                c = {**c, "code": first["code"], "razorpay_http": first["http"], "razorpay_code": first["razorpay_code"], "razorpay_description": first["razorpay_description"]}
            verdict = ("not_found_in_current_mode" if c["code"] == "razorpay_id_not_found" else "auth_failed" if c["code"] == "razorpay_auth_failed"
                       else "capability_denied" if c["code"] == "razorpay_capability_denied" else "inconclusive")
            row.update(verdict=verdict, code=c["code"], razorpay_http=c["razorpay_http"], razorpay_code=c["razorpay_code"], razorpay_description=c["razorpay_description"])
        calls = (_REQ.get() or {}).get("calls") or []
        row["attempts"] = calls[-1]["attempts"] if calls else []
        res.append(row)
    return res


def _note(**kw):
    r = _REQ.get()
    if r is not None:
        r.update(kw)


def _plan_id_rejected(e) -> bool:
    """True when RAZORPAY ITSELF answered 'that id does not exist' (taken from the first attempt that got an HTTP answer, so fallback noise cannot hide it)."""
    calls = (_REQ.get() or {}).get("calls") or []
    first = AD.first_razorpay_answer(calls[-1]["attempts"]) if calls else None
    code = first["code"] if first else AD.classify(e)["code"]
    return code == "razorpay_id_not_found"


def _fail_subscribe(e, stage, plan, kid, cached):
    """Why AutoPay could not start. The app / customer still gets the same generic 502 text; the structured detail goes to the log and,
    for an authorised diagnostic caller, into the response's `diag` block. Safe by construction (AD.classify / AD.sanitize)."""
    c = AD.classify(e)
    calls = (_REQ.get() or {}).get("calls") or []
    attempts = calls[-1]["attempts"] if calls else []
    first = AD.first_razorpay_answer(attempts)
    final_code = c["code"]
    if first:      # Razorpay ANSWERED on an earlier attempt: that answer is the real reason; later connection errors are only fallback noise
        c = {**c, "code": first["code"], "outcome": first["outcome"], "razorpay_http": first["http"], "razorpay_code": first["razorpay_code"],
             "razorpay_description": first["razorpay_description"]}
    cached_mode = (cached or {}).get("mode") or ("unrecorded" if cached else None)
    cur = AD.mode(kid)
    hint = None
    if c["code"] == "razorpay_id_not_found" and cached:
        hint = ("cached plan id was rejected by Razorpay; the cached plan was created in mode " + str(cached_mode) + ", current key mode is " + cur
                + (" (MISMATCH)" if cached_mode in ("TEST", "LIVE") and cached_mode != cur else " (cannot prove a mismatch: the cache entry has no recorded mode)"))
    st = "subscribe_" + stage
    _note(stage=st, code=c["code"], outcome=c["outcome"], http=502, razorpay_http=c["razorpay_http"], razorpay_code=c["razorpay_code"],
          razorpay_description=c["razorpay_description"], exception=c["exception"], plan_source="cached" if cached else "new",
          attempts=attempts, final_attempt_code=final_code, first_error=(attempts[0] if attempts else None),
          plan_cache_mode=cached_mode, plan_id=AD.mask_id((cached or {}).get("razorpay_plan_id")), hint=hint)
    _alog("SUBSCRIBE", outcome=c["outcome"], stage=st, code=c["code"], plan=plan, exc=c["exception"], http=502, razorpay_http=c["razorpay_http"],
          rzp_code=c["razorpay_code"], rzp_description=c["razorpay_description"], mode=cur, plan_cached=bool(cached), plan_cache_mode=cached_mode,
          attempts=attempts, final_attempt_code=final_code,
          plan_id=AD.mask_id((cached or {}).get("razorpay_plan_id")))


def _diag_block(m, status, detail=None):
    r = _REQ.get() or {}
    r = dict(r)
    kid, _ = _keys()
    code = r.pop("code", None) or ("ok" if status < 400 else "http_%s" % status)
    outcome = r.pop("outcome", None) or ("ok" if status < 400 else "failed")
    stage = r.pop("stage", "request")
    r.pop("asked", None)
    corr = r.pop("corr", _CORR.get())
    r.pop("http", None)
    return AD.build_diag(corr=corr, stage=stage, code=code, http=status, description=detail if isinstance(detail, str) else "", key_id=kid,
                         outcome=outcome, extra={k: v for k, v in r.items() if k in ("razorpay_http", "razorpay_code", "razorpay_description", "exception", "plan_source", "plan_cache_mode", "plan_id", "hint", "reason", "paid_via",
                                                                  "attempts", "first_error", "final_attempt_code")})


def _diagnosable(stage):
    """Wraps an AutoPay endpoint. For callers who are authorised AND asked for diagnostics (X-Autopay-Diag: 1) every outcome carries a safe
    `diag` block (stable code, failed stage, http, correlation id, Razorpay mode and Razorpay's public error). Everyone else gets exactly the
    original response / error. No payment logic is in here."""
    def deco(fn):
        @functools.wraps(fn)
        def inner(*a, **kw):
            m = kw.get("m")
            r = _REQ.get() or {}
            on = bool(r.get("asked")) and AD.authorised(m, _mid(m) if m else None)
            if not on:
                return fn(*a, **kw)
            r.setdefault("stage", stage)
            if r.get("stage") == "request":
                r["stage"] = stage
            try:
                out = fn(*a, **kw)
            except HTTPException as e:
                body = {"detail": e.detail, "diag": _diag_block(m, e.status_code, e.detail if isinstance(e.detail, str) else (e.detail or {}).get("message", ""))}
                return JSONResponse(status_code=e.status_code, content=body, headers={"X-Correlation-Id": body["diag"]["corr"]})
            except Exception as e:
                _alog("ERROR", stage=stage, exc=type(e).__name__, http=500)
                _note(code="internal_error", outcome="unknown", exception=type(e).__name__)
                body = {"detail": "Internal error", "diag": _diag_block(m, 500, "Unexpected server error (see backend log with this correlation id)")}
                return JSONResponse(status_code=500, content=body, headers={"X-Correlation-Id": body["diag"]["corr"]})
            if isinstance(out, JSONResponse):                       # e.g. the 202 "not decided yet" answers
                try:
                    body = json.loads(out.body)
                except Exception:
                    return out
                if isinstance(body, dict):
                    body["diag"] = _diag_block(m, out.status_code)
                    return JSONResponse(status_code=out.status_code, content=body, headers={"X-Correlation-Id": body["diag"]["corr"]})
                return out
            if isinstance(out, dict):
                out = dict(out)
                out["diag"] = _diag_block(m, 200)
            return out
        return inner
    return deco


@merchant_router.post("/autopay/subscribe")
@_diagnosable("subscribe")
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
    mode = AD.mode(kid)
    cached = AP.find_cached_plan(db, mode, plan, q["paise"])           # read-only; only a plan recorded for THIS mode is ever reused
    refreshed = False
    try:
        plan_id = AP.get_or_create_plan(db, _rzp, plan, q["paise"], mode)
        _note(stage="subscribe_plan", plan_source="cached" if cached else "created", plan_id=AD.mask_id(plan_id), plan_cache_mode=mode)
        stage = "subscription"
        _note(stage="subscribe_subscription")
        _period, _interval, count = AP.PLAN_CYCLES[plan]

        def _create_subscription(pid_):
            return _rzp("POST", "/v1/subscriptions", {"plan_id": pid_, "total_count": count, "quantity": 1, "customer_notify": 1,
                                                       "notes": {"offro_merchant_id": str(mid), "offro_store_id": store_id, "offro_plan": plan,
                                                                  "offro_kind": AP.KIND}})
        try:
            rs = _create_subscription(plan_id)
        except Exception as e1:
            if not (cached and not refreshed and _plan_id_rejected(e1)):
                raise
            # Razorpay does not know this cached Plan under the current account (nothing was created by that rejected call): flag it - the record
            # and its id are KEPT - make a fresh Plan with the current mode's credentials, and retry the subscription once.
            AP.mark_plan_stale(db, plan_id, mode, "razorpay_id_not_found")
            refreshed = True
            _alog("SUBSCRIBE", outcome="plan_refresh", stage="subscribe_plan", mode=mode, stale_plan_id=AD.mask_id(plan_id))
            stage = "plan"
            plan_id = AP.get_or_create_plan(db, _rzp, plan, q["paise"], mode)
            _note(stage="subscribe_plan", plan_source="refreshed", plan_id=AD.mask_id(plan_id), plan_cache_mode=mode, plan_refreshed=True)
            stage = "subscription"
            _note(stage="subscribe_subscription")
            rs = _create_subscription(plan_id)
    except HTTPException:
        raise
    except Exception as e:
        _fail_subscribe(e, stage, plan, kid, cached)
        raise HTTPException(502, "Could not start AutoPay right now. Please try again or use Pay Once.")
    rsid = rs.get("id")
    if not rsid:
        _note(stage="subscribe_subscription", code="razorpay_no_subscription_id", outcome="unknown", razorpay_http=200)
        _alog("SUBSCRIBE", outcome="unknown", stage="subscribe_subscription", code="razorpay_no_subscription_id", http=502)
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
    _alog("SUBSCRIBE", outcome="ok", stage="subscribe_subscription", http=200, mode=AD.mode(kid), plan=plan, sub=AD.mask_id(rsid),
          plan_id=AD.mask_id(plan_id), plan_cached=bool(cached))
    return _response(md, q, m, store, kid)


def _response(md, q, m, store, kid):
    return {"ok": True, "razorpay_key": kid, "razorpay_subscription_id": md["razorpay_subscription_id"], "amount": md["amount_paise"],
            "amount_display": md["total"], "plan": md["plan"], "plan_label": q["label"], "store_name": store.get("store_name"),
            "merchant_phone": m.get("phone"), "merchant_name": m.get("name"), "currency_code": "INR"}


@merchant_router.post("/autopay/verify")
@_diagnosable("verify")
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
        _note(code=reason, reason=reason, outcome=("ok" if http < 400 and http != 202 else "unknown" if http == 202 else "failed"), paid_via=more.get("paid_via") or more.get("applied"))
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
@_diagnosable("cancel")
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
    return _cancel_core(md, store_id, mid, by="merchant")


def _cancel_core(md, store_id, mid, by="merchant"):
    """The ONE cancellation implementation (merchant app and Admin Dashboard). The caller has already proven that `md` is the mandate of this
    store and merchant. Stops FUTURE automatic payments only: the captured payment, the invoice, the paid period and the store never change."""
    if md.get("status") == "cancelled":
        _alog("CANCEL", outcome="already_cancelled", http=200, by=by, store=_tail(store_id), sub=md.get("razorpay_subscription_id"))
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
    _alog("CANCEL", outcome="cancelled", http=200, by=by, store=_tail(store_id), sub=md.get("razorpay_subscription_id"))
    return {"ok": True, "status": "cancelled",
            "message": "AutoPay cancelled. Your current subscription stays active until its end date."}


@merchant_router.get("/autopay/status")
@_diagnosable("status")
def autopay_status(store_id: str, m=Depends(get_merchant)):
    mid = _mid(m)
    md = db.autopay_mandates.find_one({"store_id": store_id, "merchant_id": mid, "status": {"$ne": "abandoned"}}, sort=[("created_at", -1)])
    if md and md.get("kind", AP.KIND) == AP.KIND and md.get("status") in ("created", "authenticated"):
        AP.reconcile(db, _rzp, md, _log_tx)               # recovers a missed webhook; verified with the same Razorpay checks, never raises
        md = db.autopay_mandates.find_one({"_id": md["_id"]}) or md
    return {"autopay": _public_mandate(md)}


@webhook_router.post("/webhooks/razorpay")
async def razorpay_webhook(request: Request):
    _CORR.set("wh-" + (request.headers.get("x-razorpay-event-id", "") or AD.new_corr())[-14:])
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


def _admin_owned_store(a, account_id, store_id):
    """The store, ONLY if it belongs to this account (the same account/store matching the Accounts -> View modal uses) and the admin may see
    the account (country / city scope). Anything else is a 404: an admin can never reach another merchant's store through this account."""
    try:
        acct = db.accounts.find_one({"_id": ObjectId(account_id)})
    except Exception:
        acct = None
    if not acct:
        raise HTTPException(404, "Account not found")
    _guard_account(a, acct)
    acct_id, mid, phone = str(acct["_id"]), acct.get("merchant_id", ""), acct.get("phone", "")
    parts = [{"merchant_id": v} for v in dict.fromkeys(x for x in (mid, acct_id) if x)] + ([{"merchant_phone": phone}] if phone else [])
    try:
        oid = ObjectId(store_id)
    except Exception:
        raise HTTPException(404, "Store not found")
    if not parts:
        raise HTTPException(404, "Store not found")
    st = db.stores.find_one({"$and": [{"_id": oid}, {"$or": parts}]})
    if not st:
        raise HTTPException(404, "Store not found")
    return st


@admin_router.post("/accounts/{account_id}/stores/{store_id}/autopay/cancel")
def admin_autopay_cancel(account_id: str, store_id: str, a=Depends(get_current_admin)):
    """Admin Dashboard: cancel the AutoPay mandate of ONE store of this account. Same logic as the merchant's own cancel (Razorpay-verified,
    single-flight, idempotent); stops future automatic payments only. Needs an authenticated dashboard user with Accounts -> edit."""
    _check_perm(a, "Accounts", "edit")
    st = _admin_owned_store(a, account_id, store_id)
    owner = st.get("merchant_id", "")
    md = db.autopay_mandates.find_one({"store_id": store_id, "merchant_id": owner, "status": {"$ne": "abandoned"}}, sort=[("created_at", -1)])
    if not owner or not md or md.get("kind", AP.KIND) != AP.KIND:
        raise HTTPException(404, "No AutoPay found for this store.")
    return _cancel_core(md, store_id, owner, by="admin")
