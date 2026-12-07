"""STAGING-ONLY AutoPay renewal test facility (Admin Dashboard -> Accounts -> View -> Stores -> Test Renewal). TEMPORARY.

Lets a SUPER ADMIN make a Store look expired (yesterday / today) so a genuine Razorpay TEST-mode "Charge this now" renewal can be observed end to end.
It changes NO Razorpay object, mandate, plan, payment, invoice, subscription row or store field: it only records an override read by
services.store_status.store_effective_end (see services/autopay_test_override.py). Every request is refused unless
  * this process is the STAGING environment (backend-enforced, fail-closed), and
  * the caller is a Super Admin, and
  * the store belongs to the account and has a live, paid AutoPay mandate, and
  * the Razorpay key is a TEST key and Razorpay's TEST API itself knows the mandate's subscription (read-only GET).
"""
from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException

from database import db
from routers.admin import get_current_admin
from routers.autopay import _admin_owned_store, _alog, _begin, _keys, _rzp
from services import autopay as AP
from services import autopay_diag as AD
from services import autopay_test_override as TOV
from services import store_status as SS

router = APIRouter(prefix="/admin", tags=["Admin AutoPay Test"], dependencies=[Depends(_begin)])


def _guard(a):
    if not TOV.staging():
        raise HTTPException(403, "The AutoPay test renewal facility is available on the staging environment only.")
    if a.get("role_name") != "Super Admin":
        raise HTTPException(403, "Only a Super Admin can use the AutoPay test renewal facility.")


def _sandbox_proof(md):
    """(ok, reason). Read-only: a TEST key AND Razorpay's test API recognising this mandate's subscription (a Live subscription id is unknown there)."""
    kid, _ = _keys()
    if not str(kid or "").startswith("rzp_test_"):
        return False, "The Razorpay key configured here is not a Test Mode key."
    try:
        sub = _rzp("GET", f"/v1/subscriptions/{md['razorpay_subscription_id']}")
    except HTTPException:
        raise
    except Exception:
        return False, "Razorpay Test Mode could not confirm this subscription (not found or unreachable)."
    if not isinstance(sub, dict) or sub.get("id") != md["razorpay_subscription_id"]:
        return False, "Razorpay Test Mode could not confirm this subscription."
    return True, str(sub.get("status") or "")


def _context(a, account_id, store_id):
    st = _admin_owned_store(a, account_id, store_id)                      # account + store ownership (404 otherwise), country / city scope
    owner = st.get("merchant_id", "")
    md = db.autopay_mandates.find_one({"store_id": store_id, "merchant_id": owner, "status": {"$ne": "abandoned"}}, sort=[("created_at", -1)]) if owner else None
    return st, owner, md


def _require_active_mandate(md):
    if not md or md.get("kind", AP.KIND) != AP.KIND:
        raise HTTPException(404, "No AutoPay found for this store.")
    if not (md.get("status") in AP.LIVE_STATES and int(md.get("paid_count", 0) or 0) >= 1):
        raise HTTPException(409, "This store has no ACTIVE AutoPay mandate.")


def _d(v):
    return v.strftime("%Y-%m-%d") if hasattr(v, "strftime") else None


def _options():
    today = AP._today_ist()
    return {"today": today, "yesterday": today - timedelta(days=1)}


def _view(st, md, ov, proof):
    eff = SS.store_effective_end(db, st)
    real = SS.effective_end(st.get("subscription_end"), [r.get("end_date") for r in db.subscriptions.find(
        {"store_id": {"$in": [str(st["_id"]), st["_id"]]}, "status": {"$nin": list(SS.UNPAID_STATES)}}, {"end_date": 1})]) if ov and ov.get("status") == "active" else eff
    opts = _options()
    return {"label": TOV.LABEL, "store_name": st.get("store_name", ""), "current_expiry": _d(eff), "original_expiry": _d(real),
            "autopay_status": "active" if md and md.get("status") in AP.LIVE_STATES else "inactive",
            "razorpay_subscription": AD.mask_id((md or {}).get("razorpay_subscription_id")), "plan": (md or {}).get("plan"),
            "razorpay_sandbox": bool(proof[0]), "razorpay_note": None if proof[0] else proof[1],
            "override": ({"status": ov.get("status"), "test_expiry": _d(ov.get("test_expiry")), "original_expiry": _d(ov.get("original_expiry")),
                          "applied_at": str(ov.get("applied_at"))[:19]} if ov else None),
            "options": {"today": _d(opts["today"]), "yesterday": _d(opts["yesterday"])}}


@router.get("/accounts/{account_id}/stores/{store_id}/autopay/test-renewal")
def test_renewal_preview(account_id: str, store_id: str, a=Depends(get_current_admin)):
    _guard(a)
    st, owner, md = _context(a, account_id, store_id)
    if not md or md.get("kind", AP.KIND) != AP.KIND:
        raise HTTPException(404, "No AutoPay found for this store.")
    return _view(st, md, TOV.get(db, store_id), _sandbox_proof(md))


@router.post("/accounts/{account_id}/stores/{store_id}/autopay/test-renewal")
def test_renewal_apply(account_id: str, store_id: str, data: dict, a=Depends(get_current_admin)):
    """Set the store's TEST expiry to 'today' or 'yesterday' (server-computed; no other date is accepted)."""
    _guard(a)
    which = (data or {}).get("when")
    if which not in ("today", "yesterday"):
        raise HTTPException(400, "when must be 'today' or 'yesterday'.")
    st, owner, md = _context(a, account_id, store_id)
    _require_active_mandate(md)
    ok, why = _sandbox_proof(md)
    if not ok:
        raise HTTPException(409, why)
    existing = TOV.get(db, store_id)
    if existing and existing.get("status") == "active":
        raise HTTPException(409, "A test expiry adjustment is already active for this store. Roll it back first.")
    original = SS.store_effective_end(db, st)
    test_date = _options()[which]
    if not TOV.apply(db, store_id=store_id, account_id=account_id, mandate_id=md["_id"], original_end=original, test_expiry=test_date,
                     admin_name=a.get("full_name") or a.get("mobile") or "admin"):
        raise HTTPException(409, "A test expiry adjustment is already active for this store. Roll it back first.")
    _alog("TEST_OVERRIDE", outcome="applied", store=str(store_id)[-6:], when=which)
    return {"ok": True, **_view(st, md, TOV.get(db, store_id), (True, why))}


@router.post("/accounts/{account_id}/stores/{store_id}/autopay/test-renewal/rollback")
def test_renewal_rollback(account_id: str, store_id: str, a=Depends(get_current_admin)):
    _guard(a)
    st, owner, md = _context(a, account_id, store_id)
    ov = TOV.get(db, store_id)
    if not ov:
        raise HTTPException(404, "No test expiry adjustment exists for this store.")
    if ov.get("status") == "consumed":
        raise HTTPException(409, "A real renewal was already recorded after this adjustment; there is nothing to roll back.")
    if not TOV.rollback(db, store_id, a.get("full_name") or a.get("mobile") or "admin"):
        raise HTTPException(409, "This test expiry adjustment is no longer active.")
    _alog("TEST_OVERRIDE", outcome="rolled_back", store=str(store_id)[-6:])
    return {"ok": True, **_view(st, md, TOV.get(db, store_id), (True, ""))}
