"""routers/media_upload.py - presigned direct-to-R2 image upload (authorize -> client PUT -> confirm).

  POST /media/upload/authorize  {purpose, content_type, size, thumb_size}
        -> {upload_id, key, upload_url, headers, thumb_upload_url, thumb_headers, public_url, thumb_public_url, expires_in}
  POST /media/upload/confirm    {upload_id}                    -> {url, thumb_url, key}

The app compresses to WebP and uploads BOTH the image and a small thumbnail straight to R2; the backend only signs and then
verifies metadata + a few header/trailer bytes (never the image). The caller is authenticated exactly like the rest of the product (app account token, or dashboard admin session).
This module NEVER writes the entity's own image field: the app/dashboard saves the confirmed URL through the
existing save endpoint, so a failed upload can never change a record.  Nothing here deletes any object.
"""
from datetime import datetime, timedelta

from bson import ObjectId
from fastapi import APIRouter, HTTPException, Request

from database import db
from services import r2_storage as r2

router = APIRouter(tags=["media-upload"])

# purpose -> who may upload it
_ACCOUNT_PURPOSES = {"profile", "logo", "store", "product", "deal", "banner", "influencer"}
_ADMIN_PURPOSES = set(r2.PURPOSES)            # dashboard users may upload every purpose
AUTH_TTL_SECONDS = 600
_MAX_PENDING_PER_OWNER = 30


def _owner(request: Request):
    """Return ("admin"|"account", id) or raise 401. Dashboard session first, then app account token."""
    token = request.cookies.get("admin_token") or ""
    hdr = (request.headers.get("Authorization") or "").replace("Bearer ", "").strip()
    for t in (token, hdr):
        if t:
            u = db.dashboard_users.find_one({"token": t})
            if u and u.get("status") not in ("disabled", "suspended"):
                return "admin", str(u["_id"])
    for t in (request.cookies.get("merchant_token") or "", request.cookies.get("user_token") or "", hdr):
        if t:
            a = db.accounts.find_one({"token": t})
            if a and a.get("status") not in ("deleted", "delete_requested", "suspended", "blocked"):
                return "account", str(a["_id"])
    raise HTTPException(401, "Not authenticated")


def ensure_indexes():
    try:
        db.media_uploads.create_index("expires_at", expireAfterSeconds=7 * 24 * 3600)
        db.media_uploads.create_index([("owner", 1), ("status", 1)])
    except Exception:
        pass


@router.post("/media/upload/authorize")
def authorize(data: dict, request: Request):
    kind, owner_id = _owner(request)
    purpose = str((data or {}).get("purpose") or "").strip().lower()
    ctype = str((data or {}).get("content_type") or "").strip().lower()
    try:
        size = int((data or {}).get("size"))
    except (TypeError, ValueError):
        raise HTTPException(400, "Invalid file size")
    try:
        thumb_size = int((data or {}).get("thumb_size"))
    except (TypeError, ValueError):
        raise HTTPException(400, "A thumbnail is required (thumb_size)")
    if not (0 < thumb_size <= r2.MAX_THUMB_BYTES):
        raise HTTPException(400, "Invalid thumbnail size")
    allowed = _ADMIN_PURPOSES if kind == "admin" else _ACCOUNT_PURPOSES
    if purpose not in allowed:
        raise HTTPException(403, "Upload not permitted for this purpose")
    if ctype not in r2.ALLOWED_TYPES:
        raise HTTPException(400, "Only JPEG, PNG or WebP images are allowed")
    if not (0 < size <= r2.MAX_INPUT_BYTES):
        raise HTTPException(400, "Image is too large" if size > 0 else "Invalid file size")
    if not r2.is_configured():
        raise HTTPException(503, "Image storage is not configured")
    if db.media_uploads.count_documents({"owner": owner_id, "status": "pending"}) >= _MAX_PENDING_PER_OWNER:
        raise HTTPException(429, "Too many pending uploads")
    key = r2.new_key(purpose, r2.ALLOWED_TYPES[ctype] if ctype != "image/webp" else "webp")
    try:
        signed = r2.presign_put(key, ctype, size, AUTH_TTL_SECONDS)
        signed_t = r2.presign_put(r2.thumb_key(key), ctype, thumb_size, AUTH_TTL_SECONDS)
    except r2.R2Error as e:
        raise HTTPException(400, str(e))
    now = datetime.utcnow()
    rec = db.media_uploads.insert_one({
        "owner": owner_id, "owner_kind": kind, "purpose": purpose, "key": key, "content_type": ctype, "size": size, "thumb_size": thumb_size,
        "status": "pending", "created_at": now, "expires_at": now + timedelta(seconds=AUTH_TTL_SECONDS)})
    return {"upload_id": str(rec.inserted_id), "key": key, "upload_url": signed["upload_url"], "headers": signed["headers"],
            "thumb_upload_url": signed_t["upload_url"], "thumb_headers": signed_t["headers"],
            "public_url": r2.public_url(key), "thumb_public_url": r2.public_url(r2.thumb_key(key)), "expires_in": AUTH_TTL_SECONDS}


@router.post("/media/upload/confirm")
def confirm(data: dict, request: Request):
    kind, owner_id = _owner(request)
    try:
        oid = ObjectId(str((data or {}).get("upload_id") or ""))
    except Exception:
        raise HTTPException(400, "Invalid upload id")
    rec = db.media_uploads.find_one({"_id": oid, "owner": owner_id})
    if not rec:
        raise HTTPException(404, "Upload not found")
    if rec["status"] == "confirmed":
        return {"url": r2.public_url(rec["key"]), "thumb_url": r2.public_url(r2.thumb_key(rec["key"])), "key": rec["key"]}
    if rec["status"] != "pending" or rec["expires_at"] < datetime.utcnow():
        raise HTTPException(410, "Upload authorization expired")
    try:
        res = r2.verify_uploaded(rec["key"], rec["content_type"], rec["size"], rec.get("thumb_size", 0))
    except r2.R2NotConfigured:
        raise HTTPException(503, "Image storage is not configured")
    except r2.R2Error as e:
        db.media_uploads.update_one({"_id": oid}, {"$set": {"status": "rejected", "reason": str(e)[:120]}})
        raise HTTPException(422, str(e))
    db.media_uploads.update_one({"_id": oid}, {"$set": {"status": "confirmed", "confirmed_at": datetime.utcnow()}})
    return {"url": res["url"], "thumb_url": res["thumb_url"], "key": res["key"]}


def is_confirmed_url(url, owner_id: str) -> bool:
    """True when `url` is an image URL on OUR R2 domain whose upload was confirmed for `owner_id` (used by save endpoints
    that must only accept direct-upload URLs created by the signed-in account, never arbitrary URLs)."""
    if not r2.is_r2_url(url):
        return False
    key = str(url)[len(r2.public_base_url()) + 1:].split("?")[0]
    if not r2.valid_key(key):
        return False
    return db.media_uploads.find_one({"key": key, "owner": str(owner_id), "status": "confirmed"}) is not None
