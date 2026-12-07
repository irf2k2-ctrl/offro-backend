"""STAGING-ONLY test facility: simulate an expiring Store for the AutoPay renewal test, WITHOUT touching any payment, invoice, subscription row,
store field or Razorpay object.

One document per store in `autopay_test_overrides` (_id = store id) records the TEST expiry. While it is `active` AND this process is the staging
environment, `services.store_status.store_effective_end()` answers with the test date instead of the real one (this is the single place every
expiry decision reads). It therefore drives both the displayed status and the start of the next renewal (the start of the next renewal).

  active -> consumed     a genuine renewal was recorded (apply_charge); from then on the real data decides again
  active -> rolled_back  an admin restored the original expiry
Nothing here ever raises into its callers: a failure means "no override", i.e. the REAL expiry.
"""
from datetime import datetime

COLL = "autopay_test_overrides"
AUDIT = "autopay_test_audit"
LABEL = "TEST OPERATION - staging only"


def staging() -> bool:
    try:
        from services import app_environment
        return app_environment.is_staging()
    except Exception:
        return False


def get(db, store_id):
    try:
        return db[COLL].find_one({"_id": str(store_id)})
    except Exception:
        return None


def active_test_expiry(db, store_id):
    """The test expiry (naive datetime) while an override is active in staging, else None. Fail-closed: anything unexpected = None."""
    try:
        if not staging():
            return None
        ov = get(db, store_id)
        if not ov or ov.get("status") != "active":
            return None
        te = ov.get("test_expiry")
        return te if isinstance(te, datetime) else None
    except Exception:
        return None


def audit(db, action, store_id, **fields):
    """Insert-only trail. Never contains keys, secrets, signatures, tokens or customer phone numbers."""
    doc = {"action": action, "store_id": str(store_id), "label": LABEL, "at": datetime.utcnow(), **fields}
    try:
        db[AUDIT].insert_one(doc)
    except Exception:
        pass
    try:
        import json
        print("[AUTOPAY_TEST_OVERRIDE] " + json.dumps({k: (str(v) if not isinstance(v, (int, float, bool, type(None))) else v) for k, v in doc.items() if k != "_id"}, sort_keys=True), flush=True)
    except Exception:
        pass


def apply(db, *, store_id, account_id, mandate_id, original_end, test_expiry, admin_name):
    """Atomically take the store's single override slot. False = an override is already active (no repeated / conflicting adjustment)."""
    from pymongo.errors import DuplicateKeyError
    now = datetime.utcnow()
    doc = {"status": "active", "account_id": str(account_id), "mandate_id": str(mandate_id), "original_expiry": original_end, "test_expiry": test_expiry,
           "applied_at": now, "applied_by": admin_name, "label": LABEL, "consumed_at": None, "rolled_back_at": None}
    try:
        res = db[COLL].update_one({"_id": str(store_id), "status": {"$ne": "active"}}, {"$set": doc}, upsert=True)
    except DuplicateKeyError:
        return False                                      # the filter missed because an ACTIVE doc already holds this _id
    except Exception as e:
        if "duplicate" in str(e).lower() or "E11000" in str(e):
            return False
        raise
    ok = bool(res.upserted_id is not None or res.modified_count == 1)
    if ok:
        audit(db, "apply", store_id, original_expiry=original_end, test_expiry=test_expiry, admin=admin_name)
    return ok


def rollback(db, store_id, admin_name):
    """Restore the original effective expiry (= simply stop overriding it; nothing else was ever changed). False if nothing active."""
    now = datetime.utcnow()
    res = db[COLL].update_one({"_id": str(store_id), "status": "active"}, {"$set": {"status": "rolled_back", "rolled_back_at": now, "rolled_back_by": admin_name}})
    if res.modified_count != 1:
        return False
    ov = get(db, store_id) or {}
    audit(db, "rollback", store_id, original_expiry=ov.get("original_expiry"), test_expiry=ov.get("test_expiry"), admin=admin_name)
    return True


def consume(db, store_id, payment_id):
    """A genuine renewal was recorded: the override has done its job and is switched off (real data decides from now on). Never raises."""
    try:
        res = db[COLL].update_one({"_id": str(store_id), "status": "active"},
                                  {"$set": {"status": "consumed", "consumed_at": datetime.utcnow(), "consumed_by_payment": _mask(payment_id)}})
        if res.modified_count == 1:
            ov = get(db, store_id) or {}
            audit(db, "consumed_by_renewal", store_id, original_expiry=ov.get("original_expiry"), test_expiry=ov.get("test_expiry"), payment=_mask(payment_id))
    except Exception:
        pass


def _mask(v):
    s = str(v or "")
    return ("..." + s[-4:]) if s else None
