"""
Merchant App Router — self-service portal
"""
from fastapi import APIRouter, HTTPException, Depends, Request
from fastapi.responses import JSONResponse
from database import db
from services import country_context as _cc
from bson import ObjectId
from datetime import datetime, timedelta
import uuid, qrcode, io, base64, hmac, hashlib, re


import os as _cld_os, hashlib as _cld_hash, time as _cld_time
import requests as _cld_req

def _cloudinary_upload(b64_or_url: str, folder: str = "offro") -> str:
    """Upload base64 to Cloudinary → secure_url. No-op if not configured or already URL."""
    if not b64_or_url:
        return b64_or_url
    # R2 first (new uploads). Existing http(s) URLs pass through untouched below; R2 off/failed -> old behaviour.
    if not str(b64_or_url).startswith(("http://", "https://")):
        from services import r2_storage as _r2
        _r2_url = _r2.try_upload_base64(b64_or_url, folder)
        if _r2_url:
            return _r2_url
    cloud  = _cld_os.getenv("CLOUDINARY_CLOUD_NAME", "")
    api_key= _cld_os.getenv("CLOUDINARY_API_KEY", "")
    secret = _cld_os.getenv("CLOUDINARY_API_SECRET", "")
    if not cloud or not api_key or not secret:
        return b64_or_url  # Cloudinary not configured — pass-through
    # Already a CDN/HTTP URL → skip upload
    if b64_or_url.startswith("http://") or b64_or_url.startswith("https://"):
        return b64_or_url
    data_str  = b64_or_url.split(",", 1)[-1] if "," in b64_or_url else b64_or_url
    timestamp = str(int(_cld_time.time()))
    sig_str   = f"folder={folder}&timestamp={timestamp}{secret}"
    signature = _cld_hash.sha1(sig_str.encode()).hexdigest()
    try:
        resp = _cld_req.post(
            f"https://api.cloudinary.com/v1_1/{cloud}/image/upload",
            data={"file": f"data:image/jpeg;base64,{data_str}",
                  "folder": folder, "timestamp": timestamp,
                  "api_key": api_key, "signature": signature},
            timeout=25,
        )
        if resp.status_code == 200:
            url = resp.json().get("secure_url", b64_or_url)
            print(f"[CDN] uploaded to {url[:70]}")
            return url
        print(f"[CDN] error {resp.status_code}: {resp.text[:100]}")
    except Exception as e:
        print(f"[CDN] upload failed: {e}")
    return b64_or_url

def _make_thumb_url(cdn_url: str, w: int = 300) -> str:
    """Return Cloudinary thumbnail URL."""
    from services import r2_storage as _r2
    if _r2.is_r2_url(cdn_url):
        return _r2.thumb_url_for(cdn_url)
    if "cloudinary.com" in str(cdn_url):
        return cdn_url.replace("/upload/", f"/upload/w_{w},c_fill,q_auto,f_auto/")
    return ""

# ── Banner media: image (default) or short video ─────────────────────────────
# Existing banners have no media_type and are treated as images everywhere.
BANNER_VIDEO_MAX_BYTES = 10 * 1024 * 1024   # 10 MB
BANNER_VIDEO_TOO_LARGE = "Video is too large. Please select a video up to 10 MB."

def _b64_decoded_size(data_uri: str) -> int:
    """Decoded byte size of a base64 string / data URI, without decoding it."""
    b64 = data_uri.split(",", 1)[-1] if "," in data_uri else data_uri
    b64 = b64.strip()
    return (len(b64) * 3) // 4 - b64[-2:].count("=")

def _video_poster_url(cdn_url: str, w: int = 300) -> str:
    """Cloudinary still frame (first frame, .jpg) of a video URL, else ''."""
    if "cloudinary.com" in str(cdn_url) and "/video/upload/" in str(cdn_url):
        return re.sub(r"\.\w+$", ".jpg",
                      cdn_url.replace("/upload/", f"/upload/so_0,w_{w},c_fill,q_auto/"))
    return ""

def _banner_media(data: dict):
    """(media_url, thumb_url, media_type) for a banner create/activate payload.
    Images behave exactly as before. A video arrives either as an already-uploaded
    CDN URL (normal path, see /banners/upload-video) or, as a fallback, as a
    data:video URI that is size-checked and uploaded here."""
    raw = data.get("image_url", "") or ""
    if str(data.get("media_type", "")).strip().lower() == "video":
        if raw.startswith("data:"):
            if _b64_decoded_size(raw) > BANNER_VIDEO_MAX_BYTES:
                raise HTTPException(400, BANNER_VIDEO_TOO_LARGE)
            from routers.admin import _cloudinary_upload_video
            raw = _cloudinary_upload_video(raw, folder="offro/banners")
        return raw, _video_poster_url(raw), "video"
    url = _cloudinary_upload(raw, folder="offro/banners")
    return url, _make_thumb_url(url), "image"

from services import store_status as _ss
router = APIRouter(tags=["MerchantApp"])

import os as _os
import socket as _socket
import requests as _req_module
import urllib3

# ── Force IPv4 + bypass DNS for Razorpay (Railway blocks IPv6 / has DNS issues) ──
_RZP_HOST = "api.razorpay.com"
_RZP_IPS  = ["13.235.137.113", "15.206.107.5"]   # Razorpay AWS ap-south-1 IPs

_orig_getaddrinfo = _socket.getaddrinfo
def _ipv4_only_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    """Force IPv4 for all DNS lookups — Railway doesn't support outbound IPv6."""
    return _orig_getaddrinfo(host, port, _socket.AF_INET, type, proto, flags)
_socket.getaddrinfo = _ipv4_only_getaddrinfo

def _razorpay_request(method: str, path: str, auth: tuple, json_data: dict, timeout: int = 8):
    """
    Make a request to Razorpay, trying each known IP directly if DNS fails.
    Uses Host header to satisfy SNI/TLS verification.
    """
    last_err = None
    urls_to_try = [
        f"https://{_RZP_HOST}{path}",          # normal DNS first
        f"https://{_RZP_IPS[0]}{path}",        # fallback: direct IP 1
        f"https://{_RZP_IPS[1]}{path}",        # fallback: direct IP 2
    ]
    for url in urls_to_try:
        try:
            headers = {}
            # When using IP directly, set Host header for SNI
            if url.startswith(f"https://{_RZP_IPS[0]}") or url.startswith(f"https://{_RZP_IPS[1]}"):
                headers["Host"] = _RZP_HOST
                resp = _req_module.request(
                    method, url, auth=auth, json=json_data,
                    headers=headers, timeout=timeout, verify=False
                )
            else:
                resp = _req_module.request(
                    method, url, auth=auth, json=json_data, timeout=timeout
                )
            resp.raise_for_status()
            return resp
        except Exception as e:
            last_err = e
            continue
    raise last_err

RAZORPAY_KEY_ID     = _os.environ.get("RAZORPAY_KEY_ID")
RAZORPAY_KEY_SECRET = _os.environ.get("RAZORPAY_KEY_SECRET")
if not RAZORPAY_KEY_ID or not RAZORPAY_KEY_SECRET:
    import warnings as _w
    _w.warn("RAZORPAY_KEY_ID/RAZORPAY_KEY_SECRET not set — payment endpoints will fail.", RuntimeWarning)

# ───────────── helpers ─────────────

def _qr(store_id: str) -> str:
    qr = qrcode.QRCode(version=1, box_size=8, border=2)
    qr.add_data(f"localsaver://redeem?store_id={store_id}")
    qr.make(fit=True)
    img = qr.make_image(fill_color="#3E5F55", back_color="white")
    buf = io.BytesIO(); img.save(buf, format="PNG"); buf.seek(0)
    return "data:image/png;base64," + base64.b64encode(buf.read()).decode()

def get_merchant(request: Request):
    """Unified auth — token lookup across accounts + merchants collections."""
    token = (request.cookies.get("merchant_token") or
             request.cookies.get("user_token") or
             request.headers.get("Authorization", "").replace("Bearer ", ""))
    if not token:
        raise HTTPException(401, "Not authenticated")

    # PRIMARY: unified accounts collection (any role — role checked at endpoint level if needed)
    acct = db.accounts.find_one({"token": token})
    if acct:
        return acct

    # FALLBACK: legacy merchants collection (pre-migration merchants not yet in accounts)
    m = db.merchants.find_one({"token": token})
    if m:
        # Opportunistically sync this merchant into accounts for future lookups
        try:
            from routers.users import _phone_variants as _pv
            variants = _pv(str(m.get("phone", "")))
            db.accounts.update_one(
                {"phone": {"$in": variants}},
                {"$set": {"token": token, "merchant_id": _mid(m), "name": m.get("name",""), "phone": m.get("phone",""),
                             "profile_image": m.get("profile_image","")},
                 "$addToSet": {"roles": "merchant"}},
                upsert=True,
            )
        except Exception:
            pass
        return m

    raise HTTPException(401, "Session expired. Please log in again.")


def _valid_store_coordinates(lat, lng):
    """Validate a store's latitude/longitude as defense-in-depth.

    Store location is mandatory and completely independent of the
    merchant account's own city (accounts.city) — see create_merchant_store()
    and update_merchant_store() below. This never falls back to or is
    derived from the merchant's account location.
    """
    try:
        lat_f = float(lat)
        lng_f = float(lng)
    except (TypeError, ValueError):
        return None, None
    if lat_f == 0 and lng_f == 0:          # "Null Island": the placeholder of an unset location, never a real store (store location picker)
        return None, None
    if -90 <= lat_f <= 90 and -180 <= lng_f <= 180:
        return lat_f, lng_f
    return None, None


def _require_store_location(*, lat, lng, city, state):
    """Raise 400 unless lat, lng, city and state are all present and valid.

    A store cannot be created or left with only State + City — valid
    coordinates are mandatory (needed for distance/location-based
    functionality). This is enforced here regardless of what Flutter sends.
    """
    lat_f, lng_f = _valid_store_coordinates(lat, lng)
    city_ok  = bool(str(city or "").strip())
    state_ok = bool(str(state or "").strip())
    if lat_f is None or lng_f is None or not city_ok or not state_ok:
        raise HTTPException(
            400,
            "A valid store location (latitude, longitude, state and city) is required. "
            "Use \"Use Current Location\" or \"Pick on map\" to set the store's "
            "actual location.",
        )
    return lat_f, lng_f


def _store_country_rules(m: dict, data: dict, *, city, phone, existing_city=None, creating=False) -> dict:
    """Country rules for a merchant's Store (Phase 1). The merchant never chooses a country: it is the ACCOUNT's (utils.countries.account_country).
    The app may also send `country` (its own account's, derived invisibly); that marks a build that offers City Master suggestions:
      * `country` that is not the account's -> 400;
      * the store's city must belong to that country (City Master): a city of ANOTHER country is always refused; a city unknown to
        the master is refused for a non-India country only when the app sent `country` (older builds and India stay lenient);
      * a city that did not change on an edit never blocks it (legacy stores keep saving);
      * with `country` sent for a non-India account the store phone must be a valid mobile of that country (stored as E.164);
        India's phone handling is exactly as before.
    Returns {"country": iso-or-"", "phone": value to store or None (= leave as sent)}."""
    from utils import countries as _ctry
    from utils import phone as _ph
    from services import city_master as _cm
    info = _ctry.account_country(m or {})
    own = info["iso"] if info else ""
    sent = str(data.get("country") or "").strip().upper()
    if sent and own and sent != own:
        raise HTTPException(400, "The store's country must be your account's country.")
    iso = sent or own
    out = {"country": sent, "phone": None}
    city_s = " ".join(str(city or "").split())
    if iso and city_s and (creating or city_s.lower() != " ".join(str(existing_city or "").split()).lower()):
        err = _cm.check_city_in_country(city_s, iso, strict=bool(sent))
        if err:
            raise HTTPException(400, err.message)
    ph = str(phone or "").strip()
    if sent and sent != "IN" and ph:
        reg = _ph.register_phone(ph, sent)
        if not reg.phone:
            raise HTTPException(400, "Please enter a valid mobile number for your country.")
        out["phone"] = reg.phone
    return out


def _mid(m: dict) -> str:
    """Return the correct merchant_id for DB queries.

    After the accounts migration, m["_id"] is the account ObjectId, but all
    existing stores/banners/subscriptions were written with the OLD merchants
    collection ObjectId stored in m["merchant_id"].  Always prefer that field.
    """
    return m.get("merchant_id") or str(m["_id"])


def plan_days(plan: str) -> int:
    return {"1month": 30, "3months": 90, "6months": 180, "12months": 365}.get(plan, 30)


def _log_tx(merchant_id: str, tx_type: str, description: str, amount: float = 0, meta: dict = None):
    """Write a transaction record for a merchant."""
    try:
        db.merchant_transactions.insert_one({
            "merchant_id": merchant_id,
            "type": tx_type,
            "description": description,
            "amount": amount,
            "meta": meta or {},
            "created_at": datetime.utcnow(),
        })
    except Exception:
        pass  # never crash the main flow due to logging


# ───────────── discount engine (single source of truth: db.discounts) ─────────────
# Scope values ("Map With"): STORE, BANNERS, PRODUCTS, ALL
# Type values: VALUE, PERCENTAGE
# This is the ONLY place discount codes are resolved/calculated for merchant
# checkout. Callers must never trust a discount amount sent by the client —
# only the resulting dict from _resolve_discount() may be used to compute
# the payable amount sent to Razorpay.

_DISCOUNT_SCOPES = {"STORE", "BANNERS", "PRODUCTS", "INFLUENCER", "ALL"}
_CHECKOUT_SCOPES = {"STORE", "BANNERS", "PRODUCTS"}  # real checkout types (excludes "ALL", which is only a code-scope value). NOTE: influencer checkout passes the literal "INFLUENCER" scope directly into _resolve_discount from routers/users.py without going through this set — this set is merchant_app-internal only.
_DISCOUNT_TYPES  = {"VALUE", "PERCENTAGE"}


def _resolve_discount(discount_code: str, checkout_scope: str, pre_tax_amount: float, currency: str = "INR") -> dict:
    """Authoritative discount lookup + calculation against db.discounts.

    checkout_scope: one of "STORE", "BANNERS", "PRODUCTS" — the scope of the
    checkout currently being performed (never "ALL"; that's a code-side value).
    pre_tax_amount: the taxable (pre-GST) order amount discount is applied against.
    currency: ISO code of the order. A fixed-amount ("VALUE") code is an INR amount (or carries its own `currency` field) and is NEVER
    applied to an order in another currency - there is no conversion. A percentage code works in any currency.

    Returns a dict with keys: code, type, applies_to, discount_value,
    discount_amount, message. discount_amount is always <= pre_tax_amount and
    >= 0 — the caller can safely subtract it from pre_tax_amount before GST.

    Raises HTTPException(400) for an invalid/expired/exhausted/out-of-scope code.
    If discount_code is falsy, returns a harmless zero-discount dict (no code
    applied is not an error — discount codes are optional at checkout).
    """
    code = (discount_code or "").strip().upper()
    if not code:
        return {
            "code": "", "type": None, "applies_to": None,
            "discount_value": 0.0, "discount_amount": 0.0, "message": "",
        }

    disc = db.discounts.find_one({"code": code})
    if not disc or not disc.get("active", True):
        raise HTTPException(400, "Invalid or inactive discount code.")

    max_u = int(disc.get("max_uses", 0) or 0)
    used  = int(disc.get("used_count", 0) or 0)
    if max_u > 0 and used >= max_u:
        raise HTTPException(400, "This discount code has reached its usage limit.")

    expiry = disc.get("expiry_date")
    if expiry and expiry < datetime.utcnow():
        raise HTTPException(400, "This discount code has expired.")

    scope = str(disc.get("applies_to") or "ALL").upper()
    if scope not in _DISCOUNT_SCOPES:
        scope = "ALL"
    if scope != "ALL" and scope != checkout_scope:
        raise HTTPException(400, f"Code '{code}' cannot be used for this checkout.")

    dtype = str(disc.get("type") or "VALUE").upper()
    if dtype not in _DISCOUNT_TYPES:
        dtype = "VALUE"
    configured_value = float(disc.get("value", 0) or 0)
    _cur = (currency or "INR").upper()
    if dtype == "VALUE" and str(disc.get("currency") or "INR").upper() != _cur:
        raise HTTPException(400, f"Code '{code}' is a fixed-amount code and cannot be used for {_cur} orders. Use a percentage code.")

    if dtype == "PERCENTAGE":
        amount = round(pre_tax_amount * configured_value / 100.0, 2)
    else:
        amount = configured_value

    # A discount must never exceed the order amount / make it negative.
    amount = max(0.0, min(round(amount, 2), round(pre_tax_amount, 2)))

    return {
        "code": code,
        "type": dtype,
        "applies_to": scope,
        "discount_value": configured_value,
        "discount_amount": amount,
        "message": f"Code '{code}' applied — {'₹' if _cur == 'INR' else _cur + ' '}{amount:.2f} off",
    }


def _mark_discount_used(discount_code: str):
    """Increment used_count exactly once, after successful payment/activation.
    Atomic: only increments if the code is unlimited OR still under max_uses,
    so it can never push used_count past max_uses even under concurrent calls."""
    code = (discount_code or "").strip().upper()
    if not code:
        return
    db.discounts.update_one(
        {
            "code": code,
            "$or": [
                {"max_uses": {"$in": [0, None]}},
                {"max_uses": {"$exists": False}},
                {"$expr": {"$lt": ["$used_count", "$max_uses"]}},
            ],
        },
        {"$inc": {"used_count": 1}},
    )


# ───────────── auth ─────────────

@router.post("/register")
def merchant_register(data: dict):
    name  = data.get("name", "").strip()
    phone = str(data.get("phone", "")).strip()
    city  = data.get("city", "").strip()
    area  = data.get("area", "").strip()
    if not name or not phone:
        raise HTTPException(400, "Name and phone are required")
    from utils import phone as _ph
    country = _ph.request_country(data)
    _reg = _ph.register_phone(phone, country)
    if _ph.intl_enabled() and _reg.error:
        raise HTTPException(400, "Please enter a valid mobile number for the selected country.")
    # International number (valid, non-Indian): stored as E.164 everywhere, matched by exact E.164 only.
    # Indian / country-less number: EXACTLY the previous behaviour (raw phone, last-10 duplicate check, last-10 final value).
    intl_phone = _reg.phone if (_reg.country and _reg.country != "IN") else ""
    if intl_phone:
        phone = intl_phone
        dup_keys = _ph.account_lookup_keys(phone, country)
    else:
        dup_keys = [phone, phone[-10:] if len(phone)>=10 else phone]
    if db.accounts.find_one({"phone": {"$in": dup_keys}}):
        raise HTTPException(400, "Phone already registered. Please login.")
    merchant = {
        "name": name, "phone": phone,
        "city": city, "area": area,
        "status": "active", "token": None,
        "registered_at": datetime.utcnow(),
    }
    # Insert into unified accounts collection
    merchant["roles"] = merchant.get("roles", ["merchant"])
    result = db.accounts.insert_one(merchant)
    # Also keep merchants collection in sync (for rollback safety)
    db.merchants.update_one({"phone": merchant["phone"]}, {"$set": merchant}, upsert=True)
    merchant_oid = result.inserted_id

    # Sync to unified accounts collection
    from routers.users import _phone_variants as _pv
    db.accounts.update_one(
        {"phone": {"$in": _pv(phone, country)}},
        {"$set": {
            "phone":         intl_phone or re.sub(r"\D", "", phone)[-10:],
            "name":          name,
            "city":          data.get("city", ""),
            "status":        "active",
            "merchant_id":   str(merchant_oid),
            "merchant_name": name,
            "migrated_from": "register",
        },
        "$addToSet": {"roles": "merchant"}},
        upsert=True,
    )
    _log_tx(str(merchant_oid), "account_created", f"Merchant account created for {name}")
    return {"message": "Registered successfully. You can now login.", "merchant_id": str(merchant_oid)}

@router.post("/login")
def merchant_login(data: dict, request: Request):
    """Unified merchant login — checks accounts first, falls back to merchants."""
    from routers.users import _phone_variants as _pv
    phone = str(data.get("phone", "")).strip()
    if not phone:
        raise HTTPException(400, "Phone required")
    variants = _pv(phone, __import__("utils.phone", fromlist=["x"]).request_country(data))      # lookup keys only; token logic below is unchanged
    # D2: same proof rule as /user/account-login (services/login_proof.py): phone alone is never enough.
    from services import login_proof as _lp
    _lp.require_login_proof(request, data, variants)

    # Check unified accounts collection first
    acct = db.accounts.find_one({"phone": {"$in": variants}})
    if acct and "merchant" in acct.get("roles", []):
        token = str(uuid.uuid4())
        db.accounts.update_one({"_id": acct["_id"]}, {"$set": {"token": token, "last_login": datetime.utcnow().isoformat()}})
        # Sync to merchants legacy
        db.accounts.update_one({"phone": {"$in": variants}}, {"$set": {"token": token}})
        db.merchants.update_one({"phone": {"$in": variants}}, {"$set": {"token": token}})  # keep in sync
        res = JSONResponse({
            "merchant_id": acct.get("merchant_id", str(acct["_id"])),
            "name":        acct.get("name", ""),
            "phone":       acct.get("phone", phone),
            "token":       token,
        })
        res.set_cookie("merchant_token", token, httponly=True, samesite="lax", max_age=86400*30)
        res.set_cookie("user_token",     token, httponly=True, samesite="lax", max_age=86400*30)
        return res

    # Fallback: legacy merchants collection
    m = db.merchants.find_one({"phone": {"$in": variants}})
    if not m:
        raise HTTPException(401, "Phone not registered as merchant. Please register first.")
    token = str(uuid.uuid4())
    # Save token to merchants collection
    db.merchants.update_one({"_id": m["_id"]}, {"$set": {"token": token, "last_login": datetime.utcnow().isoformat()}})
    # Sync token to accounts collection (upsert so future /me calls work)
    db.accounts.update_one(
        {"phone": {"$in": variants}},
        {"$set": {
            "token":       token,
            "merchant_id": _mid(m),
            "name":        m.get("name", ""),
            "phone":       m.get("phone", phone),
            "last_login":  datetime.utcnow().isoformat(),
        },
         "$addToSet": {"roles": "merchant"}},
        upsert=True,
    )
    print(f"[MERCHANT-LOGIN] ✅ fallback: {phone} → merchant_id={str(m['_id'])}")
    res = JSONResponse({
        "merchant_id": _mid(m),
        "name":        m.get("name", ""),
        "phone":       m.get("phone", phone),
        "token":       token,
        "is_merchant": True,
        "role":        "merchant",
    })
    res.set_cookie("merchant_token", token, httponly=True, samesite="lax", max_age=86400*30)
    res.set_cookie("user_token",     token, httponly=True, samesite="lax", max_age=86400*30)
    return res


@router.post("/check-phone")
def check_merchant_phone(data: dict):
    """Pre-OTP check — unified accounts collection."""
    from routers.users import _phone_variants as _pv
    phone = (data.get("phone") or "").strip()
    if not phone:
        raise HTTPException(400, "Phone required")
    variants = _pv(phone, __import__("utils.phone", fromlist=["x"]).request_country(data))
    acct = db.accounts.find_one({"phone": {"$in": variants}})
    if acct:
        return {"registered": True, "role": "merchant" if "merchant" in acct.get("roles",[]) else "user"}
    # Legacy fallback
    m = (db.accounts.find_one({"phone": {"$in": variants}, "roles": "merchant"}) or db.merchants.find_one({"phone": {"$in": variants}}))
    return {"registered": m is not None, "role": "merchant" if m else "none"}


@router.post("/logout")
def merchant_logout():
    res = JSONResponse({"message": "Logged out"})
    res.delete_cookie("merchant_token")
    return res

# ───────────── profile ─────────────

@router.get("/me")
def merchant_me(m=Depends(get_merchant)):
    return {
        "merchant_id":   _mid(m),
        "name":          m.get("name"),
        "phone":         m.get("phone"),
        "city":          m.get("city", ""),
        "area":          m.get("area", ""),
        "status":        m.get("status", "active"),
        "profile_image": m.get("profile_image", ""),
        "merchant_terms_accepted": m.get("merchant_terms_accepted", False),
    }

# ───────────── stores ─────────────

@router.get("/stores")
def my_stores(m=Depends(get_merchant)):
    mid = _mid(m)
    result = []
    _now = datetime.utcnow()
    for s in db.stores.find({"merchant_id": mid}):
        sub_end = s.get("subscription_end")
        sub_end_str = ""
        if sub_end:
            sub_end_str = sub_end.strftime("%d %b %Y") if isinstance(sub_end, datetime) else str(sub_end)
        # EFFECTIVE STATUS: one shared rule (services/store_status.py) used by
        # the admin dashboard, the customer app and this endpoint: latest paid
        # subscription end (or the store copy), valid through that day (IST).
        _eff_end = _ss.store_effective_end(db, s)
        if _eff_end is not None and (not sub_end_str or _eff_end > (_ss.parse_dt(sub_end) or datetime.min)):
            sub_end_str = _eff_end.strftime("%d %b %Y")
        raw_status = s.get("status", "draft")
        eff_status = _ss.effective_status(raw_status, _eff_end)
        # Count active deals for this store
        sid = str(s["_id"])
        deal_count = db.deals.count_documents({"store_id": sid, "status": "active"})             if "deals" in db.list_collection_names() else 0
        # Check if store has a paid subscription (to prevent re-subscribe when inactive)
        paid_sub = db.subscriptions.find_one(
            {"store_id": sid, "status": {"$in": ["paid", "active"]}})
        has_paid_sub = paid_sub is not None
        result.append({
            "_id": sid,
            "store_name":      s.get("store_name"),
            "category":        s.get("category", ""),
            "state":           s.get("state", ""),
            "city":            s.get("city", ""),
            "area":            s.get("area", ""),
            "address":         s.get("address", ""),
            "phone":           s.get("phone", ""),
            "status":          eff_status,
            "subscription_end": sub_end_str,
            "subscription_plan": s.get("subscription_plan", ""),
            "visit_points":    s.get("points_per_scan", 10),
            "is_new_in_town":  s.get("is_new_in_town", False),
            "qr_code":         s.get("qr_code", ""),
            "image":           s.get("image") or s.get("image_url") or "",
            "image2":          s.get("image2") or s.get("image2_url") or "",
            "open_time":       s.get("open_time", ""),
            "close_time":      s.get("close_time", ""),
            "deal_count":      deal_count,
            "has_paid_sub":    has_paid_sub,
        })
    return result

@router.post("/stores")
def create_merchant_store(data: dict, m=Depends(get_merchant)):
    store_name = data.get("store_name", "").strip()
    if not store_name: raise HTTPException(400, "Store name required")
    # Store location is mandatory and INDEPENDENT of the merchant's account
    # location (accounts.city/state) — never fall back to or derive from it.
    # See _require_store_location() for the defense-in-depth rationale.
    lat_f, lng_f = _require_store_location(
        lat=data.get("lat"), lng=data.get("lng"),
        city=data.get("city"), state=data.get("state"),
    )
    _rules = _store_country_rules(m, data, city=data.get("city"), phone=data.get("phone"), creating=True)
    store = {
        "merchant_id": _mid(m),
        "merchant_name": m.get("name"),
        "store_name":    store_name,
        "category":      data.get("category", ""),
        "state":         data.get("state", ""),
        "city":          data.get("city", ""),
        "area":          data.get("area") or m.get("area", ""),
        "address":       data.get("address", ""),
        "phone":         _rules["phone"] or data.get("phone") or m.get("phone", ""),
        "about":         data.get("about", ""),
        "open_time":     data.get("open_time", ""),
        "close_time":    data.get("close_time", ""),
        "status":        "draft",
        "points_per_scan": 0,
        "lat":  lat_f,   "lng": lng_f,
        "image_url":    _cloudinary_upload(data.get("image","") or "", folder="offro/stores"),
        "image_thumb":  _make_thumb_url(_cloudinary_upload(data.get("image","") or "", folder="offro/stores")),
        "image":        None,  # clear raw base64 after CDN upload
        "is_new_in_town": False,
        "created_at":   datetime.utcnow(),
    }
    if _rules["country"]:
        store["country"] = _rules["country"]       # only a build that sent the (account's) country stamps it; older stores/builds: nothing new
    # Optional Store Logo ("Upload Logo") picked on the Add Store screen — same
    # field the edit endpoint writes (image2_url); omitted when none was chosen.
    _logo2 = data.get("image2")
    if _logo2 and isinstance(_logo2, str):
        store["image2_url"] = _cloudinary_upload(_logo2, folder="offro/stores")
    result = db.stores.insert_one(store)
    sid = str(result.inserted_id)
    qr_b64 = _qr(sid)
    db.stores.update_one({"_id": result.inserted_id}, {"$set": {"qr_code": qr_b64}})
    _log_tx(_mid(m), "store_created", f"Store '{store_name}' created", meta={"store_id": sid})
    return {"store_id": sid, "qr_code": qr_b64, "message": "Store created. Subscribe to go live."}

@router.get("/stores/{sid}")
def get_merchant_store(sid: str, m=Depends(get_merchant)):
    """Return full store detail including image2 — used by edit store screen."""
    store = db.stores.find_one({"_id": ObjectId(sid), "merchant_id": _mid(m)})
    if not store: raise HTTPException(404, "Store not found")
    sub_end = store.get("subscription_end")
    sub_end_str = sub_end.strftime("%d %b %Y") if isinstance(sub_end, datetime) else (str(sub_end) if sub_end else "")
    # EFFECTIVE STATUS — identical rule to my_stores() and the admin/customer
    # views (services/store_status.py).
    _eff_end = _ss.store_effective_end(db, store)
    if _eff_end is not None and (not sub_end_str or _eff_end > (_ss.parse_dt(sub_end) or datetime.min)):
        sub_end_str = _eff_end.strftime("%d %b %Y")
    _eff_status = _ss.effective_status(store.get("status", "draft"), _eff_end)
    deal_count = db.deals.count_documents({"store_id": sid, "status": "active"}) \
        if "deals" in db.list_collection_names() else 0
    paid_sub = db.subscriptions.find_one({"store_id": sid, "status": {"$in": ["paid", "active"]}})
    return {
        "_id":              sid,
        "store_name":       store.get("store_name", ""),
        "category":         store.get("category", ""),
        "state":            store.get("state", ""),
        "city":             store.get("city", ""),
        "area":             store.get("area", ""),
        "address":          store.get("address", ""),
        "phone":            store.get("phone", ""),
        "lat":              store.get("lat", ""),
        "lng":              store.get("lng", ""),
        "status":           _eff_status,
        "subscription_end": sub_end_str,
        "subscription_plan": store.get("subscription_plan", ""),
        "visit_points":     store.get("points_per_scan", 10),
        "is_new_in_town":   store.get("is_new_in_town", False),
        "qr_code":          store.get("qr_code", ""),
        "image":            store.get("image") or store.get("image_url") or "",
        "image2":           store.get("image2") or store.get("image2_url") or "",
        "about":            store.get("about") or "",
        "open_time":        store.get("open_time", ""),
        "close_time":       store.get("close_time", ""),
        "deal_count":       deal_count,
        "has_paid_sub":     paid_sub is not None,
    }

@router.post("/stores/{sid}/reset-qr")
def reset_store_qr(sid: str, m=Depends(get_merchant)):
    """Regenerate QR code for a merchant store. Resets on every scan so stores always have a valid QR."""
    store = db.stores.find_one({"_id": ObjectId(sid), "merchant_id": _mid(m)})
    if not store:
        raise HTTPException(404, "Store not found")
    qr_b64 = _qr(sid)
    db.stores.update_one({"_id": ObjectId(sid)}, {"$set": {"qr_code": qr_b64}})
    return {"qr_code": qr_b64, "message": "QR code regenerated"}


def _r2_confirmed(url, m) -> bool:
    """True only for an R2 image URL that the direct-upload confirm step accepted for this very account."""
    try:
        from routers import media_upload as _mu
        return _mu.is_confirmed_url(url, str(m.get("_id")))
    except Exception:
        return False


@router.put("/stores/{sid}")
def update_merchant_store(sid: str, data: dict, m=Depends(get_merchant)):
    store = db.stores.find_one({"_id": ObjectId(sid), "merchant_id": _mid(m)})
    if not store: raise HTTPException(404, "Store not found")
    upd = {f: data[f] for f in ["store_name","category","state","city","area","address","phone","lat","lng","about","open_time","close_time"] if data.get(f) is not None}
    # Defense-in-depth: only when this update actually supplies a NEW,
    # non-empty latitude/longitude (i.e. the merchant used "Current
    # Location" or the Google resolver this session) do we require the
    # store's EFFECTIVE (post-update) lat/lng/state/city to be valid. The
    # Flutter Add/Edit Store form always resends "lat"/"lng" keys (even when
    # blank), so we key off non-empty values here rather than mere key
    # presence — otherwise a merchant editing an unrelated field (store
    # name, phone, hours) on an OLDER store saved before coordinates were
    # mandatory would be blocked from saving at all, which would auto-break
    # existing working functionality/data rather than the intended "prevent
    # blanking out valid coordinates on purpose". Store location stays
    # independent of the merchant's account location (accounts.city/state)
    # either way.
    _rules = _store_country_rules(m, data, city=upd.get("city", store.get("city")), phone=upd.get("phone"),
                                  existing_city=store.get("city"), creating=False)
    if _rules["phone"]:
        upd["phone"] = _rules["phone"]
    if _rules["country"] and not store.get("country"):
        upd["country"] = _rules["country"]
    # A blank latitude AND longitude on an edit means "location not touched" (the form resends the keys): they never wipe saved
    # coordinates. A store that has none yet is left as it was.
    if str(upd.get("lat", "x")).strip() == "" and str(upd.get("lng", "x")).strip() == "":
        upd.pop("lat", None)
        upd.pop("lng", None)
    lat_supplied = str(upd.get("lat", "")).strip() != ""
    lng_supplied = str(upd.get("lng", "")).strip() != ""
    if lat_supplied or lng_supplied:
        eff_lat   = upd.get("lat",   store.get("lat"))
        eff_lng   = upd.get("lng",   store.get("lng"))
        eff_city  = upd.get("city",  store.get("city"))
        eff_state = upd.get("state", store.get("state"))
        lat_f, lng_f = _require_store_location(lat=eff_lat, lng=eff_lng, city=eff_city, state=eff_state)
        upd["lat"] = lat_f
        upd["lng"] = lng_f
    # FIX (blank Edit screen root cause): create_merchant_store() uploads to
    # Cloudinary and stores the CDN URL under image_url/image2_url, clearing
    # the raw "image"/"image2" fields. This update endpoint previously just
    # dumped whatever the client sent straight into "image"/"image2" without
    # uploading — so a NEW picked photo (base64) got saved as raw base64 in
    # "image" instead of going through Cloudinary, AND if the Flutter client
    # ever echoed back the existing image_url as "image" (a URL, not base64),
    # that URL got stored in the raw "image" field too — which the my_stores()
    # list endpoint then serves as-is via `image_url or image`, and the Edit
    # screen's base64Decode() call on that URL string threw a FormatException
    # → blank screen. Only accept genuinely NEW base64 uploads here, upload
    # them to Cloudinary exactly like store creation, and ignore anything
    # that's already a URL (nothing changed, keep the existing CDN image).
    new_image = data.get("image")
    if new_image and isinstance(new_image, str) and new_image.startswith("data:"):
        upd["image_url"]   = _cloudinary_upload(new_image, folder="offro/stores")
        upd["image_thumb"] = _make_thumb_url(upd["image_url"])
        upd["image"]       = None  # clear raw base64, mirror create_merchant_store
    elif new_image and _r2_confirmed(new_image, m):
        # Direct-from-app upload: an R2 URL that /media/upload/confirm confirmed for THIS account (any other URL is still ignored).
        upd["image_url"]   = new_image
        upd["image_thumb"] = _make_thumb_url(new_image)
        upd["image"]       = None
    new_image2 = data.get("image2")
    if new_image2 and isinstance(new_image2, str) and new_image2.startswith("data:"):
        upd["image2_url"] = _cloudinary_upload(new_image2, folder="offro/stores")
        upd["image2"]     = None
    elif new_image2 and _r2_confirmed(new_image2, m):
        upd["image2_url"] = new_image2
        upd["image2"]     = None
    if upd: db.stores.update_one({"_id": ObjectId(sid)}, {"$set": upd})
    return {"message": "Store updated"}

# ───────────── plans / pricing ─────────────

def _optional_account(request: Request):
    """The signed-in account, or None when there is no valid session (the plans list used to be public)."""
    try:
        return get_merchant(request)
    except HTTPException:
        return None


def _country_plans(ctx: dict) -> list:
    out = []
    for p in ctx["prices"]["store_plans"]:
        if not (p["configured"] and p["active"]):
            continue
        out.append({"id": p["id"], "label": p["label"], "price": p["price"], "gst_percent": ctx["tax_percent"],
                    "gst_amount": p["tax_amount"], "total": p["total"], "points_required": int(p.get("points_required") or 0),
                    **_cc.labels(ctx)})
    if not out:
        raise HTTPException(409, {"code": "price_not_configured", "message": f"Store plans are not set up for {ctx['name']} yet."})
    return out


@router.get("/plans")
def get_plans(request: Request):
    # Plans are priced per COUNTRY and the country is only known from a signed-in account. With no valid session there is no verified country,
    # so Indian prices are not shown (an international visitor must never see - or be charged - India's plans). A signed-in India (or legacy)
    # account gets the existing response below, unchanged.
    _acct = _optional_account(request)
    if _acct is None:
        raise HTTPException(401, {"code": "country_context_required",
                                  "message": "Please sign in to see the plans for your country."})
    _ctx = _cc.resolve(_acct)                     # None for India -> the existing response below, unchanged
    if _ctx:
        return _country_plans(_ctx)
    doc  = db.pricing.find_one({}) or {}
    gst  = doc.get("gst_percent", 18)
    base = doc.get("plans", [
        {"id": "1month",   "label": "1 Month",   "price": 499},
        {"id": "3months",  "label": "3 Months",  "price": 1299},
        {"id": "6months",  "label": "6 Months",  "price": 2299},
        {"id": "12months", "label": "12 Months", "price": 3999},
    ])
    out = []
    for p in base:
        price    = p["price"]
        gst_amt  = round(price * gst / 100, 2)
        total    = round(price + gst_amt, 2)
        out.append({**p, "gst_percent": gst, "gst_amount": gst_amt, "total": total,
                    "points_required": _plan_points(p.get("points_required"))})
    return out


def _plan_points(v) -> int:
    try:
        n = int(v)
    except (TypeError, ValueError):
        return 0
    return n if n > 0 else 0

# ───────────── subscription / Razorpay ─────────────

@router.post("/subscribe")
def initiate_subscription(data: dict, m=Depends(get_merchant)):
    store_id      = data.get("store_id")
    plan          = data.get("plan")
    from_date_str = data.get("from_date")
    if not all([store_id, plan, from_date_str]):
        raise HTTPException(400, "store_id, plan, from_date required")

    store = db.stores.find_one({"_id": ObjectId(store_id), "merchant_id": _mid(m)})
    if not store: raise HTTPException(404, "Store not found")

    doc       = db.pricing.find_one({}) or {}
    gst       = doc.get("gst_percent", 18)
    plans_map = {p["id"]: p for p in doc.get("plans", [
        {"id": "1month",   "label": "1 Month",   "price": 499},
        {"id": "3months",  "label": "3 Months",  "price": 1299},
        {"id": "6months",  "label": "6 Months",  "price": 2299},
        {"id": "12months", "label": "12 Months", "price": 3999},
    ])}
    ctx = _cc.resolve(m)                          # None = India: everything below runs exactly as before
    if ctx:
        gst = ctx["tax_percent"]
        plans_map = {p["id"]: p for p in ctx["prices"]["store_plans"] if p["configured"] and p["active"]}
    _cur = ctx["currency_code"] if ctx else "INR"
    _lab = _cc.labels(ctx)
    if plan not in plans_map: raise HTTPException(400, "Invalid plan")

    price = plans_map[plan]["price"]

    # ── Discount code (backend-authoritative; discount applied to pre-tax
    # price first, then GST calculated on the discounted taxable amount) ──
    discount_code = data.get("discount_code")
    disc = _resolve_discount(discount_code, "STORE", price, _cur)
    discount_amount = disc["discount_amount"]

    taxable_amount = max(0.0, round(price - discount_amount, 2))
    gst_amt     = round(taxable_amount * gst / 100, 2)
    total       = round(taxable_amount + gst_amt, 2)
    _cc.check_min_payable(ctx, total, bool(disc["code"]))
    total_paise = _cc.to_minor(total, _cur) if ctx else int(total * 100)

    from_date = datetime.strptime(from_date_str, "%Y-%m-%d")
    end_date  = from_date + timedelta(days=plan_days(plan))

    # ── Zero-price fast path (FREE discount or 0-price plan) ──
    # Razorpay does NOT accept amount=0; activate immediately instead.
    if total_paise <= 0:
        sub_doc = {
            "store_id":         store_id,
            "merchant_id":      _mid(m),
            "plan":             plan,
            "from_date":        from_date,
            "end_date":         end_date,
            "price":            price,
            "gst":              gst_amt,
            "gst_percent":      gst,
            "total":            0,
            "status":           "paid",
            "pay_mode":         "free",
            "discount_code":    disc["code"],
            "discount_type":    disc["type"],
            "discount_scope":   disc["applies_to"],
            "discount_value":   disc["discount_value"],
            "discount_amount":  discount_amount,
            "original_amount":  price,
            "final_amount":     0,
            "created_at":       datetime.utcnow(),
            "paid_at":          datetime.utcnow(),
            "free_activation":  True,
            **_lab,
        }
        sub_result = db.subscriptions.insert_one(sub_doc)
        sub_id = str(sub_result.inserted_id)
        # Free activation IS the successful activation — count usage exactly once.
        _mark_discount_used(disc["code"])
        db.stores.update_one({"_id": ObjectId(store_id)}, {"$set": {
            "status":             "waiting_approval",
            "subscription_plan":  plan,
            "subscription_start": from_date,
            "subscription_end":   end_date,
        }})
        invoice_no = f"LS-FREE-{datetime.utcnow().strftime('%Y%m%d')}-{sub_id[-6:].upper()}"
        db.subscriptions.update_one({"_id": sub_result.inserted_id}, {"$set": {"invoice_no": invoice_no}})  # FIX: keep in sync with invoices collection
        store_doc  = db.stores.find_one({"_id": ObjectId(store_id)}, {"store_name": 1}) or {}
        db.invoices.insert_one({
            "invoice_no":      invoice_no,
            "merchant_id":     _mid(m),
            "merchant_name":   m.get("name"),
            "merchant_phone":  m.get("phone"),
            "store_id":        store_id,
            "store_name":      store_doc.get("store_name", ""),
            "plan":            plan,
            "base_price":      price, "gst": 0, "total": 0,
            "original_amount": price,
            "discount_code":   disc["code"],
            "discount_type":   disc["type"],
            "discount_scope":  disc["applies_to"],
            "discount_value":  disc["discount_value"],
            "discount_amount": discount_amount,
            "final_amount":    0,
            "from_date":       from_date,
            "end_date":        end_date,
            "created_at":      datetime.utcnow(),
            **_lab,
        })
        _log_tx(_mid(m), "subscription",
                f"Free plan activated for '{store_doc.get('store_name','')}' — {plan}",
                amount=0, meta={"store_id": store_id, "plan": plan, "invoice": invoice_no})
        return {
            "ok":              True,
            "pay_mode":        "free",
            "subscription_id": sub_id,
            "invoice_no":      invoice_no,
            "amount":          0,
            "amount_display":  0,
            "plan_label":      plans_map[plan]["label"],
            "from_date":       from_date_str,
            "end_date":        end_date.strftime("%Y-%m-%d"),
            "gst_percent":     gst,
            "gst_amount":      0,
            "base_price":      price,
            "merchant_name":   m.get("name"),
            "merchant_phone":  m.get("phone"),
            "store_name":      store.get("store_name"),
            "discount_code":   disc["code"],
            "discount_type":   disc["type"],
            "discount_scope":  disc["applies_to"],
            "discount_value":  disc["discount_value"],
            "discount_amount": discount_amount,
            "original_amount": price,
            **_lab,
        }

    # ── Razorpay integration ──
    rp_configured = (
        RAZORPAY_KEY_ID and
        RAZORPAY_KEY_SECRET and
        RAZORPAY_KEY_ID != "YOUR_RAZORPAY_KEY_ID" and
        RAZORPAY_KEY_SECRET != "YOUR_RAZORPAY_KEY_SECRET"
    )

    rp_order_id = None
    pay_mode    = "manual"   # fallback: admin confirms payment manually
    manual_reason = None
    if ctx:                  # another country: Razorpay only if this currency is enabled; otherwise the manual path, with the reason
        _route = _cc.payment_route(_cur, bool(rp_configured), total_paise)
        manual_reason = _route["manual_reason"]
        if _route["mode"] != "razorpay":
            rp_configured = False

    if rp_configured:
        try:
            rp_res = _razorpay_request(
                "POST", "/v1/orders",
                auth=(RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET),
                json_data={"amount": total_paise, "currency": _cur,
                           "receipt": f"OF_{store_id[:8]}_{plan}",
                           "notes":   {"store_id": store_id, "plan": plan}},
                timeout=8,
            )
            try:
                rp_data = rp_res.json()
            except Exception:
                rp_data = {}
            if "id" in rp_data and ctx and not _cc.gateway_order_matches(rp_data, total_paise, _cur):
                # another country: Razorpay answered with a different amount/currency than OffrO calculated - never hand that order to the app
                pay_mode = "manual"
                manual_reason = "gateway_amount_mismatch"
            elif "id" in rp_data:
                rp_order_id = rp_data["id"]
                pay_mode    = "razorpay"
            else:
                # Razorpay returned error — fall back to manual
                pay_mode = "manual"
        except Exception:
            # All connection attempts failed — fall back to manual silently
            pay_mode = "manual"

    # Insert subscription record
    sub_doc = {
        "store_id":           store_id,
        "merchant_id":        _mid(m),
        "plan":               plan,
        "from_date":          from_date,
        "end_date":           end_date,
        "price":              price,
        "gst":                gst_amt,
        "gst_percent":        gst,
        "total":              total,
        "razorpay_order_id":  rp_order_id,
        "status":             "pending",
        "pay_mode":           pay_mode,
        "discount_code":      disc["code"],
        "discount_type":      disc["type"],
        "discount_scope":     disc["applies_to"],
        "discount_value":     disc["discount_value"],
        "discount_amount":    discount_amount,
        "original_amount":    price,
        # BUG FIX: was storing `total` (GST-INCLUSIVE) here, so "Final
        # Amount" and "Total" always showed the identical number — masking
        # the actual pre-tax discounted subtotal the admin dashboard is
        # supposed to show separately (Final = Original − Discount; GST is
        # calculated on top of Final; Total = Final + GST). `taxable_amount`
        # is exactly that pre-tax discounted subtotal.
        "final_amount":       taxable_amount,
        "created_at":         datetime.utcnow(),
        **_lab,
    }
    sub_result = db.subscriptions.insert_one(sub_doc)

    return {
        "ok":                 True,
        "pay_mode":           pay_mode,
        "subscription_id":    str(sub_result.inserted_id),
        "razorpay_order_id":  rp_order_id,
        "razorpay_key":       RAZORPAY_KEY_ID if rp_configured else None,
        "amount":             total_paise,
        "amount_display":     total,
        **_lab, "manual_reason": manual_reason,
        "plan_label":         plans_map[plan]["label"],
        "from_date":          from_date_str,
        "end_date":           end_date.strftime("%Y-%m-%d"),
        "gst_percent":        gst,
        "gst_amount":         gst_amt,
        "base_price":         price,
        "merchant_name":      m.get("name"),
        "merchant_phone":     m.get("phone"),
        "store_name":         store.get("store_name"),
        # Discount info (Issue 1 fix): previously computed and saved to
        # sub_doc but never returned to the client, so the confirmation
        # screen had no way to display what discount was actually applied.
        "discount_code":      disc["code"],
        "discount_type":      disc["type"],
        "discount_scope":     disc["applies_to"],
        "discount_value":     disc["discount_value"],
        "discount_amount":    discount_amount,
        "original_amount":    price,
    }

@router.post("/subscribe/verify")
def verify_payment(data: dict, m=Depends(get_merchant)):
    order_id   = data.get("razorpay_order_id")
    payment_id = data.get("razorpay_payment_id")
    signature  = data.get("razorpay_signature")
    store_id   = data.get("store_id")
    if not all([order_id, payment_id, signature, store_id]) or not all(isinstance(v, str) for v in (order_id, payment_id, signature, store_id)):
        raise HTTPException(400, "Missing payment fields")

    # Verify Razorpay signature
    if not RAZORPAY_KEY_SECRET:
        raise HTTPException(503, "Payment verification unavailable — Razorpay not configured")
    msg      = f"{order_id}|{payment_id}"
    expected = hmac.new(RAZORPAY_KEY_SECRET.encode(), msg.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        raise HTTPException(400, "Payment signature mismatch")

    mid = _mid(m)
    # The subscription is found by its Razorpay order id AND the authenticated merchant: another merchant's order id (or a replayed
    # payment) is indistinguishable from a missing record.
    sub = db.subscriptions.find_one({"razorpay_order_id": order_id, "merchant_id": mid})
    if not sub or not sub.get("razorpay_order_id") or str(sub["razorpay_order_id"]) != order_id:
        raise HTTPException(404, "Subscription record not found")
    # The store is the one the subscription was created for (the client's store_id is only compared) and must be this merchant's.
    if str(sub.get("store_id") or "") != store_id:
        raise HTTPException(400, "This payment belongs to a different store.")
    try:
        store_oid = ObjectId(store_id)
    except Exception:
        raise HTTPException(400, "Invalid store ID")
    store_chk = db.stores.find_one({"_id": store_oid})
    if not store_chk or str(store_chk.get("merchant_id") or "") != str(mid):
        raise HTTPException(404, "Store not found")
    # IDEMPOTENCY GUARD: already paid → return existing invoice, never double-insert
    if sub.get("status") == "paid":
        existing_inv = db.invoices.find_one({"razorpay_payment_id": sub.get("razorpay_payment_id","")})
        return {
            "message":      "✅ Payment already verified.",
            "invoice_no":   sub.get("invoice_no", existing_inv.get("invoice_no","") if existing_inv else ""),
            "store_status": "waiting_approval",
        }
    if sub.get("status") != "pending":
        raise HTTPException(409, "This subscription is not awaiting payment.")
    # Mode separation: a manual-mode order is never completed by a Razorpay verification, and a zero-payable one never involves Razorpay.
    if sub.get("pay_mode") == "manual":
        raise HTTPException(409, {"code": "manual_payment_pending",
                                  "message": "This subscription is awaiting manual payment confirmation. It cannot be verified as a Razorpay payment."})
    if sub.get("pay_mode") == "free" or _order_payable_is_exactly_zero(sub):
        raise HTTPException(400, "This subscription does not need payment. Use free activation.")

    # Atomic claim: of two concurrent verifications only one moves pending -> paid, creates the invoice and counts the discount.
    claimed = db.subscriptions.update_one({"_id": sub["_id"], "merchant_id": mid, "status": "pending"}, {"$set": {
        "status":             "paid",
        "razorpay_payment_id": payment_id,
        "paid_at":            datetime.utcnow(),
    }})
    if claimed.modified_count != 1:
        cur = db.subscriptions.find_one({"_id": sub["_id"]}) or {}
        return {"message": "✅ Payment already verified.", "invoice_no": cur.get("invoice_no", ""), "store_status": "waiting_approval"}
    # Payment just succeeded — count discount usage exactly once, here.
    _mark_discount_used(sub.get("discount_code"))
    db.stores.update_one({"_id": store_oid, "merchant_id": store_chk.get("merchant_id")}, {"$set": {
        "status":              "waiting_approval",
        "subscription_plan":   sub["plan"],
        "subscription_start":  sub["from_date"],
        "subscription_end":    sub["end_date"],
        "razorpay_payment_id": payment_id,
    }})

    invoice_no = f"LS-{datetime.utcnow().strftime('%Y%m%d')}-{str(sub['_id'])[-6:].upper()}"
    db.subscriptions.update_one({"_id": sub["_id"]}, {"$set": {"invoice_no": invoice_no}})  # FIX: keep in sync with invoices collection
    store_doc  = db.stores.find_one({"_id": ObjectId(store_id)}, {"store_name": 1}) or {}
    db.invoices.insert_one({
        "invoice_no":         invoice_no,
        "merchant_id":        _mid(m),
        "merchant_name":      m.get("name"),
        "merchant_phone":     m.get("phone"),
        "store_id":           store_id,
        "store_name":         store_doc.get("store_name", ""),
        "plan":               sub["plan"],
        "base_price":         sub["price"],
        "original_amount":    sub.get("original_amount", sub["price"]),
        "discount_code":      sub.get("discount_code", ""),
        "discount_type":      sub.get("discount_type"),
        "discount_scope":     sub.get("discount_scope"),
        "discount_value":     sub.get("discount_value", 0),
        "discount_amount":    sub.get("discount_amount", 0),
        "final_amount":       sub.get("final_amount", sub["total"]),
        "gst":                sub["gst"],
        "total":              sub["total"],
        "from_date":          sub["from_date"],
        "end_date":           sub["end_date"],
        "razorpay_payment_id": payment_id,
        "created_at":         datetime.utcnow(),
        **_cc.stamp(sub),
    })

    _log_tx(_mid(m), "subscription",
            f"Subscribed '{store_doc.get('store_name','')}' — {sub['plan']}",
            amount=sub["total"],
            meta={"store_id": store_id, "plan": sub["plan"], "invoice": invoice_no})

    return {
        "message":       "✅ Payment verified! Store pending admin approval.",
        "invoice_no":    invoice_no,
        "store_status":  "waiting_approval",
    }

# ───────────── free-activation / payment-mode guards ─────────────
def _order_payable_is_exactly_zero(rec: dict) -> bool:
    """True ONLY when every server-stored payable figure of a subscription / banner order is exactly 0 and the total is present.
    Anything else - a positive amount, a negative amount, a missing or non-numeric total - is NOT free (fail closed). A stored amount is
    never rounded down to zero: the figures were calculated and rounded on the server when the order was created, and are compared as stored."""
    rec = rec or {}
    if rec.get("total") is None:
        return False
    for key in ("total", "amount_paise", "final_amount", "gst", "gst_amount"):
        val = rec.get(key)
        if val is None:
            continue
        try:
            if float(val) != 0.0:
                return False
        except (TypeError, ValueError):
            return False
    return True


def _payment_required(what: str) -> HTTPException:
    return HTTPException(400, {"code": "payment_required", "message": f"Payment is required for this {what}. It cannot be activated as a free order."})


@router.post("/subscribe/free")
def activate_free_subscription(data: dict, m=Depends(get_merchant)):
    """Activate a subscription whose server-calculated payable amount is EXACTLY ZERO (a 100% discount / a free plan).

    Everything is validated BEFORE any status changes or invoice is written: the subscription must be the authenticated merchant's own,
    its store must be that merchant's store AND the store the subscription was created for (the client's store_id is only compared, never
    trusted), and the amount stored by the server must be exactly zero. A paid subscription can never be activated here."""
    store_id        = str(data.get("store_id") or "").strip()
    subscription_id = str(data.get("subscription_id") or "").strip()
    if not store_id or not subscription_id:
        raise HTTPException(400, "store_id and subscription_id required")
    try:
        sub_oid = ObjectId(subscription_id)
        store_oid = ObjectId(store_id)
    except Exception:
        raise HTTPException(400, "Invalid subscription or store ID")
    mid = _mid(m)

    # 1. the subscription must be THIS merchant's (another merchant's is indistinguishable from a missing one)
    sub = db.subscriptions.find_one({"_id": sub_oid})
    if not sub or not sub.get("merchant_id") or str(sub.get("merchant_id")) != str(mid):
        raise HTTPException(404, "Subscription not found")
    # 2. the store sent must be the store the subscription was created for, and must belong to this merchant
    if str(sub.get("store_id") or "") != store_id:
        raise HTTPException(400, "This subscription belongs to a different store.")
    store = db.stores.find_one({"_id": store_oid})
    if not store or str(store.get("merchant_id") or "") != str(mid):
        raise HTTPException(404, "Store not found")

    # 3. repeat call for a subscription already activated for free: answer with the existing record, create nothing
    if sub.get("status") == "paid" and sub.get("free_activation") and _order_payable_is_exactly_zero(sub):
        return {"message": "✅ Free subscription already activated.", "invoice_no": sub.get("invoice_no", ""),
                "store_status": store.get("status", "waiting_approval"), "already_processed": True}
    if sub.get("status") != "pending":
        raise HTTPException(409, "This subscription is not awaiting activation.")

    # 4. only an exactly-zero payable amount may be activated without payment
    if not _order_payable_is_exactly_zero(sub):
        raise _payment_required("subscription")

    # ---- all validation passed: now (and only now) change anything ----
    now = datetime.utcnow()
    claimed = db.subscriptions.update_one(
        {"_id": sub_oid, "merchant_id": sub.get("merchant_id"), "status": "pending"},
        {"$set": {"status": "paid", "paid_at": now, "free_activation": True}})
    if claimed.modified_count != 1:                      # a concurrent request activated it first: never a second invoice
        cur = db.subscriptions.find_one({"_id": sub_oid}) or {}
        return {"message": "✅ Free subscription already activated.", "invoice_no": cur.get("invoice_no", ""),
                "store_status": "waiting_approval", "already_processed": True}
    # This IS the activation for this subscription — count usage exactly once.
    _mark_discount_used(sub.get("discount_code"))
    db.stores.update_one({"_id": store_oid, "merchant_id": store.get("merchant_id")}, {"$set": {
        "status":             "waiting_approval",
        "subscription_plan":  sub["plan"],
        "subscription_start": sub["from_date"],
        "subscription_end":   sub["end_date"],
    }})

    invoice_no = f"LS-FREE-{now.strftime('%Y%m%d')}-{str(sub['_id'])[-6:].upper()}"
    db.subscriptions.update_one({"_id": sub["_id"]}, {"$set": {"invoice_no": invoice_no}})  # FIX: keep in sync with invoices collection
    db.invoices.insert_one({
        "invoice_no":      invoice_no,
        "merchant_id":     mid,
        "merchant_name":   m.get("name"),
        "merchant_phone":  m.get("phone"),
        "store_id":        store_id,
        "store_name":      store.get("store_name", ""),
        "plan":            sub["plan"],
        "base_price":      sub.get("price", 0),
        "original_amount": sub.get("original_amount", sub.get("price", 0)),
        "discount_code":   sub.get("discount_code", ""),
        "discount_type":   sub.get("discount_type"),
        "discount_scope":  sub.get("discount_scope"),
        "discount_value":  sub.get("discount_value", 0),
        "discount_amount": sub.get("discount_amount", 0),
        "final_amount":    0,
        "gst":             0,
        "total":           0,
        "from_date":       sub["from_date"],
        "end_date":        sub["end_date"],
        "created_at":      now,
        **_cc.stamp(sub),
    })
    _log_tx(mid, "subscription",
            f"Free plan activated for '{store.get('store_name','')}' — {sub['plan']}",
            amount=0,
            meta={"store_id": store_id, "plan": sub["plan"]})

    return {
        "message":       "✅ Free subscription activated! Store pending admin approval.",
        "invoice_no":    invoice_no,
        "store_status":  "waiting_approval",
    }

# ───────────── Pay by Reward Points (Store subscriptions only) ─────────────
# Reuses the existing Rewards system: the balance is accounts.visit_points + pool_points (the same balance the Rewards screen and the
# gift-voucher redemption use; pool points are spent first, exactly like a voucher) and every movement is written to the existing
# `point_transactions` ledger that Recent Activity reads. Activation is the EXISTING zero-payment path (activate_free_subscription):
# no Razorpay order, no recurring mandate, no gateway call and no invented payment id.
#
# Safety without multi-document transactions (they need a replica set):
#   * ONE request per store at a time: a lock document whose _id is the store (the _id is always unique, no index needed) with a lease, so a
#     crashed request cannot block the store for long. Different request ids for the same store can therefore never run together.
#   * The deduction is ONE atomic compare-and-set on the account that also records points_spends.<subscription id> = {pool, visit}. That
#     makes the deduction idempotent, tells a recovery exactly what to give back, and makes the reversal idempotent.
#   * A subscription is only reported successful once the store is activated AND the invoice exists AND `points_activation_done` is set.
#     Every step after the status change is repeatable, so an interrupted request is completed (never reversed once it is paid) by the
#     retry with the same request id or by the recovery that runs at the start of the merchant's next points request.
#   * Required unique indexes are created at startup; a request is refused (503, nothing deducted) if they do not exist.
import logging as _logging
import uuid as _uuid

_plog = _logging.getLogger("offro.points")
_POINTS_SOURCE = "STORE_SUBSCRIPTION"
_POINTS_REVERSAL_SOURCE = "STORE_SUBSCRIPTION_REVERSAL"
_POINTS_LEASE_SECONDS = 120
_points_indexes_ok = False


def _pts_err(status: int, code: str, message: str, **extra):
    raise HTTPException(status, {"code": code, "message": message, **extra})


def ensure_points_indexes():
    """Create the unique indexes duplicate protection relies on. Raises when they cannot be created."""
    global _points_indexes_ok
    db.subscriptions.create_index([("points_request_key", 1)], unique=True, sparse=True, name="subscriptions_points_request_key")
    db.point_transactions.create_index([("points_tx_key", 1)], unique=True, sparse=True, name="point_tx_points_key")
    _points_indexes_ok = True


def ensure_points_indexes_safe() -> bool:
    try:
        ensure_points_indexes()
        return True
    except Exception as e:
        _plog.error("points-subscribe indexes NOT created (%s); points payments stay refused until they exist", type(e).__name__)
        return False


def _require_points_indexes():
    """Fail closed: without the unique indexes no points are touched. Creation is attempted only until it has succeeded once."""
    if _points_indexes_ok:
        return
    if not ensure_points_indexes_safe():
        _pts_err(503, "points_unavailable", "Paying with reward points is temporarily unavailable. No points were used.")


def _is_dup(e: Exception) -> bool:
    return "duplicate" in str(e).lower() or "E11000" in str(e)


def _points_try_lock(store_id: str, request_id: str):
    """-> lock token, or None when another request holds this store's lock (and its lease has not expired)."""
    now = datetime.utcnow()
    token = _uuid.uuid4().hex
    doc = {"token": token, "request_id": request_id, "acquired_at": now, "lease_until": now + timedelta(seconds=_POINTS_LEASE_SECONDS)}
    key = f"points:{store_id}"
    try:
        db.points_locks.insert_one({"_id": key, **doc})
        return token
    except Exception as e:
        if not _is_dup(e):
            raise
    r = db.points_locks.update_one({"_id": key, "lease_until": {"$lt": now}}, {"$set": doc})    # take over an expired (crashed) holder
    return token if r.modified_count == 1 else None


def _points_unlock(store_id: str, token):
    if not token:
        return
    try:
        db.points_locks.delete_one({"_id": f"points:{store_id}", "token": token})
    except Exception:
        _plog.warning("could not release the points lock for store %s (it expires on its own)", store_id)


def _points_balance(acct_id) -> tuple:
    a = db.accounts.find_one({"_id": acct_id}) or {}
    return a, int(a.get("visit_points") or 0), int(a.get("pool_points") or 0)


def _points_has_spend(acct_id, sid: str) -> bool:
    return bool(((db.accounts.find_one({"_id": acct_id}) or {}).get("points_spends") or {}).get(sid))


def _points_spend(acct_id, sid: str, required: int):
    """One atomic deduction. -> ('done'|'already', pool, visit) or ('insufficient'|'busy', 0, 0)."""
    key = f"points_spends.{sid}"
    for _ in range(6):
        a = db.accounts.find_one({"_id": acct_id}) or {}
        prior = (a.get("points_spends") or {}).get(sid)
        if prior:
            return "already", int(prior.get("pool", 0)), int(prior.get("visit", 0))
        raw_v, raw_p = a.get("visit_points"), a.get("pool_points")
        v, p = int(raw_v or 0), int(raw_p or 0)
        if v + p < required:
            return "insufficient", 0, 0
        take_pool = min(p, required)
        take_visit = required - take_pool
        flt = {"_id": acct_id, key: {"$exists": False},
               "visit_points": raw_v if raw_v is not None else {"$exists": False},
               "pool_points": raw_p if raw_p is not None else {"$exists": False}}
        inc = {}
        if take_visit: inc["visit_points"] = -take_visit
        if take_pool: inc["pool_points"] = -take_pool
        upd = {"$set": {key: {"pool": take_pool, "visit": take_visit, "at": datetime.utcnow()}}}
        if inc: upd["$inc"] = inc
        if db.accounts.update_one(flt, upd).modified_count == 1:
            return "done", take_pool, take_visit
    return "busy", 0, 0


def _points_restore(acct_id, sid: str) -> bool:
    """Give back exactly what this subscription took, once (the spend record is removed in the same write)."""
    key = f"points_spends.{sid}"
    a = db.accounts.find_one({"_id": acct_id}) or {}
    rec = (a.get("points_spends") or {}).get(sid)
    if not rec:
        return False
    inc = {}
    if int(rec.get("visit", 0)): inc["visit_points"] = int(rec["visit"])
    if int(rec.get("pool", 0)): inc["pool_points"] = int(rec["pool"])
    upd = {"$unset": {key: ""}}
    if inc: upd["$inc"] = inc
    return db.accounts.update_one({"_id": acct_id, key: {"$exists": True}}, upd).modified_count == 1


def _points_ledger(acct_id, sub: dict, *, kind: str, now: datetime):
    """The Recent Activity / Rewards ledger entry (one per subscription and kind: a retry never duplicates it)."""
    sid = str(sub["_id"])
    pts = int(sub.get("points_redeemed") or 0)
    label = f"{sub.get('plan_label') or sub.get('plan')} Store Subscription"
    base = {"user_id": str(acct_id), "points": pts, "subscription_id": sid, "store_id": sub.get("store_id"),
            "store_name": sub.get("store_name", ""), "merchant_id": sub.get("merchant_id"), "plan": sub.get("plan"),
            "created_at": now, "date": now.strftime("%Y-%m-%d")}
    if kind == "redeem":
        doc = {**base, "type": "debit", "entry_type": "REDEEMED", "title": "Store Subscription", "description": label, "note": label,
               "source": _POINTS_SOURCE, "status": "REDEEMED", "points_tx_key": f"redeem:{sid}"}
    else:
        doc = {**base, "type": "credit", "entry_type": "REVERSAL", "title": "Store Subscription Reversal",
               "description": f"{label} (reversed)", "note": f"{label} (reversed)", "source": _POINTS_REVERSAL_SOURCE,
               "status": "REVERSAL", "points_tx_key": f"reversal:{sid}"}
    db.point_transactions.update_one({"points_tx_key": doc["points_tx_key"]}, {"$setOnInsert": doc}, upsert=True)
    if kind == "reversal":
        db.point_transactions.update_one({"points_tx_key": f"redeem:{sid}"}, {"$set": {"status": "REVERSED", "reversed_at": now}})


def _points_reverse(acct_id, sub: dict, reason: str) -> bool:
    """Activation never happened: return the points (exactly once), log the reversal, close the subscription as failed.
    Idempotent and resumable (status `reversing` marks an interrupted reversal). Returns True only when the outcome is certain;
    a subscription that is already paid is never reversed here (it is completed instead)."""
    sid = str(sub["_id"])
    cur = db.subscriptions.find_one({"_id": sub["_id"]}) or {}
    if cur.get("status") == "paid":
        return False
    if cur.get("points_status") != "reversed":
        db.subscriptions.update_one({"_id": sub["_id"], "status": {"$ne": "paid"}}, {"$set": {"points_status": "reversing"}})
    restored = _points_restore(acct_id, sid)
    had_redeem_row = db.point_transactions.find_one({"points_tx_key": f"redeem:{sid}"}) is not None
    interrupted = cur.get("points_status") in ("reversing", "reversed")
    now = datetime.utcnow()
    if restored or had_redeem_row or interrupted:
        merged = {**cur, **sub}
        if not had_redeem_row:
            _points_ledger(acct_id, merged, kind="redeem", now=now)     # the spend happened but its ledger row was never written
        _points_ledger(acct_id, merged, kind="reversal", now=now)
    db.subscriptions.update_one({"_id": sub["_id"], "status": {"$ne": "paid"}}, {"$set": {
        "status": "failed", "payment_status": "FAILED", "points_status": "reversed" if (restored or had_redeem_row or interrupted) else "not_deducted",
        "points_failure": str(reason)[:200], "points_reversed_at": now}})
    return True


def _points_result(sub: dict, store: dict, *, already: bool = False) -> dict:
    out = {
        "ok": True, "pay_mode": "reward_points", "payment_method": "REWARD_POINTS", "subscription_id": str(sub["_id"]),
        "invoice_no": sub.get("invoice_no", ""), "points_redeemed": int(sub.get("points_redeemed") or 0), "amount": 0,
        "amount_display": 0, "gateway_amount": 0, "plan_label": sub.get("plan_label"), "store_name": store.get("store_name"),
        "from_date": sub["from_date"].strftime("%Y-%m-%d"), "end_date": sub["end_date"].strftime("%Y-%m-%d"),
        "store_status": "waiting_approval", "message": "Store subscription activated using reward points.",
    }
    if already:
        out["already_processed"] = True
    return out


def _points_complete(m: dict, sub_id) -> dict:
    """Make a PAID points subscription fully activated: store fields, invoice, payment record. Every step is repeatable, nothing is
    done twice, and `points_activation_done` is set only after all of them are verified. Raises if a step fails."""
    sub = db.subscriptions.find_one({"_id": sub_id}) or {}
    if sub.get("points_activation_done"):
        return sub
    if sub.get("status") != "paid":
        raise RuntimeError("subscription is not paid")
    sid = str(sub["_id"])
    mid = sub["merchant_id"]
    store_oid = ObjectId(sub["store_id"])
    st = db.stores.find_one({"_id": store_oid, "merchant_id": mid})
    if not st:
        raise RuntimeError("store not found")
    if not (st.get("subscription_plan") == sub["plan"] and st.get("subscription_start") == sub["from_date"]
            and st.get("subscription_end") == sub["end_date"]):
        db.stores.update_one({"_id": store_oid, "merchant_id": mid}, {"$set": {
            "status": "waiting_approval", "subscription_plan": sub["plan"],
            "subscription_start": sub["from_date"], "subscription_end": sub["end_date"]}})
    paid_at = sub.get("paid_at") or datetime.utcnow()
    inv_no = sub.get("invoice_no") or f"LS-FREE-{paid_at.strftime('%Y%m%d')}-{sid[-6:].upper()}"
    pts = int(sub.get("points_redeemed") or 0)
    inv_doc = {
        "invoice_no": inv_no, "merchant_id": mid, "merchant_name": m.get("name"), "merchant_phone": m.get("phone"),
        "store_id": str(sub["store_id"]), "store_name": st.get("store_name", ""), "plan": sub["plan"],
        "base_price": sub.get("price", 0), "original_amount": sub.get("original_amount", sub.get("price", 0)),
        "discount_code": "", "discount_type": None, "discount_scope": None, "discount_value": 0, "discount_amount": 0,
        "final_amount": 0, "gst": 0, "total": 0, "from_date": sub["from_date"], "end_date": sub["end_date"],
        "created_at": paid_at, **_cc.stamp(sub)}
    db.invoices.update_one({"invoice_no": inv_no}, {"$setOnInsert": inv_doc}, upsert=True)
    db.invoices.update_one({"invoice_no": inv_no}, {"$set": {"payment_method": "REWARD_POINTS", "gateway_amount": 0, "points_redeemed": pts}})
    if not db.invoices.find_one({"invoice_no": inv_no}):
        raise RuntimeError("invoice missing")
    db.subscriptions.update_one({"_id": sub["_id"]}, {"$set": {
        "invoice_no": inv_no, "pay_mode": "reward_points", "payment_method": "REWARD_POINTS", "gateway_amount": 0,
        "payment_status": "SUCCESS", "points_status": "redeemed", "points_redeemed_at": datetime.utcnow(), "points_activation_done": True}})
    _log_tx(mid, "subscription", f"Store subscription paid with {pts} reward points — {sub['plan']}", amount=0,
            meta={"store_id": str(sub["store_id"]), "plan": sub["plan"], "points": pts, "payment_method": "REWARD_POINTS"})
    return db.subscriptions.find_one({"_id": sub["_id"]})


def _points_finish(m: dict, acct_id, sub: dict, store: dict) -> dict:
    """The deduction is recorded: activate through the existing zero-payment path, then make sure every step really happened.
    Pending + activation failed -> the points are returned (409, certain). Paid but incomplete -> completed, never reversed.
    Anything uncertain is a 500 that keeps the points held; the same request id (or recovery) finishes it."""
    cur = db.subscriptions.find_one({"_id": sub["_id"]}) or {}
    if cur.get("status") == "failed":
        _pts_err(409, "points_failed", "This request did not complete and no points were used. Please try again.")
    if cur.get("status") == "pending":
        err = None
        try:
            activate_free_subscription({"store_id": str(cur["store_id"]), "subscription_id": str(cur["_id"])}, m)
        except Exception as e:                                              # includes HTTPException from the activation path
            err = e
            _plog.warning("points activation raised for %s: %r", cur["_id"], e)
        cur = db.subscriptions.find_one({"_id": sub["_id"]}) or {}
        if cur.get("status") != "paid":
            try:
                certain = _points_reverse(acct_id, cur, repr(err))
            except Exception:
                _plog.exception("points reversal failed for %s", cur.get("_id"))
                certain = False
            if certain:
                _pts_err(409, "points_activation_failed", "We could not activate your subscription, so no points were used. Please try again.")
            _pts_err(500, "points_processing_error", "Your payment is still being processed. Please try again to confirm; points are never taken twice.")
    try:
        done = _points_complete(m, sub["_id"])
    except Exception:
        _plog.exception("points activation could not be completed for %s", sub.get("_id"))
        _pts_err(500, "points_processing_error", "Your payment is still being processed. Please try again to confirm; points are never taken twice.")
    return _points_result(done, store)


def _points_recover(m: dict, acct_id, sub: dict) -> str:
    """Finish or undo ONE stranded points subscription (caller holds its store's lock). Never deducts new points."""
    store = db.stores.find_one({"_id": ObjectId(sub["store_id"])}) or {}
    st, ps = sub.get("status"), sub.get("points_status")
    if st == "paid":
        if sub.get("points_activation_done"):
            return "nothing"
        _points_complete(m, sub["_id"])
        return "completed"
    if st != "pending":
        return "nothing"
    if ps == "reversing" or not _points_has_spend(acct_id, str(sub["_id"])):
        _points_reverse(acct_id, sub, "recovery")
        return "reversed"
    try:
        _points_finish(m, acct_id, sub, store)
        return "completed"
    except HTTPException:
        cur = db.subscriptions.find_one({"_id": sub["_id"]}) or {}
        return "completed" if cur.get("status") == "paid" else "reversed" if cur.get("status") == "failed" else "error"


def _points_stranded(mid, store_id=None) -> list:
    q = {"merchant_id": mid, "pay_mode": "reward_points",
         "$or": [{"status": "pending"}, {"status": "paid", "points_activation_done": {"$ne": True}}]}
    if store_id:
        q["store_id"] = store_id
    return list(db.subscriptions.find(q).limit(10))


def _points_recover_merchant(m: dict, acct_id, held_store_id: str, skip_id=None) -> list:
    """Recovery that runs at the start of a points request: this store's stranded subscriptions under the lock already held, and the
    merchant's other stores' under their own lock (skipped when that store is busy). A failure here never blocks the request."""
    outcomes = []
    for sub in _points_stranded(_mid(m)):
        if skip_id is not None and sub["_id"] == skip_id:
            continue
        sstore = str(sub["store_id"])
        token = None
        try:
            if sstore != held_store_id:
                token = _points_try_lock(sstore, "recovery")
                if not token:
                    continue
            res = _points_recover(m, acct_id, sub)
            if sstore == held_store_id:
                outcomes.append(res)
        except Exception:
            _plog.exception("points recovery failed for %s", sub.get("_id"))
        finally:
            if token:
                _points_unlock(sstore, token)
    return outcomes


def _points_process(data: dict, m: dict, store: dict, acct_id, store_id: str, plan: str, from_date: datetime, request_id: str, mid) -> dict:
    key = f"{mid}:{request_id}"
    prior = db.subscriptions.find_one({"points_request_key": key})
    if prior:
        if str(prior.get("store_id")) != store_id or prior.get("plan") != plan:
            _pts_err(409, "request_id_reused", "This request id was already used for a different payment.")
        if prior.get("status") == "paid" and prior.get("points_activation_done"):
            return _points_result(prior, store, already=True)                  # lost response: the same result, no second deduction
        if prior.get("status") == "failed":
            _pts_err(409, "points_failed", "This request did not complete and no points were used. Please try again.")
        if prior.get("status") == "pending":
            if prior.get("points_status") == "reversing":
                _points_reverse(acct_id, prior, "retry")
                _pts_err(409, "points_activation_failed", "We could not activate your subscription, so no points were used. Please try again.")
            outcome, _pool, _visit = _points_spend(acct_id, str(prior["_id"]), int(prior.get("points_redeemed") or 0))   # idempotent resume
            if outcome in ("insufficient", "busy"):
                _points_reverse(acct_id, prior, outcome)
                _pts_err(409, "points_changed", "Your available reward points have changed. Please refresh and try again.")
            _points_ledger(acct_id, prior, kind="redeem", now=datetime.utcnow())
            db.subscriptions.update_one({"_id": prior["_id"], "status": "pending"}, {"$set": {"points_status": "deducted"}})
        return _points_finish(m, acct_id, prior, store)

    # an earlier, interrupted points payment of this merchant: finish or undo it first
    if "completed" in _points_recover_merchant(m, acct_id, store_id):
        _pts_err(409, "points_recovered", "Your previous reward points payment has now been completed for this store.")

    ctx = _cc.resolve(m)
    if ctx:
        plans_map = {p["id"]: p for p in ctx["prices"]["store_plans"] if p["configured"] and p["active"]}
        gst = ctx["tax_percent"]
    else:
        doc = db.pricing.find_one({}) or {}
        gst = doc.get("gst_percent", 18)
        plans_map = {p["id"]: p for p in doc.get("plans", [
            {"id": "1month", "label": "1 Month", "price": 499}, {"id": "3months", "label": "3 Months", "price": 1299},
            {"id": "6months", "label": "6 Months", "price": 2299}, {"id": "12months", "label": "12 Months", "price": 3999}])}
    if plan not in plans_map:
        raise HTTPException(400, "Invalid plan")
    required = _plan_points(plans_map[plan].get("points_required"))
    if required <= 0:
        _pts_err(409, "points_not_available", "This plan cannot be paid with reward points.")

    _a, v, p = _points_balance(acct_id)
    available = v + p
    for k, now_val in (("expected_required", required), ("expected_available", available)):
        if data.get(k) is not None:
            try:
                if int(data[k]) != now_val:
                    _pts_err(409, "points_changed", "Your available reward points have changed. Please refresh and try again.",
                             required_points=required, available_points=available)
            except (TypeError, ValueError):
                _pts_err(400, "invalid_expected_points", "Invalid points values.")
    if available < required:
        _pts_err(409, "insufficient_points", f"You need {required - available} more points to subscribe using rewards.",
                 required_points=required, available_points=available, shortfall=required - available)

    now = datetime.utcnow()
    end_date = from_date + timedelta(days=plan_days(plan))
    sub_doc = {
        "store_id": store_id, "merchant_id": mid, "plan": plan, "plan_label": plans_map[plan].get("label"),
        "store_name": store.get("store_name", ""), "from_date": from_date, "end_date": end_date,
        "price": 0, "gst": 0, "gst_percent": gst, "total": 0, "status": "pending", "pay_mode": "reward_points",
        "payment_method": "REWARD_POINTS", "gateway_amount": 0, "payment_status": "PENDING",
        "discount_code": None, "discount_type": None, "discount_scope": None, "discount_value": 0, "discount_amount": 0,
        "original_amount": 0, "final_amount": 0, "points_redeemed": required, "points_status": "reserved",
        "points_request_id": request_id, "points_request_key": key, "created_at": now, **_cc.labels(ctx),
    }
    try:
        ins = db.subscriptions.insert_one(sub_doc)
    except Exception as e:
        if _is_dup(e):
            _pts_err(409, "points_in_progress", "Your reward points payment is already being processed.")
        raise
    sub_doc["_id"] = ins.inserted_id
    outcome, pool, visit = _points_spend(acct_id, str(ins.inserted_id), required)
    if outcome != "done":
        db.subscriptions.update_one({"_id": ins.inserted_id}, {"$set": {"status": "failed", "payment_status": "FAILED",
                                                                      "points_status": "not_deducted"}})
        _pts_err(409, "points_changed", "Your available reward points have changed. Please refresh and try again.")
    db.subscriptions.update_one({"_id": ins.inserted_id}, {"$set": {"points_status": "deducted", "points_from_pool": pool,
                                                                  "points_from_visit": visit}})
    sub_doc.update({"points_status": "deducted"})
    _points_ledger(acct_id, sub_doc, kind="redeem", now=now)
    return _points_finish(m, acct_id, sub_doc, store)


@router.post("/subscribe/points")
def subscribe_with_points(data: dict, m=Depends(get_merchant)):
    """Pay for a STORE subscription with Reward Points (no cash, no discount code, no recurring mandate)."""
    store_id = str(data.get("store_id") or "").strip()
    plan = str(data.get("plan") or "").strip()
    from_date_str = str(data.get("from_date") or "").strip()
    request_id = str(data.get("request_id") or "").strip()
    if not store_id or not plan or not from_date_str:
        raise HTTPException(400, "store_id, plan, from_date required")
    if not (8 <= len(request_id) <= 64) or not re.fullmatch(r"[A-Za-z0-9_\-]+", request_id):
        _pts_err(400, "request_id_required", "A request id (8-64 letters, digits, - or _) is required.")
    if data.get("discount_code"):
        _pts_err(400, "points_no_discount", "A discount code cannot be used together with Reward Points.")
    if data.get("mandate") or data.get("recurring"):
        _pts_err(400, "points_no_recurring", "A recurring payment cannot be used together with Reward Points.")
    try:
        store_oid = ObjectId(store_id)
        from_date = datetime.strptime(from_date_str, "%Y-%m-%d")
    except Exception:
        raise HTTPException(400, "Invalid store or start date")
    mid = _mid(m)
    store = db.stores.find_one({"_id": store_oid, "merchant_id": mid})
    if not store:
        raise HTTPException(404, "Store not found")
    acct_id = m.get("_id")
    if not db.accounts.find_one({"_id": acct_id}):
        _pts_err(409, "no_rewards_account", "Reward Points are not available for this account.")
    _require_points_indexes()
    token = _points_try_lock(store_id, request_id)
    if not token:
        _pts_err(409, "points_in_progress", "Your reward points payment for this store is already being processed.")
    try:
        return _points_process(data, m, store, acct_id, store_id, plan, from_date, request_id, mid)
    finally:
        _points_unlock(store_id, token)


# ───────────── invoices ─────────────

@router.get("/invoices")
def my_invoices(m=Depends(get_merchant)):
    result = []
    merchant_id = _mid(m)
    merchant_phone = str(m.get("phone", ""))
    inv_query = {"$or": [{"merchant_id": merchant_id}, {"merchant_phone": merchant_phone}]}                 if merchant_phone else {"merchant_id": merchant_id}
    for inv in db.invoices.find(inv_query).sort("created_at", -1):
        fd = inv.get("from_date"); ed = inv.get("end_date")
        result.append({
            "invoice_no":  inv.get("invoice_no"),
            "store_name":  inv.get("store_name"),
            "plan":        inv.get("plan"),
            "total":       inv.get("total"),
            "gst":             inv.get("gst"),
            "base_price":      inv.get("base_price"),
            "original_amount": inv.get("original_amount", inv.get("base_price", 0)),
            "discount_code":   inv.get("discount_code", ""),
            "discount_amount": inv.get("discount_amount", 0),
            "final_amount":    inv.get("final_amount",  inv.get("base_price", 0)),
            "from_date":       fd.strftime("%d %b %Y") if isinstance(fd, datetime) else str(fd or ""),
            "end_date":        ed.strftime("%d %b %Y") if isinstance(ed, datetime) else str(ed or ""),
            "created_at":      inv["created_at"].strftime("%d %b %Y") if inv.get("created_at") else "",
            **_cc.stamp(inv),
        })
    return result

# ───────────── transaction history ─────────────

@router.get("/transactions")
def my_transactions(m=Depends(get_merchant)):
    result = []
    for tx in db.merchant_transactions.find({"merchant_id": _mid(m)}).sort("created_at", -1).limit(100):
        result.append({
            "type":        tx.get("type"),
            "description": tx.get("description"),
            "amount":      tx.get("amount", 0),
            "meta":        tx.get("meta", {}),
            "date":        tx["created_at"].strftime("%d %b %Y %H:%M") if tx.get("created_at") else "",
        })
    return result



# ───────────── deals ─────────────

@router.get("/deals")
def my_deals(m=Depends(get_merchant)):
    merchant_id = _mid(m)
    result = []
    for d in db.deals.find({"merchant_id": merchant_id}).sort("created_at", -1):
        store = db.stores.find_one({"_id": ObjectId(d.get("store_id", ""))}) if d.get("store_id") else None
        result.append({
            "_id": str(d["_id"]),
            "store_name": store.get("store_name") if store else "Unknown",
            "store_id": d.get("store_id"),
            "title": d.get("title"),
            "discount": d.get("discount"),
            "category": d.get("category"),
            "description": d.get("description"),
            "start_date": d.get("start_date"),
            "end_date": d.get("end_date"),
            "status": d.get("status", "active"),
            # Item 3: needed so the Edit Deal form can prefill the existing
            # image as a preview (requirement: "editing an existing Deal
            # should show the existing image").
            "image_url": d.get("image_url", ""),
        })
    return result

@router.post("/deals")
def create_deal(data: dict, m=Depends(get_merchant)):
    merchant_id = _mid(m)
    store_id = data.get("store_id")
    if not store_id:
        raise HTTPException(400, "store_id required")
    store = db.stores.find_one({"_id": ObjectId(store_id), "merchant_id": merchant_id})
    if not store:
        raise HTTPException(403, "Store not found or not yours")
    if store.get("status") != "active":
        raise HTTPException(400, "Store must be active to add deals")
    # Item 3 (Add Deal image upload): reuse the SAME Cloudinary upload helper
    # already used for banners/vouchers/products — no separate image storage
    # system. Treated as optional (the truncated requirements text never
    # specified mandatory/optional, so this follows the existing Standard
    # Product pattern's leniency rather than inventing a hard requirement).
    deal_image_url = _cloudinary_upload((data.get("image_url") or "").strip(), folder="offro/deals")
    deal = {
        "merchant_id": merchant_id,
        "store_id": store_id,
        "title": data.get("title", ""),
        "discount": data.get("discount", 0),
        "category": data.get("category", ""),
        "description": data.get("description", ""),
        "start_date": data.get("start_date", ""),
        "end_date": data.get("end_date", ""),
        "image_url": deal_image_url,
        "status": "active",
        "created_at": datetime.utcnow(),
    }
    result = db.deals.insert_one(deal)
    # Update store discount_percent for user app display
    db.stores.update_one({"_id": ObjectId(store_id)}, {"$set": {"discount_percent": deal["discount"]}})
    return {"message": "Deal added", "deal_id": str(result.inserted_id)}

@router.put("/deals/{deal_id}")
def update_deal(deal_id: str, data: dict, m=Depends(get_merchant)):
    """Edit an existing deal. Validates end_date against store subscription_end."""
    merchant_id = _mid(m)
    existing = db.deals.find_one({"_id": ObjectId(deal_id), "merchant_id": merchant_id})
    if not existing:
        raise HTTPException(404, "Deal not found or not yours")

    store_id = data.get("store_id", existing.get("store_id", ""))
    store = db.stores.find_one({"_id": ObjectId(store_id), "merchant_id": merchant_id})
    if not store:
        raise HTTPException(403, "Store not found or not yours")

    # Validate end_date doesn't exceed store subscription_end
    end_date = data.get("end_date", "")
    if end_date:
        sub_end = store.get("subscription_end")
        if sub_end:
            # Parse sub_end (datetime or string)
            sub_end_dt = None
            if isinstance(sub_end, datetime):
                sub_end_dt = sub_end
            else:
                sub_end_str = str(sub_end).strip()
                for fmt in ("%Y-%m-%d", "%d %b %Y", "%d-%m-%Y"):
                    try:
                        sub_end_dt = datetime.strptime(sub_end_str, fmt)
                        break
                    except Exception:
                        pass
            # Parse end_date
            end_dt = None
            for fmt in ("%Y-%m-%d", "%d %b %Y", "%d-%m-%Y"):
                try:
                    end_dt = datetime.strptime(end_date, fmt)
                    break
                except Exception:
                    pass
            if sub_end_dt and end_dt and end_dt > sub_end_dt:
                raise HTTPException(400, "Deal end date cannot exceed store subscription end date (" + sub_end_dt.strftime("%d %b %Y") + ")")

    # Item 3: merchant should be able to replace the image, and editing a
    # deal without touching the image must not wipe it. Flutter always
    # resends the current value (existing image or newly picked one), but
    # this falls back to the stored image if the field is ever omitted —
    # same defensive "preserve on absence" pattern the other fields above
    # already use for update_deal.
    raw_image = data.get("image_url", None)
    if raw_image is None:
        deal_image_url = existing.get("image_url", "")
    else:
        deal_image_url = _cloudinary_upload((raw_image or "").strip(), folder="offro/deals")

    update_fields = {
        "title":       data.get("title", existing.get("title", "")),
        "discount":    data.get("discount", existing.get("discount", 0)),
        "category":    data.get("category", existing.get("category", "")),
        "description": data.get("description", existing.get("description", "")),
        "start_date":  data.get("start_date", existing.get("start_date", "")),
        "end_date":    end_date or existing.get("end_date", ""),
        "store_id":     store_id,
        "image_url":    deal_image_url,
    }
    db.deals.update_one({"_id": ObjectId(deal_id)}, {"$set": update_fields})
    # Update store discount_percent for user app display
    db.stores.update_one({"_id": ObjectId(store_id)}, {"$set": {"discount_percent": update_fields["discount"]}})
    return {"message": "Deal updated"}


@router.delete("/deals/{deal_id}")
def delete_deal(deal_id: str, m=Depends(get_merchant)):
    merchant_id = _mid(m)
    db.deals.delete_one({"_id": ObjectId(deal_id), "merchant_id": merchant_id})
    return {"message": "Deal deleted"}


# ───────────── terms (public read) ─────────────

@router.get("/terms")
def merchant_terms(lang: str = ""):
    doc = db.terms.find_one({"type": "merchant"}) or {}
    if lang and doc.get("content"):      # optional ?lang=: the published translation when there is one, otherwise the same English text
        from services import legal_documents as _ld
        return _ld.localize("merchant_terms", doc["content"], lang)
    return {"content": doc.get("content", "Merchant terms and conditions will be posted here.")}

@router.post("/accept-terms")
def accept_merchant_terms(data: dict, m=Depends(get_merchant)):
    """Store merchant terms acceptance — version + timestamp."""
    version = data.get("version", "1.0")
    db.accounts.update_one({"_id": m["_id"]}, {"$set": {
        "merchant_terms_accepted": True,
        "merchant_terms_version": version,
        "merchant_terms_accepted_at": datetime.utcnow().isoformat(),
    }})
    return {"ok": True, "message": "Merchant terms accepted."}

# ───────────── subscriptions list ─────────────

@router.get("/subscriptions")
def my_subscriptions(m=Depends(get_merchant)):
    result = []
    # Query by merchant_id OR by phone (unified auth — both fields may exist)
    merchant_id = _mid(m)
    merchant_phone = str(m.get("phone", ""))
    query = {"$or": [{"merchant_id": merchant_id}, {"merchant_phone": merchant_phone}]}
    for s in db.subscriptions.find(query).sort("created_at", -1):
        fd = s.get("from_date"); ed = s.get("end_date")
        store_doc = {}
        try: store_doc = db.stores.find_one({"_id": ObjectId(s.get("store_id",""))}, {"store_name":1}) or {}
        except: pass
        result.append({
            "store_name": store_doc.get("store_name", s.get("store_id","")),
            "plan":       s.get("plan"),
            "total":      s.get("total"),
            "status":     s.get("status"),
            "from_date":  fd.strftime("%d %b %Y") if isinstance(fd, datetime) else str(fd or ""),
            "end_date":   ed.strftime("%d %b %Y") if isinstance(ed, datetime) else str(ed or ""),
        })
    return result


# =================== UPDATE MERCHANT PROFILE ===================
@router.put("/profile")
def update_merchant_profile(data: dict, m=Depends(get_merchant)):
    allowed = ["profile_image", "name"]
    update = {k: v for k, v in data.items() if k in allowed}
    if not update:
        raise HTTPException(400, "Nothing to update")
    db.accounts.update_one({"_id": m["_id"]}, {"$set": update})
    # SYNC: also update legacy merchants collection so get_merchant() fallback
    # returns the updated profile_image (fixes profile image disappearing bug)
    mid = _mid(m)
    db.merchants.update_one(
        {"_id": m["_id"]},
        {"$set": update}
    )
    return {"ok": True}


# ═══════════════════════════════════════════════════════════════════════════════
# MERCHANT BANNERS — self-service banner ordering
# ═══════════════════════════════════════════════════════════════════════════════

def _pricing_doc():
    return db.pricing.find_one({}) or {}

# ── GET /merchant/banners  ──────────────────────────────────────────────────
def _banner_parse_any_date(val):
    """PERMANENT FIX: robustly parse a banner end_date that may be stored as
    ISO ('2026-08-02' / '2026-08-02T00:00:00') OR as '%d %b %Y' (e.g. '02 Aug 2026').
    Returns a naive datetime or None. Never raises."""
    from datetime import datetime as _ddt
    if val is None:
        return None
    if hasattr(val, 'strftime'):
        return val
    s = str(val).strip()
    if not s:
        return None
    try:
        return _ddt.fromisoformat(s.replace("Z", "")[:19])
    except Exception:
        pass
    try:
        return _ddt.strptime(s[:11].strip(), "%d %b %Y")
    except Exception:
        pass
    try:
        return _ddt.strptime(s[:10].strip(), "%Y-%m-%d")
    except Exception:
        pass
    return None

# ── Banner CTA destination (Product → Deal → Store) ─────────────────────────
# A banner links the customer to a Product, a Deal or the Store. The chosen
# record must exist and belong to this merchant; otherwise the destination
# falls back to the banner's own (already validated) store, so a banner
# never carries an invalid destination.
_BANNER_CTA_TYPES = ("store", "deal", "product")

def _resolve_banner_cta(merchant_id: str, store_id: str, cta_type, cta_id):
    """Return a VALID (cta_type, cta_id); falls back to ("store", store_id)."""
    fallback = ("store", str(store_id or ""))
    ct = str(cta_type or "").strip().lower()
    ci = str(cta_id or "").strip()
    if ct not in _BANNER_CTA_TYPES or not ci:
        return fallback
    if ct == "store":
        return ("store", str(store_id or ci))
    try:
        oid = ObjectId(ci)
    except Exception:
        return fallback
    try:
        mids = [merchant_id]
        try: mids.append(ObjectId(merchant_id))
        except Exception: pass
        if ct == "deal":
            ok = db.deals.find_one({"_id": oid, "merchant_id": {"$in": mids}, "status": "active"}, {"_id": 1})
            return ("deal", ci) if ok else fallback
        ok = db.merchant_products.find_one(
            {"_id": oid, "merchant_id": {"$in": mids},
             "status": {"$nin": ["deleted", "rejected"]}}, {"_id": 1})
        return ("product", ci) if ok else fallback
    except Exception:
        return fallback

@router.get("/banners")
def get_my_banners(m=Depends(get_merchant)):
    from datetime import datetime as dt
    merchant_id = _mid(m)
    merchant_phone = str(m.get("phone", ""))
    # Also check legacy merchant_id field stored in accounts
    legacy_mid     = str(m.get("merchant_id", ""))
    today_dt       = dt.utcnow()

    result = []
    # Root cause of the duplicate-banner-after-approval bug: on approval,
    # the original merchant_banners doc is updated in place (never deleted)
    # AND a separate promo_sliders doc is created to represent the live,
    # admin-approved banner — both collections are queried below, so
    # without de-duplication an approved banner shows up twice, once per
    # collection. We keep the "merchant" entry (it carries the real price
    # paid, unlike the promo_sliders entry which hardcodes amount=0) and
    # skip the corresponding "admin" entry — merchant_toggle_banner already
    # looks up merchant_banners first and syncs the change forward to the
    # linked promo_sliders doc, so all existing actions (Edit Title, Turn
    # Off) keep working unchanged when driven from the "merchant" entry.
    merchant_banner_ids = set()

    def _safe_str_date(val):
        """Convert datetime or string to ISO string safely."""
        if val is None:
            return ""
        if hasattr(val, 'strftime'):
            return val.strftime("%Y-%m-%dT%H:%M:%S")
        return str(val)

    # 1. Merchant-submitted banners — match by merchant_id OR legacy_mid OR phone
    try:
        id_candidates = list({mid for mid in [merchant_id, legacy_mid] if mid and mid != "None"})
        # FIX: exclude deleted banners so a re-registered account (same phone,
        # new merchant_id) does NOT inherit banners from the previous account.
        # The admin delete-cascade sets status="deleted" + is_active=False.
        base_q = {"status": {"$ne": "deleted"}, "is_active": {"$ne": False}}
        if merchant_phone:
            mb_query = {"$and": [base_q, {"$or": [
                {"merchant_id": {"$in": id_candidates}},
                {"merchant_phone": merchant_phone},
            ]}]}
        else:
            mb_query = {"$and": [base_q, {"merchant_id": {"$in": id_candidates}}]}
        for b in db.merchant_banners.find(mb_query).sort("created_at", -1):
            _end_dt    = _banner_parse_any_date(b.get("end_date", ""))
            is_expired = bool(_end_dt and _end_dt < today_dt)
            # PERMANENT FIX: an expired banner is expired regardless of its
            # stored status/approval_status — override so the client (any
            # app version) always displays the correct badge without having
            # to re-derive expiry itself.
            _status          = "expired" if is_expired else b.get("status", "pending")
            _approval_status = "expired" if is_expired else b.get("approval_status", "pending")
            _bid_str = str(b["_id"])
            merchant_banner_ids.add(_bid_str)
            result.append({
                "_id":             _bid_str,
                "title":           b.get("title", ""),
                "image_url":       b.get("image_url", ""),
                "media_type":      b.get("media_type") or "image",
                "duration":        b.get("duration_days", 0),
                "from_date":       b.get("from_date", ""),
                "end_date":        b.get("end_date", ""),
                "amount":          b.get("total", 0),
                "status":          _status,
                "approval_status": _approval_status,
                "created_at":      _safe_str_date(b.get("created_at", "")),
                "source":          "merchant",
                "is_expired":      is_expired,
                "is_active":       bool(b.get("is_active", True)),
                "deleted_by_admin": bool(b.get("deleted_by_admin", False)),
                "store_id":        str(b.get("store_id", "") or ""),
                "cta_type":        b.get("cta_type") or "store",
                "cta_id":          b.get("cta_id") or str(b.get("store_id", "") or ""),
            })
    except Exception as e:
        print(f"[BANNERS] merchant_banners query error: {e}")

    # 2. Admin-created banners (promo_sliders) assigned to this merchant
    try:
        from utils.phone import owner_key as _ok
        phone_10 = _ok(merchant_phone) if merchant_phone else ""
        if phone_10:
            for s in db.promo_sliders.find(
                {"merchant_phone": {"$exists": True, "$ne": ""}}
            ):
                s_phone_10 = _ok(s.get("merchant_phone", ""))
                if s_phone_10 != phone_10:
                    continue
                # Skip this promo_sliders entry if it's the live/promoted
                # copy of a banner we already listed from merchant_banners
                # above — otherwise the same approved banner shows twice.
                _src_bid = str(s.get("source_banner_id") or "")
                if _src_bid and _src_bid in merchant_banner_ids:
                    continue
                _end_dt    = _banner_parse_any_date(s.get("end_date") or s.get("expires_at"))
                is_expired = bool(_end_dt and _end_dt < today_dt)
                result.append({
                    "_id":             str(s["_id"]),
                    "title":           s.get("title", ""),
                    "image_url":       s.get("image_url", ""),
                    "duration":        s.get("duration_days", 0),
                    "from_date":       s.get("from_date", ""),
                    "end_date":        s.get("end_date", s.get("expires_at", "")),
                    "amount":          0,
                    "status":          "expired" if is_expired else ("removed" if s.get("deleted_by_admin") else ("approved" if s.get("is_active") else "hidden")),
                    "approval_status": "expired" if is_expired else ("removed" if s.get("deleted_by_admin") else "approved"),
                    "is_active":       bool(s.get("is_active", True)),
                    "deleted_by_admin": bool(s.get("deleted_by_admin", False)),
                    "created_at":      _safe_str_date(s.get("created_at", "")),
                    "source":          "admin",
                    "is_expired":      is_expired,
                })
    except Exception as e:
        print(f"[BANNERS] promo_sliders query error: {e}")

    # Safe sort — all created_at are now strings
    result.sort(key=lambda x: x.get("created_at", ""), reverse=True)
    return result

# ── GET /merchant/banners/pricing  ─────────────────────────────────────────
@router.get("/banners/pricing")
def get_banner_pricing_merchant(m=Depends(get_merchant)):
    ctx = _cc.resolve(m)
    if ctx:
        b = _cc.require_section(ctx, "banner", "Banner")
        return {"price_per_day": float(b["price"]), "gst_pct": ctx["tax_percent"], **_cc.labels(ctx)}
    doc = _pricing_doc()
    gst_pct = float(doc.get("gst_percent", 18))
    return {
        "price_per_day":  float(doc.get("banner_price_per_day", 15)),
        "gst_pct":        gst_pct,
        **_cc.labels(None),
    }

# ── PATCH /merchant/banners/{bid}/toggle  ──────────────────────────────────
@router.put("/banners/{bid}/toggle")
def merchant_toggle_banner(bid: str, m=Depends(get_merchant)):
    """Merchant can turn their own approved banner ON or OFF.
    PERMANENT FIX: Searches merchant_banners first, then promo_sliders.
    Always syncs both collections."""
    merchant_id = _mid(m)
    merchant_phone = str(m.get("phone", ""))
    try:
        oid = ObjectId(bid)
    except Exception:
        raise HTTPException(400, "Invalid banner id")

    ts = datetime.utcnow().isoformat()
    b = db.merchant_banners.find_one({"_id": oid})
    found_in = "merchant_banners"
    if not b:
        b = db.promo_sliders.find_one({"_id": oid})
        found_in = "promo_sliders"
    if not b:
        raise HTTPException(404, "Banner not found")

    # Verify ownership
    from utils.phone import owner_key as _ok
    b_phone = _ok(b.get("merchant_phone", ""))
    m_phone = _ok(merchant_phone) if merchant_phone else ""
    if str(b.get("merchant_id","")) != merchant_id and (not m_phone or b_phone != m_phone):
        raise HTTPException(403, "Not your banner")

    # Cannot re-activate a banner removed by admin
    if b.get("deleted_by_admin") and not bool(b.get("is_active", True)):
        raise HTTPException(403, "This banner was removed by admin and cannot be reactivated.")

    new_active = not bool(b.get("is_active", True))

    if found_in == "merchant_banners":
        db.merchant_banners.update_one({"_id": oid}, {"$set": {"is_active": new_active, "toggled_at": ts}})
        db.promo_sliders.update_many({"source_banner_id": bid}, {"$set": {"is_active": new_active, "toggled_at": ts}})
    else:
        db.promo_sliders.update_one({"_id": oid}, {"$set": {"is_active": new_active, "toggled_at": ts}})
        src_bid = b.get("source_banner_id", "")
        if src_bid:
            try:
                db.merchant_banners.update_one({"_id": ObjectId(src_bid)}, {"$set": {"is_active": new_active, "toggled_at": ts}})
            except Exception:
                pass
    return {"ok": True, "is_active": new_active}

# ── PUT /merchant/banners/{bid}  (Edit Title) ───────────────────────────────
@router.put("/banners/{bid}")
def merchant_update_banner_title(bid: str, data: dict, m=Depends(get_merchant)):
    """Merchant can edit their own banner's title.
    Mirrors merchant_toggle_banner's ownership-check and cross-collection
    sync pattern immediately above: searches merchant_banners first, then
    promo_sliders, and keeps both collections' title in sync when an
    approved/live banner has a linked record in the other collection."""
    merchant_id = _mid(m)
    merchant_phone = str(m.get("phone", ""))
    try:
        oid = ObjectId(bid)
    except Exception:
        raise HTTPException(400, "Invalid banner id")

    new_title = str(data.get("title", "")).strip()
    has_cta = "cta_type" in data
    if not new_title and not has_cta:
        raise HTTPException(400, "Title is required")

    ts = datetime.utcnow().isoformat()
    b = db.merchant_banners.find_one({"_id": oid})
    found_in = "merchant_banners"
    if not b:
        b = db.promo_sliders.find_one({"_id": oid})
        found_in = "promo_sliders"
    if not b:
        raise HTTPException(404, "Banner not found")

    # Verify ownership (same pattern as merchant_toggle_banner)
    from utils.phone import owner_key as _ok
    b_phone = _ok(b.get("merchant_phone", ""))
    m_phone = _ok(merchant_phone) if merchant_phone else ""
    if str(b.get("merchant_id","")) != merchant_id and (not m_phone or b_phone != m_phone):
        raise HTTPException(403, "Not your banner")

    upd = {"updated_at": ts}
    if new_title:
        upd["title"] = new_title
    if has_cta:
        _ct, _ci = _resolve_banner_cta(merchant_id, str(b.get("store_id", "") or ""),
                                       data.get("cta_type"), data.get("cta_id"))
        upd["cta_type"] = _ct
        upd["cta_id"] = _ci
    if found_in == "merchant_banners":
        db.merchant_banners.update_one({"_id": oid}, {"$set": upd})
        db.promo_sliders.update_many({"source_banner_id": bid}, {"$set": upd})
    else:
        db.promo_sliders.update_one({"_id": oid}, {"$set": upd})
        src_bid = b.get("source_banner_id", "")
        if src_bid:
            try:
                db.merchant_banners.update_one({"_id": ObjectId(src_bid)}, {"$set": upd})
            except Exception:
                pass
    return {"ok": True, "title": new_title or b.get("title", ""),
            "cta_type": upd.get("cta_type"), "cta_id": upd.get("cta_id")}

# ── POST /merchant/banners/order  ──────────────────────────────────────────
@router.post("/banners/upload-video")
def upload_banner_video(data: dict, m=Depends(get_merchant)):
    """Upload a banner video BEFORE payment so an invalid/failed upload never
    costs the merchant anything. The app validates length (<= 15 s) and size
    (<= 10 MB); size is enforced here again. Returns the CDN URL the app then
    sends as the banner's image_url with media_type="video"."""
    raw = (data.get("video") or "").strip()
    if not raw.startswith("data:video"):
        raise HTTPException(400, "Please select a video.")
    if _b64_decoded_size(raw) > BANNER_VIDEO_MAX_BYTES:
        raise HTTPException(400, BANNER_VIDEO_TOO_LARGE)
    from routers.admin import _cloudinary_upload_video
    url = _cloudinary_upload_video(raw, folder="offro/banners")
    cdn_configured = all(_cld_os.getenv(k) for k in
                         ("CLOUDINARY_CLOUD_NAME", "CLOUDINARY_API_KEY", "CLOUDINARY_API_SECRET"))
    if cdn_configured and not url.startswith("http"):
        raise HTTPException(502, "Video upload failed. Please try again.")
    return {"url": url, "media_type": "video", "thumb": _video_poster_url(url)}

@router.post("/banners/order")
def create_banner_order(data: dict, m=Depends(get_merchant)):
    """
    Accepts: { "days": int, "from_date": "YYYY-MM-DD", "store_id": str (optional) }
    Returns an order summary with pricing + Razorpay order if payment needed.
    """
    merchant_id = _mid(m)
    days = int(data.get("days", 30))
    from_date_str = data.get("from_date", "")

    # BUG FIX: fail fast (before even creating a pending order/Razorpay
    # order) when the caller already knows which store this is for and
    # that store is draft/unsubscribed. store_id is optional here since
    # older Flutter builds don't send it at this step (it's only bound at
    # activation, where it's still checked either way) — but when present,
    # honor it immediately for a better error and no wasted order record.
    early_store_id = (data.get("store_id") or "").strip()
    if early_store_id:
        _require_active_store(early_store_id, "banner", merchant_id=merchant_id)

    if days < 1:
        raise HTTPException(400, "days must be ≥ 1")
    try:
        from_date = datetime.strptime(from_date_str, "%Y-%m-%d")
    except Exception:
        from_date = datetime.utcnow()

    end_date = from_date + timedelta(days=days)

    doc = _pricing_doc()
    gst_pct       = float(doc.get("gst_percent", 18))
    price_per_day = float(doc.get("banner_price_per_day", 15))
    ctx = _cc.resolve(m)                          # None = India: unchanged
    if ctx:
        price_per_day = float(_cc.require_section(ctx, "banner", "Banner")["price"])
        gst_pct = ctx["tax_percent"]
    _cur = ctx["currency_code"] if ctx else "INR"
    _lab = _cc.labels(ctx)
    base_price    = round(price_per_day * days, 2)

    # ── Discount code (backend-authoritative; discount applied to pre-tax
    # base_price first, then GST calculated on the discounted taxable amount) ──
    discount_code = data.get("discount_code")
    disc = _resolve_discount(discount_code, "BANNERS", base_price, _cur)
    discount_amount = disc["discount_amount"]
    discount_msg    = disc["message"]

    final_pre_tax = max(0.0, round(base_price - discount_amount, 2))
    gst_amount    = round(final_pre_tax * gst_pct / 100, 2)
    total         = round(final_pre_tax + gst_amount, 2)
    _cc.check_min_payable(ctx, total, bool(disc["code"]))
    amount_paise  = _cc.to_minor(total, _cur) if ctx else int(total * 100)

    plan_label = f"{days} Day{'s' if days!=1 else ''} Banner"

    # Create a pending order record
    order_doc = {
        "merchant_id":    merchant_id,
        "merchant_phone": str(m.get("phone", "")),
        "merchant_name":  str(m.get("name", "")),
        "type":           "banner",
        "days":           days,
        "from_date":      from_date.strftime("%d %b %Y"),
        "end_date":       end_date.strftime("%d %b %Y"),
        "price_per_day":  price_per_day,
        "base_price":     base_price,
        "gst_percent":    gst_pct,
        "gst_amount":     gst_amount,
        "total":          total,
        "amount_paise":   amount_paise,
        "discount_code":  disc["code"],
        "discount_type":  disc["type"],
        "discount_scope": disc["applies_to"],
        "discount_value": disc["discount_value"],
        "discount_amount": discount_amount,
        "original_amount": base_price,
        # BUG FIX: was storing GST-inclusive `total`; final_amount must be
        # the pre-tax discounted subtotal (Original − Discount) so it's
        # distinct from Total in the admin dashboard.
        "final_amount":   final_pre_tax,
        "status":         "pending",
        "approval_status": "pending",
        "created_at":     datetime.utcnow().isoformat(),
        **_lab,
    }
    inserted = db.banner_orders.insert_one(order_doc)
    order_id = str(inserted.inserted_id)

    rp_order_id    = None
    pay_mode       = "manual"
    manual_reason  = None
    _try_rzp = bool(RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET)
    if ctx:                # another country: Razorpay only when this currency is enabled, else manual with the reason
        _route = _cc.payment_route(_cur, _try_rzp, amount_paise)
        manual_reason = _route["manual_reason"]
        _try_rzp = _route["mode"] == "razorpay"

    if amount_paise > 0 and _try_rzp:
        try:
            rp = _razorpay_request("POST", "/v1/orders",
                auth=(RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET),
                json_data={"amount": amount_paise, "currency": _cur,
                           "receipt": f"bnr_{order_id[:8]}"})
            rp_data = rp.json() if hasattr(rp, 'json') else {}
            rp_order_id = rp_data.get("id")
            if rp_order_id and ctx and not _cc.gateway_order_matches(rp_data, amount_paise, _cur):
                rp_order_id = None
                pay_mode = "manual"
                manual_reason = "gateway_amount_mismatch"
            elif rp_order_id:
                pay_mode = "razorpay"
            else:
                pay_mode = "manual"
        except Exception:
            pay_mode = "manual"

    db.banner_orders.update_one({"_id": inserted.inserted_id},
        {"$set": {"razorpay_order_id": rp_order_id, "pay_mode": pay_mode}})

    return {
        "order_id":          order_id,
        "plan_label":        plan_label,
        "days":              days,
        "from_date":         from_date.strftime("%d %b %Y"),
        "end_date":          end_date.strftime("%d %b %Y"),
        "price_per_day":     price_per_day,
        "base_price":        base_price,
        "gst_percent":       gst_pct,
        "gst_amount":        gst_amount,
        "discount_code":     disc["code"],
        "discount_type":     disc["type"],
        "discount_value":    disc["discount_value"],
        "discount_amount":   discount_amount,
        "discount_msg":      discount_msg,
        "amount_display":    total,
        "amount_paise":      amount_paise,
        "pay_mode":          pay_mode,
        "razorpay_key":      RAZORPAY_KEY_ID,
        "razorpay_order_id": rp_order_id,
        **_lab, "manual_reason": manual_reason,
    }

# ── POST /merchant/banners/activate-free  ──────────────────────────────────
@router.post("/banners/activate-free")
def activate_free_banner(data: dict, m=Depends(get_merchant)):
    """Submit a banner whose server-calculated payable amount is EXACTLY ZERO (100% discount / free).
    A pending status alone never qualifies: the stored amount must be zero. All validation happens before any state change."""
    merchant_id = _mid(m)
    order_id    = str(data.get("order_id") or "").strip()
    title       = data.get("title", "")
    image_url, image_thumb, media_type = _banner_media(data)
    try:
        order_oid = ObjectId(order_id)
    except Exception:
        raise HTTPException(400, "Invalid order ID")

    # the order must be THIS merchant's (another merchant's order is indistinguishable from a missing one)
    order = db.banner_orders.find_one({"_id": order_oid, "merchant_id": merchant_id})
    if not order:
        raise HTTPException(404, "Order not found")

    # IDEMPOTENCY GUARD: if already submitted → return existing data, never insert twice (and never a second invoice).
    if order.get("status") in ("submitted", "paid"):
        existing_banner_id = order.get("banner_id", "")
        existing_banner = db.merchant_banners.find_one({"_id": ObjectId(existing_banner_id)}) if existing_banner_id else None
        existing_inv_no = (existing_banner or {}).get("invoice_no", "")
        return {"message": "Banner already activated.", "banner_id": existing_banner_id, "invoice_no": existing_inv_no}
    if order.get("status") != "pending":
        raise HTTPException(409, "This banner order is not awaiting activation.")

    # An exactly-zero server-calculated payable is activated as a free banner. A NON-zero order may only be SUBMITTED (never activated,
    # never marked paid, no invoice) when the server itself assigned it to manual payment when it was created; it then stays pending
    # until an authorised admin approves it. A Razorpay-mode order, or one with no recorded mode, must be paid through Razorpay.
    is_free = _order_payable_is_exactly_zero(order)
    manual_submit = (not is_free) and order.get("pay_mode") == "manual"
    if not is_free and not manual_submit:
        raise _payment_required("banner order")

    # Read store/city from Flutter payload (Flutter sends these on activation)
    store_id   = (data.get("store_id")   or "").strip()
    store_name = (data.get("store_name") or "").strip()
    city       = (data.get("city")       or "").strip()
    # a store bound to the order when it was created must be the store being activated
    if order.get("store_id") and store_id and str(order["store_id"]) != store_id:
        raise HTTPException(400, "This banner order belongs to a different store.")
    # draft/unsubscribed or another merchant's store: rejected before anything changes (and before any discount usage is consumed)
    _require_active_store(store_id, "banner", merchant_id=merchant_id)
    if not city and store_id:
        try:
            st = db.stores.find_one({"_id": ObjectId(store_id)}, {"city": 1})
            if st:
                city = st.get("city", "")
        except Exception:
            pass

    # atomic claim: two concurrent calls can never both create a banner + invoice
    claim = db.banner_orders.update_one(
        {"_id": order_oid, "merchant_id": merchant_id, "status": "pending", "free_claim": {"$exists": False}},
        {"$set": {"free_claim": datetime.utcnow().isoformat()}})
    if claim.modified_count != 1:
        cur = db.banner_orders.find_one({"_id": order_oid}) or {}
        bid = cur.get("banner_id", "")
        b = db.merchant_banners.find_one({"_id": ObjectId(bid)}) if bid else None
        return {"message": "Banner already activated.", "banner_id": bid, "invoice_no": (b or {}).get("invoice_no", "")}
    try:
        return _finish_free_banner(order, order_oid, order_id, merchant_id, m, data, title,
                                   image_url, image_thumb, media_type, store_id, store_name, city, manual_submit)
    except Exception:
        # nothing was created: release the claim so the merchant can retry
        db.banner_orders.update_one({"_id": order_oid, "status": "pending"}, {"$unset": {"free_claim": ""}})
        raise


def _finish_free_banner(order, order_oid, order_id, merchant_id, m, data, title,
                        image_url, image_thumb, media_type, store_id, store_name, city, manual_submit=False):
    disc_code = order.get("discount_code")
    # Free activation IS the successful activation — count usage exactly once.
    _mark_discount_used(order.get("discount_code"))

    # CONTENT-BASED DEDUP GUARD (defense-in-depth, independent of order_id):
    # Even if a DIFFERENT banner_orders doc was created (e.g. merchant backed
    # out and resubmitted, or a client retry created a second order), this
    # catches it by matching the actual banner content — one merchant
    # submission for the same title/store/dates must always be ONE record.
    _dedup_window = datetime.utcnow() - timedelta(minutes=15)
    _dup = db.merchant_banners.find_one({
        "merchant_id": merchant_id,
        "title":       title,
        "store_id":    store_id,
        "from_date":   order.get("from_date", ""),
        "end_date":    order.get("end_date", ""),
        "created_at":  {"$gte": _dedup_window.isoformat()},
    })
    if _dup:
        db.banner_orders.update_one({"_id": ObjectId(order_id)},
            {"$set": {"status": "submitted", "banner_id": str(_dup["_id"]),
                      "store_id": store_id, "city": city}})
        return {"message": "Banner already submitted for review.",
                "banner_id": str(_dup["_id"]), "invoice_no": _dup.get("invoice_no", "")}

    cta_type, cta_id = _resolve_banner_cta(merchant_id, store_id, data.get("cta_type"), data.get("cta_id"))
    banner = {
        "merchant_id":      merchant_id,
        "merchant_name":    m.get("name", ""),
        "merchant_phone":   str(m.get("phone", "")),
        "title":            title,
        "image_url":        image_url,
        "image_thumb":      image_thumb,
        "media_type":       media_type,
        "store_id":         store_id,
        "cta_type":         cta_type,
        "cta_id":           cta_id,
        "store_name":       store_name,
        "city":             city,
        "duration_days":    order.get("days", 30),
        "from_date":        order.get("from_date", ""),
        "end_date":         order.get("end_date", ""),
        "price_per_day":    order.get("price_per_day", 0),
        "base_price":       order.get("base_price", 0),
        "discount_code":    disc_code or "",
        "discount_value":   order.get("discount_value", 0),
        "gst_percent":      order.get("gst_percent", 18),
        "gst_amount":       order.get("gst_amount", 0),
        "total":            order.get("total", 0),
        "final_amount":     order.get("final_amount", order.get("total", 0)),
        "payment_status":   "manual_pending" if manual_submit else "free",
        "status":           "pending",
        "approval_status":  "pending",
        "created_at":       datetime.utcnow().isoformat(),
    }
    res = db.merchant_banners.insert_one(banner)
    db.banner_orders.update_one({"_id": ObjectId(order_id)},
        {"$set": {"status": "submitted", "banner_id": str(res.inserted_id),
                  "store_id": store_id, "city": city, **({"manual_payment": True} if manual_submit else {})}})
    if manual_submit:
        # Manual payment: NO invoice and NOT paid. The banner waits for the existing admin approval; nothing here touches Razorpay.
        _log_tx(merchant_id, "banner", f"Banner '{title}' – {order.get('days', 30)} days submitted (manual payment pending)",
                amount=0, meta={"banner_id": str(res.inserted_id), "manual_payment": True})
        return {"message": "Banner submitted for review. It will go live after the admin confirms your payment.",
                "banner_id": str(res.inserted_id), "invoice_no": "", "manual_payment_pending": True}

    # Write free invoice for record-keeping
    invoice_no = f"BNR-FREE-{datetime.utcnow().strftime('%Y%m%d')}-{str(res.inserted_id)[-6:].upper()}"
    db.invoices.insert_one({
        "invoice_no":     invoice_no,
        "type":           "banner",
        "merchant_id":    merchant_id,
        "merchant_name":  m.get("name"),
        "merchant_phone": str(m.get("phone", "")),
        "item_label":     f"Banner – {order.get('days', 30)} Days",
        "store_name":     title,
        "plan":           f"{order.get('from_date','')} → {order.get('end_date','')}",
        "base_price":     order.get("base_price", 0),
        "original_amount":order.get("original_amount", order.get("base_price", 0)),
        "discount_code":  order.get("discount_code", ""),
        "discount_type":  order.get("discount_type"),
        "discount_scope": order.get("discount_scope"),
        "discount_value": order.get("discount_value", 0),
        "discount_amount":order.get("discount_amount", 0),
        "final_amount":   order.get("final_amount", order.get("total", 0)),
        "gst":            order.get("gst_amount", 0),
        "gst_percent":    order.get("gst_percent", 18),
        "total":          order.get("total", 0),
        "from_date":      order.get("from_date", ""),
        "end_date":       order.get("end_date", ""),
        "payment_status": "free",
        "created_at":     datetime.utcnow(),
        **_cc.stamp(order),
    })
    db.merchant_banners.update_one({"_id": res.inserted_id}, {"$set": {"invoice_no": invoice_no}})
    _log_tx(merchant_id, "banner",
            f"Free Banner '{title}' – {order.get('days', 30)} days",
            amount=0, meta={"banner_id": str(res.inserted_id)})
    return {"message": "Banner submitted for review", "banner_id": str(res.inserted_id), "invoice_no": invoice_no}

def _require_valid_razorpay_payment(order, rp_order_id, rp_payment_id, rp_signature):
    """Strict Razorpay-vs-manual separation for banner / product / renewal verification.

    * Exactly-zero payable orders need no payment (free orders never reach Razorpay) -> allowed.
    * Manual-mode orders (pay_mode "manual", or no Razorpay order was ever created for a non-zero amount) can NEVER be completed by
      a Razorpay verification call - whatever ids the caller sends. They stay pending for the existing admin/manual approval workflow.
    * Razorpay-mode orders need the stored Razorpay order id, the same order id in the request, a payment id and a valid
      HMAC-SHA256 signature over "order_id|payment_id". Anything missing or wrong is rejected.
    Raises HTTPException; returns None when the payment may be treated as complete."""
    order = order or {}
    try:
        payable = float(order.get("amount_paise") or 0)
        total = float(order.get("total") or 0)
    except (TypeError, ValueError):
        payable, total = 1.0, 1.0           # unreadable amounts: treat as payable (fail closed)
    if payable <= 0 and total <= 0 and _order_payable_is_exactly_zero(order):
        return
    stored_oid = order.get("razorpay_order_id")
    mode = order.get("pay_mode")
    if mode == "manual" or not stored_oid:
        raise HTTPException(409, {"code": "manual_payment_pending",
                                  "message": "This order is awaiting manual payment confirmation. It cannot be verified as a Razorpay payment."})
    if mode not in (None, "razorpay"):
        raise HTTPException(409, "This order cannot be verified as a Razorpay payment.")
    if not RAZORPAY_KEY_SECRET:
        raise HTTPException(503, "Payment verification unavailable")
    if not (isinstance(rp_order_id, str) and isinstance(rp_payment_id, str)
            and isinstance(rp_signature, str)
            and rp_order_id and rp_payment_id and rp_signature):
        raise HTTPException(400, "Payment verification failed")
    if not hmac.compare_digest(rp_order_id.encode(), str(stored_oid).encode()):
        raise HTTPException(400, "Payment verification failed")
    expected = hmac.new(RAZORPAY_KEY_SECRET.encode(),
                        f"{rp_order_id}|{rp_payment_id}".encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected.encode(), rp_signature.encode()):
        raise HTTPException(400, "Payment verification failed")

# ── POST /merchant/banners/verify  ─────────────────────────────────────────
@router.post("/banners/verify")
def verify_banner_payment(data: dict, m=Depends(get_merchant)):
    merchant_id = _mid(m)
    order_id          = data.get("order_id", "")
    title             = data.get("title", "")
    image_url, image_thumb, media_type = _banner_media(data)
    razorpay_payment_id = data.get("razorpay_payment_id", "")
    razorpay_order_id   = data.get("razorpay_order_id", "")
    razorpay_signature  = data.get("razorpay_signature", "")

    order = db.banner_orders.find_one({"_id": ObjectId(order_id), "merchant_id": merchant_id})
    if not order:
        raise HTTPException(404, "Order not found")

    # IDEMPOTENCY GUARD: if already paid → return existing data, never insert twice
    if order.get("status") == "paid":
        existing_banner = db.merchant_banners.find_one({"_id": ObjectId(order.get("banner_id", ""))}) if order.get("banner_id") else None
        existing_inv_no = (existing_banner or {}).get("invoice_no") or order.get("invoice_no", "")
        return {"message": "Payment already verified.", "banner_id": order.get("banner_id", ""), "invoice_no": existing_inv_no}

    _require_valid_razorpay_payment(order, razorpay_order_id, razorpay_payment_id, razorpay_signature)

    # Read store/city from Flutter payload (Flutter sends these on payment verification)
    store_id   = (data.get("store_id")   or "").strip()
    store_name = (data.get("store_name") or "").strip()
    city       = (data.get("city")       or "").strip()
    # BUG FIX: a draft/unsubscribed store must not be able to create a
    # Banner via a direct API call, even if Flutter's own lock is bypassed.
    _require_active_store(store_id, "banner", merchant_id=merchant_id)
    # Fallback: look up city from store record if not provided directly
    if not city and store_id:
        try:
            st = db.stores.find_one({"_id": ObjectId(store_id)}, {"city": 1})
            if st:
                city = st.get("city", "")
        except Exception:
            pass

    # CONTENT-BASED DEDUP GUARD (defense-in-depth, independent of order_id):
    # Same protection as the free-activation path — catches duplicates even
    # if a second banner_orders doc was created for identical banner content.
    _dedup_window = datetime.utcnow() - timedelta(minutes=15)
    _dup = db.merchant_banners.find_one({
        "merchant_id": merchant_id,
        "title":       title,
        "store_id":    store_id,
        "from_date":   order.get("from_date", ""),
        "end_date":    order.get("end_date", ""),
        "created_at":  {"$gte": _dedup_window.isoformat()},
    })
    if _dup:
        db.banner_orders.update_one({"_id": ObjectId(order_id)},
            {"$set": {"status": "paid", "banner_id": str(_dup["_id"]),
                      "store_id": store_id, "city": city}})
        return {"message": "Payment already verified.",
                "banner_id": str(_dup["_id"]), "invoice_no": _dup.get("invoice_no", "")}

    cta_type, cta_id = _resolve_banner_cta(merchant_id, store_id, data.get("cta_type"), data.get("cta_id"))
    banner = {
        "merchant_id":      merchant_id,
        "merchant_name":    m.get("name", ""),
        "merchant_phone":   str(m.get("phone", "")),
        "title":            title,
        "image_url":        image_url,
        "image_thumb":      image_thumb,
        "media_type":       media_type,
        "store_id":         store_id,
        "cta_type":         cta_type,
        "cta_id":           cta_id,
        "store_name":       store_name,
        "city":             city,
        "duration_days":    order.get("days", 30),
        "from_date":        order.get("from_date", ""),
        "end_date":         order.get("end_date", ""),
        "price_per_day":    order.get("price_per_day", 0),
        "base_price":       order.get("base_price", 0),
        "gst_percent":      order.get("gst_percent", 18),
        "gst_amount":       order.get("gst_amount", 0),
        "total":            order.get("total", 0),
        "discount_code":    order.get("discount_code", ""),
        "discount_type":    order.get("discount_type"),
        "discount_scope":   order.get("discount_scope"),
        "discount_value":   order.get("discount_value", 0),
        "discount_amount":  order.get("discount_amount", 0),
        "final_amount":     order.get("final_amount", order.get("total", 0)),
        "razorpay_payment_id": razorpay_payment_id,
        "payment_status":   "paid",
        "status":           "pending",
        "approval_status":  "pending",
        "created_at":       datetime.utcnow().isoformat(),
    }
    res = db.merchant_banners.insert_one(banner)
    db.banner_orders.update_one({"_id": ObjectId(order_id)},
        {"$set": {"status": "paid", "banner_id": str(res.inserted_id),
                  "store_id": store_id, "city": city}})

    # Payment just succeeded — count discount usage exactly once, here.
    _mark_discount_used(order.get("discount_code"))

    # Generate invoice for banner payment (mirrors store subscription verify_payment)
    invoice_no = f"BNR-{datetime.utcnow().strftime('%Y%m%d')}-{str(res.inserted_id)[-6:].upper()}"
    db.invoices.insert_one({
        "invoice_no":         invoice_no,
        "type":               "banner",
        "merchant_id":        merchant_id,
        "merchant_name":      m.get("name"),
        "merchant_phone":     str(m.get("phone", "")),
        "item_label":         f"Banner – {order.get('days', 30)} Days",
        "store_name":         title,
        "plan":               f"{order.get('from_date','')} → {order.get('end_date','')}",
        "base_price":         order.get("base_price", 0),
        "original_amount":    order.get("original_amount", order.get("base_price", 0)),
        "discount_code":      order.get("discount_code", ""),
        "discount_type":      order.get("discount_type"),
        "discount_scope":     order.get("discount_scope"),
        "discount_value":     order.get("discount_value", 0),
        "discount_amount":    order.get("discount_amount", 0),
        "final_amount":       order.get("final_amount", order.get("total", 0)),
        "gst":                order.get("gst_amount", 0),
        "gst_percent":        order.get("gst_percent", 18),
        "total":              order.get("total", 0),
        "from_date":          order.get("from_date", ""),
        "end_date":           order.get("end_date", ""),
        "razorpay_payment_id": razorpay_payment_id,
        "payment_status":     "paid",
        "created_at":         datetime.utcnow(),
        **_cc.stamp(order),
    })
    # Update banner record with invoice_no
    db.merchant_banners.update_one({"_id": res.inserted_id}, {"$set": {"invoice_no": invoice_no}})
    _log_tx(merchant_id, "banner",
            f"Banner '{title}' – {order.get('days', 30)} days",
            amount=order.get("total", 0),
            meta={"banner_id": str(res.inserted_id), "invoice_no": invoice_no})
    return {"message": "Payment verified. Banner pending admin approval.",
            "banner_id": str(res.inserted_id), "invoice_no": invoice_no}


# ═══════════════════════════════════════════════════════════════════════════════
# MERCHANT FULL INVOICES — banners + vouchers + store subscriptions
# ═══════════════════════════════════════════════════════════════════════════════

@router.get("/invoices/full")
def get_full_invoices(m=Depends(get_merchant)):
    # TASK 6: Full invoice restore with discount fields + proper invoice_no
    merchant_id = _mid(m)
    result = []

    def _fmt_dt(v):
        # FIX: convert UTC -> IST (+5:30) and include time so invoices don't
        # all show a misleading "12:00 AM". Backend always stores UTC
        # (datetime.utcnow()); the app must see IST, matching activity_logs.
        if not v: return ""
        try:
            from datetime import datetime as _dt, timedelta as _td
            if isinstance(v, _dt):
                return (v + _td(hours=5, minutes=30)).strftime("%d %b %Y | %I:%M %p")
            return str(v)[:10]
        except Exception:
            return str(v)[:10]

    def _date_key(v):
        # Normalised date-only key (IST) used for de-dup matching across
        # collections, independent of exact invoice_no string.
        from datetime import datetime as _dt, timedelta as _td
        if isinstance(v, _dt):
            return (v + _td(hours=5, minutes=30)).strftime("%Y-%m-%d")
        return str(v or "")[:10]

    # 1. Central invoices collection (most complete — has discount info)
    inv_date_keys = set()   # FIX: (store_id, from_date) keys already covered by an invoice doc
    for inv in db.invoices.find({"merchant_id": merchant_id}).sort("created_at", -1):
        fd = inv.get("from_date"); ed = inv.get("end_date")
        if inv.get("store_id") and fd is not None:
            inv_date_keys.add((str(inv.get("store_id")), _date_key(fd)))
        result.append({
            "invoice_no":      inv.get("invoice_no", str(inv["_id"])[:8].upper()),
            "type":            inv.get("type", "store"),
            "item_label":      inv.get("item_label") or inv.get("plan", ""),
            "store_name":      inv.get("store_name", ""),
            "plan":            inv.get("plan", ""),
            "from_date":       _fmt_dt(fd),
            "end_date":        _fmt_dt(ed),
            "original_amount": inv.get("original_amount", inv.get("base_price", 0)),
            "discount_code":   inv.get("discount_code", ""),
            "discount_amount": inv.get("discount_amount", 0),
            "final_amount":    inv.get("final_amount", inv.get("base_price", 0)),
            "base_price":      inv.get("base_price", inv.get("original_amount", 0)),
            "gst_percent":     inv.get("gst_percent", 18),
            "gst":             inv.get("gst", 0),
            "total":           inv.get("total", inv.get("amount", 0)),
            "status":          inv.get("status", "paid"),
            "created_at":      _fmt_dt(inv.get("created_at")),
            **_cc.stamp(inv),
        })

    # 2. Fallback: store subscriptions not yet in invoices collection
    # FIX: dedup by invoice_no AND by (store_id, from_date) — subscription
    # docs historically never got invoice_no written back onto them, so a
    # string match against inv_ids always failed and produced a duplicate
    # "ghost" invoice entry for every free/paid subscription. The
    # (store_id, from_date) key catches this even for already-existing data.
    inv_ids = {r["invoice_no"] for r in result}
    for sub in db.subscriptions.find({"merchant_id": merchant_id}).sort("created_at", -1):
        ino = sub.get("invoice_no", str(sub["_id"])[:8].upper())
        fd = sub.get("from_date"); ed = sub.get("end_date")
        sub_key = (str(sub.get("store_id")), _date_key(fd)) if sub.get("store_id") and fd is not None else None
        if ino in inv_ids: continue
        if sub_key and sub_key in inv_date_keys: continue
        result.append({
            "invoice_no":      ino,
            "type":            "store",
            "item_label":      sub.get("plan", "Store Subscription"),
            "store_name":      sub.get("store_name", ""),
            "plan":            sub.get("plan", ""),
            "from_date":       _fmt_dt(fd),
            "end_date":        _fmt_dt(ed),
            "original_amount": sub.get("base_price", sub.get("amount", 0)),
            "discount_code":   sub.get("discount_code", ""),
            "discount_amount": sub.get("discount_amount", 0),
            "final_amount":    sub.get("final_amount", sub.get("base_price", sub.get("amount", 0))),
            "base_price":      sub.get("base_price", sub.get("amount", 0)),
            "gst_percent":     sub.get("gst_percent", 18),
            "gst":             sub.get("gst", 0),
            "total":           sub.get("total", sub.get("amount", 0)),
            "status":          sub.get("status", "paid"),
            "created_at":      _fmt_dt(sub.get("created_at")),
            **_cc.stamp(sub),
        })

    # 3. Fallback: banner invoices not in central invoices
    for b in db.merchant_banners.find({"merchant_id": merchant_id, "payment_status": "paid"}).sort("created_at", -1):
        ino = b.get("invoice_no", str(b["_id"])[:8].upper())
        if ino in inv_ids: continue
        result.append({
            "invoice_no":      ino,
            "type":            "banner",
            "item_label":      f"Banner – {b.get('duration_days', b.get('duration', 30))} Days",
            "store_name":      b.get("title", ""),
            "plan":            f"{b.get('from_date','')} → {b.get('end_date','')}",
            "from_date":       b.get("from_date", ""),
            "end_date":        b.get("end_date", ""),
            "original_amount": b.get("base_price", b.get("original_amount", 0)),
            "discount_code":   b.get("discount_code", ""),
            "discount_amount": b.get("discount_amount", 0),
            "final_amount":    b.get("final_amount", b.get("base_price", 0)),
            "base_price":      b.get("base_price", 0),
            "gst_percent":     b.get("gst_percent", 18),
            "gst":             b.get("gst_amount", b.get("gst", 0)),
            "total":           b.get("total", 0),
            "status":          "paid",
            "created_at":      _fmt_dt(b.get("created_at")),
            **_cc.stamp(b),
        })

    result.sort(key=lambda x: x.get("created_at", ""), reverse=True)
    return result

@router.post("/discounts/validate")
def validate_discount_code(data: dict, m=Depends(get_merchant)):
    """Validate a discount code for merchant checkout (Item 6)."""
    code = (data.get("code") or "").strip().upper()
    if not code:
        raise HTTPException(400, "Code is required")
    # Optional: caller may pass the checkout scope it intends to use this
    # code for (STORE / BANNERS / PRODUCTS) so the preview can reject a
    # code that's valid but mapped to a different checkout type. This is
    # a preview-time convenience only — _resolve_discount() above remains
    # the sole authority at order-creation/payment time.
    checkout_scope = (data.get("checkout_scope") or data.get("scope") or "").strip().upper()
    disc = db.discounts.find_one({"code": code, "active": True})
    if not disc:
        raise HTTPException(404, "Invalid or expired discount code.")
    max_u = disc.get("max_uses", 0)
    used  = disc.get("used_count", 0)
    if max_u > 0 and used >= max_u:
        raise HTTPException(400, "This code has reached its usage limit.")
    from datetime import datetime
    if disc.get("expiry_date") and disc["expiry_date"] < datetime.utcnow():
        raise HTTPException(400, "This discount code has expired.")
    code_scope = str(disc.get("applies_to") or "ALL").upper()
    if checkout_scope and checkout_scope in _CHECKOUT_SCOPES and code_scope != "ALL" and code_scope != checkout_scope:
        raise HTTPException(400, f"Code '{code}' is valid but can only be used for {code_scope.title()} checkout, not {checkout_scope.title()}.")
    _ctx = _cc.resolve(m)                          # the merchant's own country (None = India)
    _lab = _cc.labels(_ctx)
    if str(disc.get("type", "VALUE")).upper() != "PERCENTAGE" and str(disc.get("currency") or "INR").upper() != _lab["currency_code"]:
        raise HTTPException(400, f"Code '{code}' is a fixed-amount code and cannot be used for {_lab['currency_code']} orders. Use a percentage code.")
    _sym = _lab["currency_symbol"]
    _pre = data.get("pre_tax_amount")             # optional preview amount from the checkout screen (order creation re-checks authoritatively)
    if _ctx and _pre is not None:
        try:
            _cc.check_min_payable(_ctx, _cc.preview_total(_ctx, disc, float(_pre)), True)
        except (TypeError, ValueError):
            pass
    return {
        "code":  code,
        "type":  disc.get("type", "VALUE"),
        "value": float(disc.get("value", 0)),
        "applies_to": code_scope,
        "message": (
            f"Code valid — {disc.get('value', 0):.0f}% off"
            if str(disc.get("type", "VALUE")).upper() == "PERCENTAGE"
            else f"Code valid — {_sym}{' ' if _sym.isalpha() else ''}{disc.get('value', 0):.0f} discount applied"
        ),
    }


# Product routes live in routers/merchant_products.py (services/products.py holds the rules).

def _is_store_subscription_active(store_id: str) -> bool:
    """Return True if the given store has an active/paid subscription that has not expired."""
    from datetime import datetime as _dt
    now = _dt.utcnow()
    sub = db.subscriptions.find_one(
        {"store_id": store_id, "status": {"$in": ["active", "paid"]}},
        sort=[("end_date", -1)],
    )
    if not sub:
        return False
    end = sub.get("end_date")
    if end is None:
        return True
    if isinstance(end, _dt):
        return end >= now
    try:
        return _dt.fromisoformat(str(end).replace("Z", "")) >= now
    except Exception:
        return False

def _require_active_store(store_id: str, feature: str, merchant_id=None):
    """BUG FIX — draft/unsubscribed stores must not be able to create a
    Banner or Product. Reuses the SAME store status field/values already
    used everywhere else in this codebase (routers/admin.py's
    approve_store() sets stores.status = "active"; Merchant Home's
    "X Active" count already reads stores.status == "active") — no new
    status system. A store only reaches "active" after BOTH subscribing
    (which moves it to "waiting_approval", see initiate_subscription /
    verify_payment below) AND admin approval, matching the requirement
    that Banner/Product stay locked until the store is subscribed AND
    active. Called at the actual creation point of each feature (where the
    banner/product document is inserted), so a direct API call cannot
    bypass the Flutter-side lock. Returns the store document on success
    (callers that also need the store's other fields, e.g. city/name,
    should use the returned doc rather than looking it up again).
    """
    if not store_id:
        raise HTTPException(400, "Please select a store.")
    try:
        oid = ObjectId(store_id)
    except Exception:
        raise HTTPException(400, "Invalid store ID")
    store = db.stores.find_one({"_id": oid})
    if not store:
        raise HTTPException(404, "Store not found")
    if merchant_id is not None and str(store.get("merchant_id") or "") != str(merchant_id):
        raise HTTPException(404, "Store not found")   # not this merchant's store
    if store.get("status") != "active":
        if feature == "banner":
            raise HTTPException(403, "Subscribe your store to create banners.")
        else:
            raise HTTPException(403, "Subscribe your store to add products.")
    return store
