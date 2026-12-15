"""routers/expiry_reminders.py - admin API for merchant expiry reminders (Notifications module).

  GET  /admin/expiry-reminders/settings        Notifications: view
  PUT  /admin/expiry-reminders/settings        Notifications: edit  (unrestricted (all-country) admins only)
  GET  /admin/expiry-reminders/history         Notifications: view  (one row per merchant per day + its item rows)
  GET  /admin/expiry-reminders/failures        Notifications: view  (failed / no-token / given-up deliveries)
  POST /admin/expiry-reminders/dry-run         Notifications: edit  (what would be sent right now; sends and writes nothing)

Nothing here returns an FCM token, a phone number or the service account: only merchant id, store/item names, dates and error CLASSES.
"""
from fastapi import APIRouter, Depends, HTTPException, Query

from database import db
from routers.admin import _check_perm, get_current_admin
from services import dashboard_country as _dc
from services import expiry_reminders as ER

router = APIRouter(prefix="/expiry-reminders", tags=["Expiry reminders (admin)"])


def _iso(d):
    return d.isoformat() + "Z" if hasattr(d, "isoformat") else d


def _ref(a):
    return {"name": str(a.get("full_name") or a.get("name") or a.get("email") or "admin")[:80], "role": str(a.get("role_name") or "")[:40]}


def _settings_out(s):
    s = dict(s)
    s["updated_at"] = _iso(s.get("updated_at"))
    s["thread_enabled_on_server"] = ER.enabled_by_env()
    return s


@router.get("/settings")
def get_settings(a=Depends(get_current_admin)):
    _check_perm(a, "Notifications", "view")
    return _settings_out(ER.get_settings())


@router.put("/settings")
def put_settings(data: dict, a=Depends(get_current_admin)):
    _check_perm(a, "Notifications", "edit")
    if _dc.scope(a):
        raise HTTPException(403, "Only an all-country administrator can change the reminder settings")
    try:
        return _settings_out(ER.save_settings(data, _ref(a)))
    except ValueError as e:
        raise HTTPException(400, str(e))


def _digest_out(d, items):
    return {"id": str(d["_id"]), "merchant_id": d.get("merchant_id"), "local_date": d.get("local_date"), "country": d.get("country"),
            "language": d.get("language"), "kind": d.get("kind"), "counts": d.get("counts") or {}, "status": d.get("status"),
            "attempts": d.get("attempts", 0), "error_class": d.get("error_class", ""), "title": d.get("title", ""), "body": d.get("body", ""),
            "sent_at": _iso(d.get("sent_at")), "created_at": _iso(d.get("created_at")), "next_retry_at": _iso(d.get("next_retry_at")),
            "items": [{"type": i["item_type"], "name": i.get("item_name", ""), "expiry_date": i["expiry_date"], "stage": i["stage"],
                       "status": i.get("status")} for i in items]}


def _list(a, extra, page, size):
    _check_perm(a, "Notifications", "view")
    q = dict(extra)
    iso = _dc.scope(a)
    if iso:
        q["country"] = iso
    total = db[ER.DIGESTS].count_documents(q)
    rows = list(db[ER.DIGESTS].find(q).sort("created_at", -1).skip((page - 1) * size).limit(size))
    ids = [r["_id"] for r in rows]
    by = {}
    for i in db[ER.LOG].find({"digest_id": {"$in": ids}}).limit(size * 40):
        by.setdefault(i["digest_id"], []).append(i)
    return {"total": total, "page": page, "page_size": size, "rows": [_digest_out(r, by.get(r["_id"], [])[:30]) for r in rows]}


@router.get("/history")
def history(status: str = "", country: str = "", page: int = Query(1, ge=1), size: int = Query(25, ge=1, le=100), a=Depends(get_current_admin)):
    extra = {}
    if status:
        extra["status"] = status[:20]
    if country and not _dc.scope(a):
        extra["country"] = country.upper()[:2]
    return _list(a, extra, page, size)


@router.get("/failures")
def failures(page: int = Query(1, ge=1), size: int = Query(25, ge=1, le=100), a=Depends(get_current_admin)):
    return _list(a, {"status": {"$in": ["failed", "failed_final", "no_token"]}}, page, size)


@router.post("/dry-run")
def dry_run(a=Depends(get_current_admin)):
    _check_perm(a, "Notifications", "edit")
    return ER.run_once(dry_run=True, ignore_window=True)
