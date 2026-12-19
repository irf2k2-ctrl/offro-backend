import os
from fastapi import UploadFile, File, Form, APIRouter, HTTPException, Depends, Request
from fastapi.responses import JSONResponse
from database import db
from bson import ObjectId
from datetime import datetime, timedelta, timezone
from pymongo.errors import DuplicateKeyError
import uuid, qrcode, io, base64
import time as _time
from services import default_images as _di          # country mapping for Default Images
from services import youtube_videos as _yt          # YouTube entries in the Default Merchant Banner list
from utils import countries as _countries_mod
from services import payment_country as _pcountry
from services import dashboard_country as _dc        # Dashboard user country access (Stage 4)
from services import social_links as _social         # country-wise social links + global WhatsApp

# In-memory cache for /stores list (15-second TTL)
_store_cache = {"data": None, "ts": 0.0}
_STORE_CACHE_TTL = 15

# BUG FIX (Round 6 — Issue 1, "User role appearing multiple times"):
# every write path in this codebase already adds roles via MongoDB's
# $addToSet (routers/users.py, routers/merchant_app.py, routers/admin.py),
# which is duplicate-proof by construction — no code path found actually
# stores a literal repeated value. The real cause of the reported "User,
# User" was the admin dashboard template labeling every non-'merchant' role
# (including the newer 'influencer' role) as "User", so a legitimate
# ["user","influencer"] account rendered two "User" badges — fixed in
# templates/admin_dashboard.html (roleBadgeHtml/ROLE_LABELS). This helper is
# a second, independent, purely defensive layer: if any account's stored
# roles array is ever found to contain an exact-duplicate value (whether
# from data that predates the unified-accounts migration, or any future
# bug), reading it here both returns the deduplicated list to the caller
# AND self-heals the stored document — order-preserving, and it never
# removes a distinct, legitimate role (user/merchant/influencer/etc all
# survive untouched; only literal repeats of the same string collapse to one).
def _dedupe_roles(acct: dict) -> list:
    raw = acct.get("roles") or ["user"]
    if not isinstance(raw, list):
        raw = [str(raw)]
    seen = set()
    deduped = []
    for r in raw:
        if r not in seen:
            seen.add(r)
            deduped.append(r)
    if len(deduped) != len(raw):
        try:
            db.accounts.update_one({"_id": acct["_id"]}, {"$set": {"roles": deduped}})
        except Exception:
            pass
    return deduped


# ROUND 7 — Issue 5 (scenario C): "can an account have an influencer profile
# in db.influencers without 'influencer' in accounts.roles?"
#
# Investigation: db.influencers documents come from exactly two code paths.
#   1. routers/users.py create_influencer_profile() (self-service) — the
#      ONLY path that ever sets a doc's account_id. It writes influencer_id
#      onto the account AND $addToSet's "influencer" into roles in the very
#      same db.accounts.update_one({...}, {"$set":..., "$addToSet":...})
#      call, with a compensating delete of the influencer doc if that update
#      fails for any reason (see that function's own comments). So under
#      every currently-reachable app code path, an account_id-linked
#      influencer profile and the "influencer" role are created atomically
#      together — this state cannot occur through the app today.
#   2. routers/admin.py add_influencer() (admin-managed directory entry) —
#      never sets account_id at all, so it has no relationship to any
#      account/roles to begin with; it is not "an account's" profile.
# Conclusion: scenario C cannot be produced by current or (as far as this
# codebase's history shows) historical code — the linkage has always been
# atomic. The only way it could exist is data edited outside the app
# (a manual DB fix, an import script, etc.), which no code review can rule
# out. _sync_influencer_role() below is a defensive, no-op-by-default safety
# net for exactly that possibility: it NEVER blanket-adds the role — it only
# adds it where an independently-found db.influencers document's own
# account_id genuinely points back at this account (the same
# defense-in-depth relationship check create_influencer_profile() itself
# already performs "in case influencer_id was ever unset on the account
# without removing the underlying profile"). An admin-directory entry (no
# account_id) can never match this query, so it can never grant the role to
# an unrelated account.
def _sync_influencer_role(acct: dict, roles: list) -> list:
    if "influencer" in roles:
        return roles
    inf = db.influencers.find_one({"account_id": str(acct["_id"])})
    if not inf:
        return roles
    try:
        db.accounts.update_one({"_id": acct["_id"]}, {"$addToSet": {"roles": "influencer"}})
    except Exception:
        pass
    return roles + ["influencer"]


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
        return b64_or_url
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
            return resp.json().get("secure_url", b64_or_url)
        # FIX: a non-200 response from Cloudinary (bad signature, invalid
        # folder, quota, etc.) previously logged NOTHING at all — worse
        # than the exception branch below, which at least prints something.
        # This is purely additive logging — no return-value/behavior change
        # for any existing caller (stores, categories, sliders, etc.).
        print(f"[CDN] upload rejected: status={resp.status_code} body={resp.text[:300]}")
    except Exception as e:
        print(f"[CDN] upload failed: {e}")
    return b64_or_url

def _cloudinary_upload_video(b64_data: str, folder: str = "offro") -> str:
    """Upload an mp4 video to Cloudinary → returns permanent secure_url.
    Falls back to the raw b64 string if Cloudinary is not configured."""
    import os as _cld_os2, hashlib as _cld_hash2, time as _cld_time2
    try:
        import requests as _cld_req2
    except ImportError:
        return b64_data
    cloud   = _cld_os2.getenv("CLOUDINARY_CLOUD_NAME", "")
    api_key = _cld_os2.getenv("CLOUDINARY_API_KEY", "")
    secret  = _cld_os2.getenv("CLOUDINARY_API_SECRET", "")
    if not (cloud and api_key and secret):
        return b64_data
    if b64_data.startswith("http://") or b64_data.startswith("https://"):
        return b64_data
    data_str  = b64_data.split(",", 1)[-1] if "," in b64_data else b64_data
    timestamp = str(int(_cld_time2.time()))
    # Cloudinary signs only the upload params (sorted) - NOT file, api_key,
    # cloud_name or resource_type. Including resource_type=video made every
    # video upload fail with "Invalid Signature" (silently swallowed below).
    sig_str   = "folder=" + folder + "&timestamp=" + timestamp + secret
    signature = _cld_hash2.sha1(sig_str.encode()).hexdigest()
    try:
        resp = _cld_req2.post(
            "https://api.cloudinary.com/v1_1/" + cloud + "/video/upload",
            data={
                "file":          "data:video/mp4;base64," + data_str,
                "folder":        folder,
                "resource_type": "video",
                "timestamp":     timestamp,
                "api_key":       api_key,
                "signature":     signature,
            },
            timeout=90,
        )
        if resp.status_code == 200:
            return resp.json().get("secure_url", b64_data)
        print(f"[CDN] video upload rejected: status={resp.status_code} body={resp.text[:300]}")
    except Exception as e:
        print(f"[CDN] video upload failed: {e}")
    return b64_data


def _make_thumb_url(cdn_url: str, w: int = 300) -> str:
    from services import r2_storage as _r2
    if _r2.is_r2_url(cdn_url):
        return _r2.thumb_url_for(cdn_url)
    if "cloudinary.com" in str(cdn_url):
        return cdn_url.replace("/upload/", f"/upload/w_{w},c_fill,q_auto,f_auto/")
    return ""

router = APIRouter(tags=["Admin"])

def create_token(): return str(uuid.uuid4())

def generate_qr_base64(store_id: str) -> str:
    qr = qrcode.QRCode(version=1, box_size=8, border=2)
    qr.add_data(f"localsaver://redeem?store_id={store_id}")
    qr.make(fit=True)
    img = qr.make_image(fill_color="#3E5F55", back_color="white")
    buf = io.BytesIO(); img.save(buf, format="PNG"); buf.seek(0)
    return "data:image/png;base64," + base64.b64encode(buf.read()).decode()

def get_current_admin(request: Request):
    """Resolve the current admin from a dashboard_users session (created only by the PIN + OTP sign-in)."""
    token = request.cookies.get("admin_token") or \
            request.headers.get("Authorization", "").replace("Bearer ", "")
    if not token: raise HTTPException(401, "Not authenticated")

    du = db.dashboard_users.find_one({"token": token})
    if du:
        if du.get("status") in ("disabled", "suspended"):
            raise HTTPException(403, "Account is " + du.get("status", "disabled"))
        # Update activity
        try:
            db.dashboard_users.update_one({"_id": du["_id"]}, {"$set": {"last_active_at": datetime.utcnow()}})
        except Exception:
            pass
        # Resolve role
        role = db.dashboard_roles.find_one({"_id": du["role_id"]}) if du.get("role_id") else None
        if not role:
            role = {"role_name": "Unknown", "permissions": {}}
        du["role"] = role
        du["role_name"] = role.get("role_name", "Unknown")
        du["permissions"] = role.get("permissions", {})
        du["assigned_cities"] = du.get("assigned_cities", [])
        return du

    # No other credential is accepted. The old `admins.token` (username/password) sessions were retired (Patch B): they bypassed PIN + OTP.
    raise HTTPException(403, "Invalid session")


def _check_perm(a, module, action):
    """Check if the current admin has a specific permission. Super Admin bypasses."""
    if a.get("role_name") == "Super Admin":
        return
    perms = a.get("permissions", {})
    mod_perms = perms.get(module, {})
    if not mod_perms.get(action, False):
        raise HTTPException(403, "Access denied: Missing " + action + " permission for " + module)


def _city_filter(a):
    """Return a MongoDB query fragment restricting data to the admin's assigned cities."""
    return _dc.city_query(a)

def _scope(a, id_fields=("merchant_id",), phone_fields=()):
    """Data scope of the current dashboard user: the existing city scope (unchanged) AND, for a country-restricted user, the
    country of the record's owner account. No country on the user (every legacy user) / Super Admin = exactly _city_filter(a)."""
    city = _city_filter(a)
    iso = _dc.scope(a)
    if not iso:
        return city
    ctry = _dc.owned_query(iso, id_fields, phone_fields)
    return {"$and": [x for x in (city, ctry) if x]}


def _country_only(a, id_fields=("merchant_id",), phone_fields=()):
    """Country scope WITHOUT the city part - for collections that carry no city (orders, reviews ...). {} = unrestricted."""
    iso = _dc.scope(a)
    return _dc.owned_query(iso, id_fields, phone_fields) if iso else {}


_REVIEW_REF = {   # review kind -> (reference collection, review field holding its id, owner id fields, owner phone fields)
    "store":      ("stores", "store_id", ("merchant_id",), ("merchant_phone", "phone")),
    "product":    ("merchant_products", "product_id", ("merchant_id",), ("merchant_phone",)),
    "influencer": ("influencers", "influencer_id", ("account_id",), ("phone",)),
}


def _ids_in_country(a, kind):
    """str ids of the stores / products / influencers inside the admin's country AND assigned cities (None = unrestricted)."""
    if not _dc.restricted(a):
        return None
    coll, _f, idf, phf = _REVIEW_REF[kind]
    return {str(d["_id"]) for d in db[coll].find(_scope(a, idf, phf), {"_id": 1})}


def _guard_review(a, coll_name, review_id, kind):
    """Country + city guard for a review id endpoint. Called BEFORE the endpoint's own try/except so the 404 is not rewritten.
    A review that does not exist falls through to the endpoint's own 'not found' answer."""
    if not _dc.restricted(a):
        return
    try:
        rv = db[coll_name].find_one({"_id": ObjectId(review_id)})
    except Exception:
        return
    if not rv:
        return
    coll, fld, idf, phf = _REVIEW_REF[kind]
    ref = None
    try:
        ref = db[coll].find_one({"_id": ObjectId(str(rv.get(fld) or ""))})
    except Exception:
        ref = None
    _dc.require_record(a, ref, idf, phf)
    _dc.require_city(a, ref)


def _scan_counts(accts) -> dict:
    """{account id (str): number of RECORDED successful QR scans}. A scan is one `redemptions` record (written by POST /user/redeem
    only after every check passed), so failed / refused scans are never in it. Shown value = the larger of this and the account's
    stored `scans` counter: the counter carries scans migrated from the old app and is now also incremented by /user/redeem, while
    the records cover accounts whose counter lagged behind. Accounts with no scans show 0."""
    ids = [str(x["_id"]) for x in accts]
    out = {i: 0 for i in ids}
    if ids:
        for row in db.redemptions.aggregate([{"$match": {"user_id": {"$in": ids}}}, {"$group": {"_id": "$user_id", "n": {"$sum": 1}}}]):
            out[str(row["_id"])] = int(row["n"])
    return {str(x["_id"]): max(out.get(str(x["_id"]), 0), _int0(x.get("scans"))) for x in accts}


def _int0(v) -> int:
    try:
        return max(0, int(v or 0))
    except (TypeError, ValueError):
        return 0


def _acct_balance(acct: dict) -> tuple:
    """(visit, pool) = the REAL Rewards balance: `visit_points` / `pool_points`, the fields the app, vouchers, Share & Earn and Pay by Points
    all read and write. The old `visit_pts` / `pool_pts` names are only a fallback for a document that has no real field at all
    (`visit_pts` is a lifetime QR counter that never goes down, so preferring it showed a stale balance after any deduction)."""
    def n(v):
        try:
            return int(v or 0)
        except (TypeError, ValueError):
            return 0
    visit = acct["visit_points"] if "visit_points" in acct else acct.get("visit_pts")
    pool = acct["pool_points"] if "pool_points" in acct else acct.get("pool_pts")
    return n(visit), n(pool)


def _guard_account(a, acct):
    """404 when a country-restricted user asks for an account of another country (or one whose country cannot be told), or a city-
    restricted user for an account outside their assigned cities."""
    _dc.require_account(a, acct)
    _dc.require_city(a, acct)


def _slider_city_ok(a, d) -> bool:
    """City rule for a promo slider. A slider with a city (the mirror of an approved merchant banner) follows that city; a merchant's slider
    whose city cannot be told follows its source banner and is otherwise hidden; a global OffrO slider has NO city and stays as it was."""
    if _dc.city_scope(a) is None:
        return True
    if d.get("city"):
        return _dc.city_allows(a, d)
    if d.get("source_banner_id") or d.get("merchant_id") or d.get("merchant_phone"):
        src = None
        try:
            if d.get("source_banner_id"):
                src = db.merchant_banners.find_one({"_id": ObjectId(str(d["source_banner_id"]))})
        except Exception:
            src = None
        return _dc.city_allows(a, src)
    return True


def _guard_banner(a, bid):
    """Country + city guard for the merchant-banner id endpoints (no-op for unrestricted users)."""
    if not _dc.restricted(a):
        return
    try:
        b = db.merchant_banners.find_one({"_id": ObjectId(bid)})
    except Exception:
        b = None
    sl = None
    if b is None:                                   # promo_sliders mirror of an approved banner: follow its source banner
        try:
            sl = db.promo_sliders.find_one({"_id": ObjectId(bid)})
            if sl:
                b = sl
                if sl.get("source_banner_id"):
                    b = db.merchant_banners.find_one({"_id": ObjectId(str(sl["source_banner_id"]))}) or sl
        except Exception:
            b = None
    if b is None:
        raise HTTPException(404, "Not found")
    if _dc.scope(a):
        _dc.require_record(a, b, ("merchant_id",), ("merchant_phone",))
    if sl is not None:
        if not _slider_city_ok(a, sl):
            raise HTTPException(404, "Not found")
    else:
        _dc.require_city(a, b)


def _guard_store(a, store):
    _dc.require_record(a, store, ("merchant_id",), ("merchant_phone", "phone"))
    _dc.require_city(a, store)


def _safe_date(v, field):
    """Return a date string WITHOUT corrupting 'DD Mon YYYY' format.
    Handles: ISO datetime (YYYY-MM-DDTHH:MM:SS), ISO date (YYYY-MM-DD),
    'DD Mon YYYY' (e.g. '12 Aug 2026'), datetime objects, and empty.
    NEVER truncates 'DD Mon YYYY' to 10 chars — that produces '12 Aug 202'
    which JavaScript parses as year 202 AD, causing false 'expired' status."""
    raw = v.get(field, "") if isinstance(v, dict) else ""
    if not raw:
        return ""
    if isinstance(raw, datetime):
        return raw.strftime("%Y-%m-%d")
    s = str(raw).strip()
    if not s:
        return ""
    # ISO format: YYYY-MM-DD... -> first 10 chars is the date part
    if len(s) >= 10 and s[4] == '-' and s[7] == '-':
        return s[:10]
    # 'DD Mon YYYY' (11 chars) or any other non-ISO format — return as-is
    return s

def _safe_logo(v):
    """Return the best available logo URL from a product/voucher record.
    Merchant vouchers store image as 'logo_url', admin products use 'logo'."""
    for k in ("logo_url", "logo", "logo_thumb", "image_url"):
        val = str(v.get(k, "") or "").strip()
        if val:
            return val
    return ""

def _safe_city(v):
    """Return city from the record, with fallback to store lookup if missing.
    Self-heals old records that were created before the city fix."""
    city = str(v.get("city", "") or "").strip()
    if city:
        return city
    store_id = str(v.get("store_id", "") or "").strip()
    if store_id:
        try:
            from bson import ObjectId as _OID
            st = db.stores.find_one({"_id": _OID(store_id)}, {"city": 1})
            if st and st.get("city"):
                return st["city"]
        except Exception:
            pass
        st = db.stores.find_one({"store_id": store_id}, {"city": 1})
        if st and st.get("city"):
            return st["city"]
    return ""

def seed_admin():
    # (Patch B) The old default admin account is no longer created, and nothing is printed about credentials.
    if not db.categories.find_one({"_v": 2}):
        # Migrate flat-string categories → rich object model (v2)
        # Preserve any images already uploaded to existing rich-format docs
        preserved = {}
        for old_cat in db.categories.find({"name": {"$exists": True}, "_v": {"$ne": 2}}, {"_id": 0}):
            if old_cat.get("image_url"):
                preserved[old_cat["name"]] = old_cat["image_url"]
        db.categories.drop()
        default_cats = [
            {"_v":2,"name":"Restaurant","subtitle":"500+ places","sort_order":1,"icon":"🍽️","status":"active"},
            {"_v":2,"name":"Grocery","subtitle":"Fresh & daily","sort_order":2,"icon":"🛒","status":"active"},
            {"_v":2,"name":"Pharmacy","subtitle":"Health essentials","sort_order":3,"icon":"💊","status":"active"},
            {"_v":2,"name":"Electronics","subtitle":"Trending gadgets","sort_order":4,"icon":"📱","status":"active"},
            {"_v":2,"name":"Fashion","subtitle":"New arrivals","sort_order":5,"icon":"👗","status":"active"},
            {"_v":2,"name":"Bakery","subtitle":"Fresh baked daily","sort_order":6,"icon":"🎂","status":"active"},
            {"_v":2,"name":"Salon","subtitle":"Look your best","sort_order":7,"icon":"💇","status":"active"},
            {"_v":2,"name":"Fitness","subtitle":"Stay strong","sort_order":8,"icon":"🏋️","status":"active"},
            {"_v":2,"name":"Hospital","subtitle":"Care & wellness","sort_order":9,"icon":"🏥","status":"active"},
            {"_v":2,"name":"Education","subtitle":"Learn & grow","sort_order":10,"icon":"📚","status":"active"},
            {"_v":2,"name":"Automobile","subtitle":"Drive & repair","sort_order":11,"icon":"🚗","status":"active"},
            {"_v":2,"name":"Other","subtitle":"More near you","sort_order":12,"icon":"🏪","status":"active"},
        ]
        for cat in default_cats:
            cat["image_url"] = preserved.get(cat["name"], "")
        db.categories.insert_many(default_cats)
        print(f"[INIT] Categories migrated to v2. Preserved images for: {list(preserved.keys())}")
    if not db.pricing.find_one({}):
        db.pricing.insert_one({"gst_percent": 18, "plans": [
            {"id": "1month",  "label": "1 Month",   "price": 499},
            {"id": "3months", "label": "3 Months",  "price": 1299},
            {"id": "6months", "label": "6 Months",  "price": 2299},
            {"id": "12months","label": "12 Months", "price": 3999},
        ]})

# ===================== AUTH =====================

# ── Predefined city→area map (mirrors public.py for admin use) ──
ADMIN_CITY_AREAS = {
    "ballari":  ["Cowl Bazaar","Gandhi Nagar","Cantonment","Bellary Fort","M.G. Road",
                 "Hosapete Road","Civil Station","Sanganakal Road","Shivappa Nayaka Circle",
                 "Humnabad Road","Kudligi Road","Raichur Road","Kottur","Kampli","Siruguppa"],
    "bengaluru":["Indiranagar","Koramangala","Jayanagar","Whitefield","HSR Layout",
                 "Marathahalli","BTM Layout","Electronic City","JP Nagar","Rajajinagar",
                 "Malleshwaram","Yelahanka","Hebbal","Domlur","Majestic","KR Market"],
    "hyderabad":["Banjara Hills","Jubilee Hills","Gachibowli","Hitech City","Madhapur",
                 "Ameerpet","Begumpet","Secunderabad","Dilsukhnagar","Kukatpally","Kondapur"],
    "hubli":    ["Old Hubli","Vidyanagar","Deshpande Nagar","Keshwapur","Gokul Road","Navanagar"],
    "dharwad":  ["PB Road","Saraswathipuram","Sadashivnagar","Shirur Park","Saptapur"],
    "mysuru":   ["Jayalakshmipuram","Vijayanagar","Kuvempunagar","Gokulam","Saraswathipuram"],
}

@router.get("/areas")
def admin_get_areas(city: str = "", country: str = None, a=Depends(get_current_admin)):
    """Areas of a city for the dashboard's store / merchant forms. Needs a dashboard session AND view access to Stores, Accounts or
    Cities. A country-restricted user only ever gets their own country's areas. Blank city -> []; see services/areas.py."""
    from services import areas as _areas
    from services.owner_country import requested_country as _rc
    if a.get("role_name") != "Super Admin":
        perms = a.get("permissions", {}) or {}
        if not any((perms.get(m, {}) or {}).get("view") for m in ("Stores", "Accounts", "Cities")):
            raise HTTPException(403, "Access denied: Missing view permission for Stores")
    iso = _rc(country)
    own = _dc.scope(a)
    if own:                                                    # restricted user: only their own country, whatever was asked
        iso = own if iso in (None, own) else "!invalid"
    return {"areas": _areas.areas_for(city, ADMIN_CITY_AREAS, iso)}

@router.post("/login")
def admin_login(data: dict = None):
    """RETIRED (Patch B). This username/password route used to issue an admin session with no PIN and no OTP. It no longer reads the database,
    creates a session or sets a cookie. Admins sign in at /admin (mobile + PIN + SMS code, POST /admin/auth/login)."""
    return JSONResponse(
        {"detail": "This sign-in method has been retired. Please sign in at /admin with your mobile number, PIN and SMS code."},
        status_code=410)

@router.post("/logout")
def admin_logout(request: Request):
    # Clear session token from dashboard_users if RBAC user
    token = request.cookies.get("admin_token", "")
    if token:
        try:
            db.dashboard_users.update_one({"token": token}, {"$set": {"token": None}})
        except Exception:
            pass
        try:
            user = db.dashboard_users.find_one({"token": token})
            if user:
                from routers.dashboard_auth import log_activity
                log_activity(request, user["_id"], user.get("full_name", ""), user.get("mobile", ""),
                             "Auth", "LOGOUT")
        except Exception:
            pass
    res = JSONResponse({"message": "Logged out"})
    res.delete_cookie("admin_token", samesite="Lax")
    # Trusted device cookie is preserved — user stays trusted on this device
    return res

# ===================== CATEGORIES =====================

@router.get("/categories")
def get_categories(a=Depends(get_current_admin)):
    cats = list(db.categories.find({"status":{"$ne":"deleted"}}, {"_id":0}).sort("sort_order",1))
    return cats

@router.post("/categories")
def add_category(data: dict, a=Depends(get_current_admin)):
    _check_perm(a, "Categories", "add")
    name = data.get("name", "").strip()
    if not name: raise HTTPException(400, "Name required")
    # Only block if a NON-deleted category with this name exists
    if db.categories.find_one({"name": name, "status": {"$ne": "deleted"}}):
        raise HTTPException(400, "Category already exists")
    max_order = db.categories.find_one(sort=[("sort_order", -1)]) or {}
    sort_order = (max_order.get("sort_order", 0) or 0) + 1
    obj = {
        "_v": 2,
        "name": name,
        "subtitle": data.get("subtitle", ""),
        "icon": data.get("icon", "🏪"),
        "image_url": data.get("image_url", ""),
        "sort_order": sort_order,
        "status": "active",
    }
    if data.get("names"):
        from services import category_names as _cn
        try:
            obj["names"] = _cn.clean(data.get("names"))
        except ValueError as e:
            raise HTTPException(400, str(e))
    db.categories.insert_one(obj)
    return _category_list()

@router.put("/categories/{name}")
def update_category(name: str, data: dict, a=Depends(get_current_admin)):
    _check_perm(a, "Categories", "edit")
    upd = {}
    if "image_url"  in data: upd["image_url"]  = data["image_url"]
    if "subtitle"   in data: upd["subtitle"]    = data["subtitle"]
    if "icon"       in data: upd["icon"]        = data["icon"]
    if "sort_order" in data: upd["sort_order"]  = int(data["sort_order"])
    if "status"     in data: upd["status"]      = data["status"]
    if "names"      in data:
        from services import category_names as _cn
        try:
            upd["names"] = _cn.clean(data["names"])
        except ValueError as e:
            raise HTTPException(400, str(e))
    if upd:
        db.categories.update_one({"name": name}, {"$set": upd})
    return _category_list()

@router.post("/categories/{name}/upload-image")
async def upload_category_image(name: str, file: UploadFile = File(...), a=Depends(get_current_admin)):
    _check_perm(a, "Categories", "edit")
    """Upload an image for a category card.
    Uses Cloudinary if configured, otherwise stores as base64 directly in MongoDB.
    Always works regardless of Cloudinary configuration.
    """
    import base64 as b64mod, os as _upl_os
    print(f"[UPLOAD] Category image upload started: name='{name}', content_type='{file.content_type}'")
    raw = await file.read()
    if not raw:
        print(f"[UPLOAD] ERROR: Empty file for category '{name}'")
        raise HTTPException(400, "Empty file received.")
    if len(raw) > 5 * 1024 * 1024:
        print(f"[UPLOAD] ERROR: File too large ({len(raw)} bytes) for category '{name}'")
        raise HTTPException(400, "File too large — maximum 5 MB.")
    # Broad find — works regardless of status field presence
    existing = db.categories.find_one({"name": name})
    if not existing:
        print(f"[UPLOAD] ERROR: Category '{name}' not found in DB")
        # List available categories for debugging
        all_cats = [c.get("name","?") for c in db.categories.find({}, {"name":1,"_id":0})]
        print(f"[UPLOAD] Available categories: {all_cats}")
        raise HTTPException(404, f"Category '{name}' not found. Available: {all_cats}")
    content_type = file.content_type or "image/jpeg"
    b64 = f"data:{content_type};base64," + b64mod.b64encode(raw).decode()
    # Try Cloudinary first; fall back to base64 in MongoDB if not configured
    cloud  = _upl_os.getenv("CLOUDINARY_CLOUD_NAME", "")
    api_key= _upl_os.getenv("CLOUDINARY_API_KEY", "")
    secret = _upl_os.getenv("CLOUDINARY_API_SECRET", "")
    image_url = b64   # default: base64 fallback
    via = "base64"
    from services import r2_storage as _r2
    if (cloud and api_key and secret) or _r2.is_configured():
        print(f"[UPLOAD] Trying CDN storage for category '{name}'...")
        cdn = _cloudinary_upload(b64, folder="offro/categories")
        if cdn and cdn.startswith("http"):
            image_url = cdn
            via = "r2" if _r2.is_r2_url(cdn) else "cloudinary"
            print(f"[UPLOAD] CDN success via {via}")
        else:
            print(f"[WARN] Cloudinary upload failed for category '{name}', using base64 fallback")
    else:
        print(f"[UPLOAD] Cloudinary not configured — saving as base64 (size: {len(b64)} chars)")
    result = db.categories.update_one({"name": name}, {"$set": {"image_url": image_url}})
    print(f"[UPLOAD] DB update: matched={result.matched_count}, modified={result.modified_count}")
    return {"image_url": image_url, "via": via, "size_bytes": len(raw)}

@router.post("/categories/reinit")
def reinit_categories(a=Depends(get_current_admin)):
    _check_perm(a, "Categories", "edit")
    """Force re-initialize all categories to v2 defaults. Preserves existing images."""
    preserved = {}
    for cat in db.categories.find({"name": {"$exists": True}}, {"_id": 0}):
        if cat.get("image_url"):
            preserved[cat["name"]] = cat["image_url"]
    db.categories.drop()
    default_cats = [
        {"_v":2,"name":"Restaurant","subtitle":"500+ places","sort_order":1,"icon":"🍽️","status":"active"},
        {"_v":2,"name":"Grocery","subtitle":"Fresh & daily","sort_order":2,"icon":"🛒","status":"active"},
        {"_v":2,"name":"Pharmacy","subtitle":"Health essentials","sort_order":3,"icon":"💊","status":"active"},
        {"_v":2,"name":"Electronics","subtitle":"Trending gadgets","sort_order":4,"icon":"📱","status":"active"},
        {"_v":2,"name":"Fashion","subtitle":"New arrivals","sort_order":5,"icon":"👗","status":"active"},
        {"_v":2,"name":"Bakery","subtitle":"Fresh baked daily","sort_order":6,"icon":"🎂","status":"active"},
        {"_v":2,"name":"Salon","subtitle":"Look your best","sort_order":7,"icon":"💇","status":"active"},
        {"_v":2,"name":"Fitness","subtitle":"Stay strong","sort_order":8,"icon":"🏋️","status":"active"},
        {"_v":2,"name":"Hospital","subtitle":"Care & wellness","sort_order":9,"icon":"🏥","status":"active"},
        {"_v":2,"name":"Education","subtitle":"Learn & grow","sort_order":10,"icon":"📚","status":"active"},
        {"_v":2,"name":"Automobile","subtitle":"Drive & repair","sort_order":11,"icon":"🚗","status":"active"},
        {"_v":2,"name":"Other","subtitle":"More near you","sort_order":12,"icon":"🏪","status":"active"},
    ]
    for cat in default_cats:
        cat["image_url"] = preserved.get(cat["name"], "")
    db.categories.insert_many(default_cats)
    print(f"[REINIT] Categories re-initialized. Preserved images: {list(preserved.keys())}")
    return _category_list()

@router.delete("/categories/{name}")
def delete_category(name: str, a=Depends(get_current_admin)):
    _check_perm(a, "Categories", "delete")
    db.categories.update_one({"name": name}, {"$set": {"status": "deleted"}})
    return _category_list()

def _category_list():
    return list(db.categories.find({"status":{"$ne":"deleted"}}, {"_id":0}).sort("sort_order",1))

# ===================== PRICING & PLANS =====================

def _influencer_subscription_block(doc: dict) -> dict:
    """Reads the Influencer Subscription config out of the single db.pricing
    document (same 'one config doc' pattern as gst_percent/plans/banner
    pricing above — no separate collection). gst_amount/total are always
    RECOMPUTED here from fee+gst_percent, never read back from storage, so
    admin UI display and the actual charge (routers/users.py) can never
    drift apart from a stale cached total."""
    infsub = (doc or {}).get("influencer_subscription", {}) or {}
    fee = float(infsub.get("fee", 0) or 0)
    gst_percent = float(infsub.get("gst_percent", (doc or {}).get("gst_percent", 18)) or 0)
    enabled = bool(infsub.get("enabled", False))
    gst_amount = round(fee * gst_percent / 100, 2)
    total = round(fee + gst_amount, 2)
    return {
        "fee": fee,
        "gst_percent": gst_percent,
        "gst_amount": gst_amount,
        "total": total,
        "enabled": enabled,
    }

@router.get("/pricing")
def get_pricing(a=Depends(get_current_admin)):
    doc = db.pricing.find_one({}) or {"gst_percent": 18, "plans": []}
    return {
        "gst_percent": doc.get("gst_percent", 18),
        "plans": doc.get("plans", []),
        "conversion_rate": doc.get("conversion_rate", 0.10),  # default ₹0.10 per point
        "min_withdraw_points": doc.get("min_withdraw_points", 200),
        "free_product_limit": doc.get("free_product_limit"),
        "product_max_validity_days": doc.get("product_max_validity_days"),
        "influencer_subscription": _influencer_subscription_block(doc),
    }

@router.put("/pricing")
def update_pricing(data: dict, a=Depends(get_current_admin)):
    _check_perm(a, "Settings", "edit")
    """Update GST %, plan prices, withdrawal conversion rate, and standard product limit."""
    doc = db.pricing.find_one({})
    update = {}
    if "gst_percent" in data: update["gst_percent"] = float(data["gst_percent"])
    if "plans" in data: update["plans"] = data["plans"]
    if "conversion_rate" in data: update["conversion_rate"] = float(data["conversion_rate"])
    if "min_withdraw_points" in data: update["min_withdraw_points"] = int(data["min_withdraw_points"])
    for _k, _fn, _min in (("free_product_limit", int, 0), ("product_max_validity_days", int, 1)):
        if _k in data and data[_k] not in (None, ""):
            try:
                _v = _fn(data[_k])
            except (TypeError, ValueError):
                raise HTTPException(400, f"{_k} must be a number")
            if _v < _min:
                raise HTTPException(400, f"{_k} cannot be less than {_min}")
            update[_k] = _v
    if "influencer_subscription" in data:
        isub = data.get("influencer_subscription") or {}
        update["influencer_subscription"] = {
            "fee":         max(0.0, float(isub.get("fee", 0) or 0)),
            "gst_percent": max(0.0, float(isub.get("gst_percent", 18) or 0)),
            "enabled":     bool(isub.get("enabled", False)),
        }
    if doc: db.pricing.update_one({"_id": doc["_id"]}, {"$set": update})
    else: db.pricing.insert_one(update)
    return {"message": "Pricing updated"}

# ===================== TERMS & CONDITIONS =====================

@router.get("/terms/{type}")
def get_terms(type: str, a=Depends(get_current_admin)):
    if type not in ("merchant", "user"): raise HTTPException(400, "type must be merchant or user")
    doc = db.terms.find_one({"type": type}) or {}
    return {"type": type, "content": doc.get("content", "")}

@router.put("/terms/{type}")
def update_terms(type: str, data: dict, a=Depends(get_current_admin)):
    _check_perm(a, "Settings", "edit")
    if type not in ("merchant", "user"): raise HTTPException(400, "type must be merchant or user")
    content = data.get("content", "")
    doc = db.terms.find_one({"type": type})
    if doc: db.terms.update_one({"_id": doc["_id"]}, {"$set": {"content": content, "updated_at": datetime.utcnow()}})
    else: db.terms.insert_one({"type": type, "content": content, "updated_at": datetime.utcnow()})
    return {"message": "Terms updated"}

# ===================== MERCHANTS =====================

@router.get("/merchants")
def list_merchants(a=Depends(get_current_admin)):
    # DEPRECATED: Use /accounts?role=merchant instead. Kept for store creation dropdown.
    _q = {"roles": "merchant"}
    _iso = _dc.scope(a)
    if _iso:
        _q = {"$and": [_q, _dc.account_query(_iso)]}
    _cf = _city_filter(a)                          # assigned cities (the same filter as the Accounts list)
    if _cf:
        _q = {"$and": [_q, _cf]}
    return [{"_id": str(m["_id"]), "name": m.get("name"), "phone": m.get("phone"),
             "city": m.get("city"), "area": m.get("area"), "status": m.get("status", "active"),
             "country_iso": _iso_of(m),
             "store_count": db.stores.count_documents({"merchant_id": str(m["_id"])})}
            for m in db.accounts.find(_q)]

@router.put("/merchants/{id}")
def update_merchant(id: str, data: dict, a=Depends(get_current_admin)):
    _check_perm(a, "Merchants", "edit")
    upd = {f: data[f] for f in ["name","phone","city","area"] if data.get(f) is not None}
    if _dc.restricted(a):
        try:
            _guard_account(a, db.accounts.find_one({"_id": ObjectId(id)}))
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(404, "Not found")
        if "phone" in upd and _dc.scope(a):     # a phone change could move the account to another country
            _new = _countries_mod.account_country({"phone": upd["phone"]})
            if not _new or _new["iso"] != _dc.scope(a):
                raise HTTPException(403, "That phone number belongs to a country outside your access")
        if "city" in upd and not _dc.city_value_allowed(a, upd["city"]):     # nor may it be moved out of the user's assigned cities
            raise HTTPException(403, "You can only use your assigned cities")
    if upd:
        db.accounts.update_one({"_id": ObjectId(id)}, {"$set": upd})
        db.merchants.update_one({"_id": ObjectId(id)}, {"$set": upd})  # sync
    return {"message": "Updated"}

@router.put("/merchants/{id}/status")
def toggle_merchant(id: str, a=Depends(get_current_admin)):
    _check_perm(a, "Merchants", "edit")
    m = db.accounts.find_one({"_id": ObjectId(id)}) or db.merchants.find_one({"_id": ObjectId(id)})
    if not m: raise HTTPException(404, "Not found")
    _guard_account(a, m)
    ns = "inactive" if m.get("status") == "active" else "active"
    db.accounts.update_one({"_id": ObjectId(id)}, {"$set": {"status": ns}})
    db.merchants.update_one({"_id": ObjectId(id)}, {"$set": {"status": ns}})  # sync
    return {"status": ns}

@router.delete("/merchants/{id}")
def delete_merchant(id: str, a=Depends(get_current_admin)):
    _check_perm(a, "Merchants", "delete")
    if _dc.restricted(a):
        try:
            _guard_account(a, db.accounts.find_one({"_id": ObjectId(id)}))
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(404, "Not found")
    db.accounts.delete_one({"_id": ObjectId(id)})
    db.merchants.delete_one({"_id": ObjectId(id)})  # sync
    db.stores.delete_many({"merchant_id": id})
    return {"message": "Deleted"}


# ══════════════════════════════════════════════════════════════════
# UNIFIED ACCOUNTS — merged view of users + merchants
# ══════════════════════════════════════════════════════════════════

def _accounts_query(a, search: str = "", role: str = "", city: str = "") -> dict:
    """Mongo filter for the Accounts list: admin city scope + optional search / role / city."""
    import re as _re
    clauses = []
    scope = _city_filter(a)
    if scope:
        clauses.append(scope)
    _iso = _dc.scope(a)
    if _iso:
        clauses.append(_dc.account_query(_iso))
    search = (search or "").strip()
    if search:
        rx = {"$regex": _re.escape(search), "$options": "i"}
        # Name or phone, plus COUNTRY: the term can be a country name ("india", min 3 letters, any part of the name) or an ISO code
        # ("in", exact) of the one country master. It only widens what the SEARCH matches; the admin's own city and country scope
        # clauses above stay ANDed, so a restricted user searching another country's name gets nothing.
        _alts = [{"name": rx}, {"phone": rx}]
        _t = search.lower()
        for _c in _countries_mod.supported_countries():
            if _c["iso"].lower() == _t or (len(_t) >= 3 and _t in _c["name"].lower()):
                _alts.append(_dc.account_query(_c["iso"]))
        clauses.append({"$or": _alts})
    if city:
        clauses.append({"city": city})
    if role == "merchant_only":
        clauses.append({"roles": {"$in": ["merchant"], "$nin": ["user"]}})
    elif role == "both":
        clauses.append({"roles": {"$all": ["user", "merchant"]}})
    elif role == "user_only":
        clauses.append({"$or": [
            {"roles": {"$exists": False}},
            {"roles": {"$in": ["user"], "$nin": ["merchant"]}},
        ]})
    if not clauses:
        return {}
    return clauses[0] if len(clauses) == 1 else {"$and": clauses}


def _created_dt(v):
    """Account creation timestamp -> naive UTC datetime, or None.

    `created_at` is stored in two shapes: ISO strings (POST /user/register) and
    datetime objects (merchant app).  Both are naive UTC.  Missing / unparseable
    values (older records) return None instead of raising."""
    if isinstance(v, datetime):
        dt = v
    elif isinstance(v, str) and v.strip():
        txt = v.strip()
        if txt.endswith("Z"):
            txt = txt[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(txt)
        except ValueError:
            try:
                dt = datetime.strptime(txt[:10], "%Y-%m-%d")
            except ValueError:
                return None
    else:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _created_iso(v) -> str:
    """UTC ISO-8601 with a trailing Z (the dashboard renders it in IST), or ''."""
    dt = _created_dt(v)
    return dt.replace(microsecond=0).isoformat() + "Z" if dt else ""


@router.get("/accounts")
def list_accounts(
    a=Depends(get_current_admin),
    page: int = None,
    page_size: int = 20,
    search: str = "",
    role: str = "",
    city: str = "",
    sort: str = "",
):
    """Unified accounts view — single accounts collection. Bulletproof version.

    Without `page` this returns the full list exactly as before (other admin
    screens, e.g. the merchant phone lookup, rely on that). With `page` it
    returns one page: {items, total, page, page_size, pages, cities}, with
    search / role / city applied in the database BEFORE paging, and the
    per-account store/product/banner counts computed only for that page."""
    result = []
    _errors = []
    paged = page is not None
    meta = None

    try:
        if paged:
            page_size = max(1, min(int(page_size or 20), 100))
            query = _accounts_query(a, search, role, city)
            total = db.accounts.count_documents(query)
            pages = max(1, -(-total // page_size))
            page = min(max(1, int(page)), pages)
            if sort in ("created_asc", "created_desc"):
                # created_at is stored as both ISO strings and datetimes, which a
                # database sort cannot order together.  Sort the matched ids in
                # Python on the normalised timestamp (missing dates always last),
                # then load only the requested page.
                _rows = list(db.accounts.find(query, {"created_at": 1}))
                _dated = [(r["_id"], _created_dt(r.get("created_at"))) for r in _rows]
                _have = sorted((x for x in _dated if x[1] is not None),
                               key=lambda x: (x[1], str(x[0])), reverse=(sort == "created_desc"))
                _none = sorted((x for x in _dated if x[1] is None), key=lambda x: str(x[0]))
                _ids = [x[0] for x in _have + _none][(page - 1) * page_size: page * page_size]
                _by_id = {d["_id"]: d for d in db.accounts.find({"_id": {"$in": _ids}})}
                all_accounts = [_by_id[i] for i in _ids if i in _by_id]
            else:
                all_accounts = list(
                    db.accounts.find(query).sort("created_at", -1)
                    .skip((page - 1) * page_size).limit(page_size))
            cities = sorted(
                c for c in db.accounts.distinct("city", _accounts_query(a)) if c)
            meta = {"total": total, "page": page, "page_size": page_size,
                    "pages": pages, "cities": cities}
        else:
            all_accounts = list(db.accounts.find(_accounts_query(a)).sort("created_at", -1))
    except Exception as e:
        raise HTTPException(500, f"DB fetch failed: {e}")

    _scans = _scan_counts(all_accounts)
    for acct in all_accounts:
        try:
            phone   = str(acct.get("phone") or "")
            roles   = _dedupe_roles(acct)
            roles   = _sync_influencer_role(acct, roles)
            acct_id = str(acct["_id"])
            mid     = str(acct.get("merchant_id") or "")

            visit_pts, pool_pts = _acct_balance(acct)
            total_pts = visit_pts + pool_pts

            is_merchant = "merchant" in roles
            eff_mid = mid or (acct_id if is_merchant else "")

            # Build store query — handles all merchant_id variants + phone
            def _bsq(mv, aid, ph):
                parts = []
                if mv:  parts.append({"merchant_id": mv})
                if aid and aid != mv: parts.append({"merchant_id": aid})
                if ph:  parts.append({"merchant_phone": ph})
                if not parts: return {"_id": None}
                return parts[0] if len(parts) == 1 else {"$or": parts}

            bq = _bsq(eff_mid, acct_id, phone)
            active_sq = {"status": {"$in": ["active", "waiting_approval", "inactive"]}}
            if "$or" in bq:
                store_q = {"$and": [bq, active_sq]}
            else:
                store_q = {**bq, **active_sq}

            store_count   = int(db.stores.count_documents(store_q)         or 0)
            product_count = int(db.merchant_products.count_documents(
                {**bq, "status": {"$ne": "deleted"}}) or 0)
            banner_count  = int(db.merchant_banners.count_documents(bq)    or 0)

            # Auto-promote: if account has stores but no merchant role
            if store_count > 0 and "merchant" not in roles:
                try:
                    db.accounts.update_one(
                        {"_id": acct["_id"]},
                        {"$addToSet": {"roles": "merchant"}}
                    )
                except Exception:
                    pass
                roles = list(set(roles + ["merchant"]))
                is_merchant = True
                if not eff_mid:
                    eff_mid = acct_id

            # Country shown after the name: from the one country master (utils.phone.SUPPORTED_COUNTRIES) via utils.countries.
            # Blank (never an error) when the account has none and its number does not tell.
            try:
                from utils import countries as _ctry
                _cinfo = _ctry.account_country(acct) or {}
            except Exception:
                _cinfo = {}
            result.append({
                "account_id":    acct_id,
                "merchant_id":   eff_mid,
                "user_id":       acct.get("user_id", acct_id),
                "full_name":     str(acct.get("name") or ""),
                "mobile_number": phone,
                "country_iso":   _cinfo.get("iso", ""),
                "country_name":  _cinfo.get("name", ""),
                "country_flag":  _cinfo.get("flag", ""),
                "city":          str(acct.get("city") or ""),
                "roles":         roles,
                "status":        str(acct.get("status") or "active"),
                "total_points":  total_pts,
                "visit_pts":     visit_pts,
                "pool_pts":      pool_pts,
                "scans":         _scans.get(str(acct["_id"]), 0),
                "store_count":   store_count,
                "product_count": product_count,
                "banner_count":  banner_count,
                "created_at":    str(acct.get("created_at", ""))[:10],
                "created_at_iso": _created_iso(acct.get("created_at")),
            })
        except Exception as e:
            _errors.append({"id": str(acct.get("_id", "?")), "error": str(e)})
            continue

    # Attach errors at end for debugging (won't break the dashboard)
    if _errors:
        result.append({"_debug_errors": _errors, "account_id": "__errors__",
                        "full_name": f"[{len(_errors)} accounts had errors]",
                        "mobile_number": "", "city": "", "roles": ["__debug__"],
                        "status": "error", "total_points": 0, "store_count": 0,
                        "product_count": 0, "banner_count": 0, "created_at": ""})
    if paged:
        return {"items": [r for r in result if r.get("account_id") != "__errors__"], **meta}
    return result




@router.get("/accounts/debug")
def accounts_debug(a=Depends(get_current_admin)):
    """Debug endpoint — returns raw info about why accounts may fail."""
    try:
        _iso = _dc.scope(a)
        _q = _dc.account_query(_iso) if _iso else {}
        if _city_filter(a):                      # assigned cities, like the Accounts list
            _q = {"$and": [_q, _city_filter(a)]} if _q else _city_filter(a)
        count = db.accounts.count_documents(_q)
        sample = None
        err = None
        try:
            raw = db.accounts.find_one(_q)
            if raw:
                sample = {k: str(v)[:80] for k, v in raw.items() if k != '_id'}
                sample['_id'] = str(raw['_id'])
        except Exception as e2:
            err = str(e2)
        return {
            "ok": True,
            "accounts_count": count,
            "sample_account": sample,
            "sample_error": err,
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}

@router.post("/accounts/fix-roles")
def fix_account_roles(a=Depends(get_current_admin)):
    _check_perm(a, "Users", "edit")
    """
    Batch-fix: any account that has stores but lacks 'merchant' in roles
    gets merchant role added. Safe to run multiple times (idempotent).
    Returns a summary of accounts that were updated.
    """
    fixed = []
    skipped = 0
    _iso = _dc.scope(a)
    for acct in db.accounts.find(_dc.account_query(_iso) if _iso else {}):
        acct_id = str(acct["_id"])
        phone   = acct.get("phone", "")
        mid     = acct.get("merchant_id", acct_id)
        roles   = acct.get("roles", ["user"])

        phone_variants = []
        if phone:
            p = phone.strip().replace(" ", "").replace("-", "")
            last10 = p[-10:] if len(p) >= 10 else p
            phone_variants = list({p, last10, "+91" + last10, "91" + last10})
            # Phase D: a valid NON-Indian number must not be cut to its last 10 digits (it could match an Indian store).
            from utils import phone as _ph
            _r = _ph.parse(p) if _ph.intl_enabled() else None
            if _r is not None and _r.ok and _r.country != "IN":
                phone_variants = list(set(_ph.account_lookup_keys(p) + [_ph.owner_key(p)]))

        parts = [{"merchant_id": mid}, {"merchant_id": acct_id}]
        if phone_variants:
            parts.append({"merchant_phone": {"$in": phone_variants}})
        store_q = {"$or": parts}
        store_count = db.stores.count_documents(store_q)

        if store_count > 0 and "merchant" not in roles:
            db.accounts.update_one(
                {"_id": acct["_id"]},
                {"$addToSet": {"roles": "merchant"}}
            )
            fixed.append({
                "account_id": acct_id,
                "name":       acct.get("name", ""),
                "phone":      phone,
                "stores":     store_count,
                "old_roles":  roles,
                "new_roles":  list(set(roles + ["merchant"])),
            })
        else:
            skipped += 1

    return {
        "message": f"Fixed {len(fixed)} account(s). {skipped} already correct.",
        "fixed":   fixed,
    }


def _store_autopay(st):
    """Per-store AutoPay status for the Accounts -> View Stores table (read-only; a failure here never breaks the account view)."""
    try:
        from services import autopay as _ap
        return _ap.store_autopay(db, st)
    except Exception:
        return {"status": "inactive", "can_cancel": False, "cancel_pending": False}


@router.get("/accounts/{account_id}")
def get_account_detail(account_id: str, a=Depends(get_current_admin)):
    """Full account detail from unified accounts collection."""
    from bson import ObjectId
    acct = None
    try:
        acct = db.accounts.find_one({"_id": ObjectId(account_id)})
    except Exception:
        pass
    if not acct:
        # Fallback: try by user_id or merchant_id field
        acct = db.accounts.find_one({"$or": [
            {"user_id": account_id},
            {"merchant_id": account_id},
        ]})
    if not acct:
        raise HTTPException(404, "Account not found")
    _guard_account(a, acct)

    phone      = acct.get("phone", "")
    mid        = acct.get("merchant_id", "")
    acct_id    = str(acct["_id"])
    roles      = _dedupe_roles(acct)
    roles      = _sync_influencer_role(acct, roles)
    is_merchant = "merchant" in roles

    store_count   = 0
    banner_count  = 0
    voucher_count = 0
    subscriptions = []
    invoices      = []

    # Same fallback as list_accounts: mid may be absent; use acct_id for merchants
    eff_mid = mid or (acct_id if is_merchant else "")

    def _or_q(mid_v, ph_v):
        parts = []
        if mid_v: parts.append({"merchant_id": mid_v})
        if ph_v:  parts.append({"merchant_phone": ph_v})
        return {"$or": parts} if len(parts) > 1 else (parts[0] if parts else {"_id": None})

    # Query stores/products for ALL accounts (not just merchants) — handles
    # accounts created as "user" that also have stores linked via acct_id.
    def _broad_q(mid_v, acc_id, ph_v):
        parts = []
        if mid_v:  parts.append({"merchant_id": mid_v})
        if acc_id: parts.append({"merchant_id": acc_id})
        if ph_v:   parts.append({"merchant_phone": ph_v})
        if not parts: return {"_id": None}
        return {"$or": parts} if len(parts) > 1 else parts[0]

    broad_store_q = _broad_q(eff_mid, acct_id, phone)
    store_count   = db.stores.count_documents(broad_store_q)
    banner_count  = db.merchant_banners.count_documents(broad_store_q)
    voucher_count = db.merchant_products.count_documents(
        {**broad_store_q, "status": {"$ne": "deleted"}})

    # Auto-promote in detail view too
    if store_count > 0 and "merchant" not in roles:
        db.accounts.update_one({"_id": acct["_id"]}, {"$addToSet": {"roles": "merchant"}})
        roles = list(set(roles + ["merchant"]))
        is_merchant = True
        if not eff_mid: eff_mid = acct_id

    if eff_mid or phone:
        for s in db.subscriptions.find(
            broad_store_q
        ).sort("created_at", -1).limit(5):
            subscriptions.append({
                "plan":       s.get("plan",""),
                "store_name": s.get("store_name",""),
                "end_date":   str(s.get("end_date",""))[:10],
                "status":     s.get("status",""),
            })

    for inv in db.invoices.find(
            broad_store_q
        ).sort("created_at", -1).limit(10):
            invoices.append({
                "invoice_no":  inv.get("invoice_no",""),
                "store_name":  inv.get("store_name",""),
                "plan":        inv.get("plan",""),
                "total":       inv.get("total", inv.get("final_amount", 0)),
                "status":      inv.get("status",""),
                "created_at":  str(inv.get("created_at",""))[:10],
            })

    visit_pts, pool_pts = _acct_balance(acct)

    # Build stores list with status + product counts for View modal
    stores_list = []
    for st in db.stores.find(broad_store_q).sort("created_at", -1).limit(20):
        sid = str(st["_id"])
        s_prod = db.merchant_products.count_documents(
            {"store_id": sid, "status": {"$ne": "deleted"}})
        paid_sub_for_store = db.subscriptions.find_one(
            {"store_id": sid, "status": {"$in": ["paid","active"]}},
            {"plan": 1, "end_date": 1}
        )
        stores_list.append({
            "store_id":    sid,
            "store_name":  st.get("store_name",""),
            "category":    st.get("category",""),
            "city":        st.get("city",""),
            "status":      st.get("status","draft"),
            "product_count": s_prod,
            "subscription": {
                "plan":     paid_sub_for_store.get("plan","") if paid_sub_for_store else "",
                "end_date": str(paid_sub_for_store.get("end_date",""))[:10] if paid_sub_for_store else "",
            } if paid_sub_for_store else None,
            "autopay": _store_autopay(st),
        })

    return {
        "account_id":    acct_id,
        "user_id":       acct.get("user_id", acct_id),
        "merchant_id":   mid,
        "full_name":     acct.get("name", ""),
        "mobile_number": phone,
        "city":          acct.get("city", ""),
        "area":          acct.get("area", ""),
        "roles":         roles,
        "status":        acct.get("status", "active"),
        "visit_pts":     visit_pts,
        "pool_pts":      pool_pts,
        "total_pts":     visit_pts + pool_pts,
        "scans":         _scan_counts([acct]).get(acct_id, 0),
        "store_count":   store_count,
        "banner_count":  banner_count,
        "voucher_count": voucher_count,
        "subscriptions": subscriptions,
        "invoices":      invoices,
        "stores":        stores_list,
    }


_PTS_SUB, _PTS_SUB_REV, _PTS_SHARE = "STORE_SUBSCRIPTION", "STORE_SUBSCRIPTION_REVERSAL", "SHARE_AND_EARN"


def _iso(v) -> str:
    return v.strftime("%Y-%m-%dT%H:%M:%S") if isinstance(v, datetime) else (str(v) if v else "")


def _tx_ts(t: dict) -> str:
    return _iso(t.get("created_at")) or str(t.get("date") or "")


def _account_for_points(account_id: str, a):
    acct = None
    try:
        acct = db.accounts.find_one({"_id": ObjectId(account_id)})
    except Exception:
        pass
    if not acct:
        raise HTTPException(404, "Account not found")
    _guard_account(a, acct)
    return acct


def _store_purchase_rows(acct: dict) -> list:
    """Store Subscription payments made with Reward Points, from the existing `point_transactions` ledger (source STORE_SUBSCRIPTION),
    one row per subscription. Status: Success / Reversed (points returned) / Failed (the attempt closed without taking points)."""
    uid = str(acct["_id"])
    rows, seen = [], set()
    for t in db.point_transactions.find({"user_id": uid, "source": _PTS_SUB}).sort("created_at", -1):
        sid = str(t.get("subscription_id") or "")
        if sid in seen:
            continue
        seen.add(sid)
        rev = db.point_transactions.find_one({"user_id": uid, "source": _PTS_SUB_REV, "subscription_id": sid})
        reversed_ = t.get("status") == "REVERSED" or rev is not None
        rows.append({"subscription_id": sid, "store_name": t.get("store_name", ""), "plan": t.get("plan", ""),
                     "description": t.get("description", ""), "points": int(t.get("points") or 0), "date": _tx_ts(t),
                     "status": "Reversed" if reversed_ else "Success",
                     "reversed_at": _iso((rev or {}).get("created_at")) if reversed_ else ""})
    mids = [m for m in {str(acct["_id"]), str(acct.get("merchant_id") or "")} if m]
    for s in db.subscriptions.find({"merchant_id": {"$in": mids}, "payment_method": "REWARD_POINTS", "status": "failed"}):
        sid = str(s["_id"])
        if sid in seen:
            continue
        seen.add(sid)
        rows.append({"subscription_id": sid, "store_name": s.get("store_name", ""), "plan": s.get("plan", ""),
                     "description": f"{s.get('plan_label') or s.get('plan') or ''} Store Subscription", "points": int(s.get("points_redeemed") or 0),
                     "date": _iso(s.get("created_at")), "status": "Failed" if s.get("points_status") == "not_deducted" else "Reversed",
                     "reversed_at": ""})
    rows.sort(key=lambda r: r["date"], reverse=True)
    return rows


def _share_earn_rows(acct: dict) -> list:
    """Points earned through Share & Earn (ledger rows with source SHARE_AND_EARN) plus the referrer's referrals that have not paid out
    yet (pending / rejected), so the admin can see why. Read-only: attribution and the 30-day window are not touched."""
    uid = str(acct["_id"])
    rows, credited = [], set()
    for t in db.point_transactions.find({"user_id": uid, "source": _PTS_SHARE}).sort("created_at", -1):
        rid = str(t.get("referral_id") or "")
        credited.add(rid)
        ref = None
        try:
            ref = db.referrals.find_one({"_id": ObjectId(rid)}) if rid else None
        except Exception:
            ref = None
        ref = ref or {}
        rows.append({"referral_id": rid, "points": int(t.get("points") or 0), "customer": ref.get("recipient_phone_masked", ""),
                     "country": ref.get("recipient_country", ""), "date": _tx_ts(t), "status": "Credited"})
    for r in db.referrals.find({"referrer_id": uid, "status": {"$ne": "credited"}}).sort("created_at", -1).limit(100):
        if str(r["_id"]) in credited:
            continue
        rows.append({"referral_id": str(r["_id"]), "points": int(r.get("points") or 0), "customer": r.get("recipient_phone_masked", ""),
                     "country": r.get("recipient_country", ""), "date": _iso(r.get("created_at")),
                     "status": str(r.get("status") or "pending").capitalize()})
    rows.sort(key=lambda r: r["date"], reverse=True)
    return rows


@router.get("/accounts/{account_id}/points")
def get_account_points(account_id: str, a=Depends(get_current_admin)):
    """Account View > Points: overview, Store Purchases and Share & Earn, all read from the existing balance fields and ledger.
    QR scans are returned as a separate activity statistic (never as a points transaction)."""
    acct = _account_for_points(account_id, a)
    visit, pool = _acct_balance(acct)
    return {"overview": {"total_points": visit + pool, "visit_points": visit, "pool_points": pool,
                         "qr_scans": _scan_counts([acct]).get(str(acct["_id"]), 0)},
            "store_purchases": _store_purchase_rows(acct), "share_earn": _share_earn_rows(acct)}


@router.patch("/accounts/{account_id}/status")
def toggle_account_status(account_id: str, data: dict, a=Depends(get_current_admin)):
    _check_perm(a, "Users", "edit")
    """Toggle account status in unified accounts collection."""
    from bson import ObjectId
    new_status = data.get("status", "active")
    if _dc.restricted(a):
        try:
            _acct = db.accounts.find_one({"_id": ObjectId(account_id)})
        except Exception:
            _acct = None
        _guard_account(a, _acct)
    try:
        db.accounts.update_one(
            {"_id": ObjectId(account_id)},
            {"$set": {"status": new_status}}
        )
    except Exception:
        pass
    # Sync to legacy collections
    try:
        db.accounts.update_one({"_id": ObjectId(account_id)}, {"$set": {"status": new_status}})
    except Exception:
        pass
    return {"ok": True, "status": new_status}


@router.post("/accounts/{account_id}/process-deletion")
def process_account_deletion(account_id: str, data: dict, a=Depends(get_current_admin)):
    """Admin action to process a user's account deletion request.
    action='approve'  → permanently delete the account (purge all user data)
    action='reject'   → restore the account to active status (user can log in again)
    """
    _check_perm(a, "Users", "delete")
    from bson import ObjectId
    action = data.get("action", "approve")
    try:
        oid = ObjectId(account_id)
    except Exception:
        raise HTTPException(400, "Invalid account ID")

    acct = db.accounts.find_one({"_id": oid})
    if not acct:
        raise HTTPException(404, "Account not found")
    _guard_account(a, acct)
    if acct.get("status") != "delete_requested":
        raise HTTPException(400, "Account does not have a pending deletion request")

    # ── FIX: whole body wrapped so a real error (with detail) is always returned
    # as JSON instead of the connection dying mid-request (which the admin
    # dashboard's fetch() reports as a generic "Network error" with no detail).
    try:
        return _do_process_account_deletion(account_id, action, acct, oid, a)
    except HTTPException:
        raise
    except Exception as e:
        import traceback
        print(f"[DELETE-ERROR] account_id={account_id} action={action} error={e}")
        traceback.print_exc()
        raise HTTPException(500, f"Deletion processing failed: {e}")


def _do_process_account_deletion(account_id, action, acct, oid, a):
    if action == "approve":
        now_iso = datetime.utcnow().isoformat()
        orig_phone = acct.get("phone", "")
        # ── Resolve the merchant identity linked to stores/products/banners.
        # After the accounts migration, stores/vouchers/banners were written with
        # merchant_id = acct["merchant_id"] (legacy merchants._id) if present,
        # else acct["_id"] itself for post-migration merchants. Mirrors _mid() in merchant_app.py.
        mid = acct.get("merchant_id") or str(oid)

        # ══ CASCADE: mark this merchant's stores, products & banners as deleted ══
        # This immediately hides them from every customer-facing query in public.py,
        # which filters stores by status=="active" and products by
        # status=="approved"/approval_status=="approved".
        try:
            db.stores.update_many(
                {"merchant_id": mid},
                {"$set": {"status": "deleted", "is_deleted": True, "deleted_at": now_iso}})
        except Exception:
            pass
        try:
            db.merchant_products.update_many(
                {"merchant_id": mid, "status": {"$ne": "deleted"}},
                {"$set": {"status": "deleted", "is_active": False, "deleted_at": now_iso, "deleted_by": "merchant_removed"}})
        except Exception:
            pass
        try:
            banner_ids = [b["_id"] for b in db.merchant_banners.find({"merchant_id": mid}, {"_id": 1})]
            db.merchant_banners.update_many(
                {"merchant_id": mid},
                {"$set": {"is_active": False, "status": "deleted", "deleted_at": now_iso}})
            if banner_ids:
                bid_strs = [str(b) for b in banner_ids]
                db.promo_sliders.update_many(
                    {"source_banner_id": {"$in": bid_strs + banner_ids}},
                    {"$set": {"is_active": False}})
        except Exception:
            pass

        # ══ Close the re-registration loophole: blank the legacy db.merchants doc too ══
        # (account_login() falls back to db.merchants.find_one({"phone": ...}) for
        # pre-migration merchants — if we don't blank it, re-registering with the
        # same phone could resurrect the old merchant identity and its old store links.)
        try:
            if acct.get("merchant_id"):
                db.merchants.update_one(
                    {"_id": ObjectId(acct["merchant_id"])},
                    {"$set": {"status": "deleted", "token": None, "deleted_at": now_iso},
                     "$unset": {"phone": ""}})
        except Exception:
            pass
        if orig_phone:
            try:
                from routers.users import _phone_variants as _pv
                variants = _pv(orig_phone)
                db.merchants.update_many(
                    {"phone": {"$in": variants}},
                    {"$set": {"status": "deleted", "token": None, "deleted_at": now_iso},
                     "$unset": {"phone": ""}})
            except Exception:
                pass

        # Permanently purge: mark as deleted (keep record for audit, blank PII).
        # FIX: "phone" is under a unique+sparse index. Setting it to "" made every
        # 2nd+ deletion collide on the same empty string (E11000 duplicate key).
        # $unset removes the field so the sparse index excludes it.
        db.accounts.update_one({"_id": oid}, {
            "$set": {
                "status":        "deleted",
                "name":          "",
                "phone_variants": [],
                "city":          "",
                "visit_points":  0,
                "pool_points":   0,
                "token":         None,
                "deleted_at":    now_iso,
            },
            "$unset": {"phone": ""},
        })
        # Sync to legacy users
        try:
            db.users.update_one({"_id": oid}, {
                "$set": {"status": "deleted", "name": "", "token": None, "deleted_at": now_iso},
                "$unset": {"phone": ""},
            })
        except Exception:
            pass
        # Log activity
        try:
            db.activity_logs.insert_one({
                "user_id":   str(a.get("_id", "")),
                "user_name": a.get("full_name", ""),
                "module":    "Users",
                "action":    "delete",
                "detail":    f"Approved deletion request for account {account_id}",
                "timestamp":  datetime.utcnow(),
            })
        except Exception:
            pass
        print(f"[DELETE-APPROVE] Admin approved deletion of account {account_id}")
        return {"ok": True, "message": "Account permanently deleted."}

    elif action == "reject":
        # Restore to active
        db.accounts.update_one({"_id": oid}, {"$set": {
            "status":              "active",
            "delete_reason":       None,
            "delete_feedback":     None,
            "delete_requested_at": None,
            "token":               None,  # force re-login
        }})
        try:
            db.users.update_one({"_id": oid}, {"$set": {
                "status": "active", "token": None,
                "delete_reason": None, "delete_feedback": None,
            }})
        except Exception:
            pass
        try:
            db.activity_logs.insert_one({
                "user_id":   str(a.get("_id", "")),
                "user_name": a.get("full_name", ""),
                "module":    "Users",
                "action":    "edit",
                "detail":    f"Rejected deletion request, restored account {account_id}",
                "timestamp":  datetime.utcnow(),
            })
        except Exception:
            pass
        print(f"[DELETE-REJECT] Admin rejected deletion request for account {account_id}")
        return {"ok": True, "message": "Account restored to active. User can log in again."}

    raise HTTPException(400, "Invalid action. Use 'approve' or 'reject'.")



def _fmt_store_fast(s, sub_map, deal_map, merchants):
    """Format a store record for the admin list view."""
    sid      = str(s["_id"])
    sub      = sub_map.get(sid, {})
    deals    = deal_map.get(sid, [])
    mid      = s.get("merchant_id", "")
    merchant = merchants.get(mid, {})

    # Resolve image — CDN URL first (post-Cloudinary migration), then base64 fallbacks
    image = (s.get("image_url") or      # Cloudinary CDN URL (post-migration)
             s.get("image_thumb") or     # Cloudinary thumb URL
             s.get("image") or           # legacy base64 field
             s.get("store_image") or     # alternate base64 field
             s.get("_thumb") or          # old thumbnail base64
             (s.get("images") or [None])[0] or "")

    sub_plan   = sub.get("plan", "")
    raw_status = sub.get("status", "")
    # Derive effective subscription status from end_date (shared rule:
    # services/store_status.py - valid through the end date, IST).
    from services import store_status as _ss
    if not sub or not _ss.counts(raw_status):
        sub_status = "unpaid"
    else:
        _ed = _ss.parse_dt(sub.get("end_date"))
        if _ed is not None:
            sub_status = "expired" if _ss.is_expired(_ed) else "active"
        elif raw_status in ("active", "paid"):
            sub_status = "active"
        else:
            sub_status = "unpaid"
    sub_label  = f"{sub_plan} ({sub_status})" if sub_plan else ""

    # Format subscription end date for display
    _sub_ed = sub.get("end_date")
    if isinstance(_sub_ed, datetime):
        sub_end_date = _sub_ed.strftime("%d %b %Y")
    elif isinstance(_sub_ed, str) and _sub_ed:
        try:
            from datetime import datetime as _dt2
            _ep = _dt2.fromisoformat(_sub_ed.replace("Z", ""))
            sub_end_date = _ep.strftime("%d %b %Y")
        except Exception:
            sub_end_date = str(_sub_ed)[:10]
    else:
        sub_end_date = ""

    best_deal = max((d.get("discount", 0) for d in deals), default=0)
    # Country: the store's own `country` when it has one, else the owner account's (phone-derived). Names/codes from the country master.
    _ci = _countries_mod.country_info(str(s.get("country") or "").upper()) or _countries_mod.account_country(merchant)

    return {
        "_id":            sid,
        "country_iso":    _ci["iso"] if _ci else "",
        "country_name":   _ci["name"] if _ci else "",
        "country_flag":   _ci["flag"] if _ci else "",
        "country":        str(s.get("country") or ""),
        "store_name":     s.get("store_name", ""),
        "category":       s.get("category", ""),
        "city":           s.get("city", ""),
        "area":           s.get("area", ""),
        "address":        s.get("address", ""),
        "phone":          s.get("phone", ""),
        "status":         s.get("status", "active"),
        "is_new_in_town": s.get("is_new_in_town", False),
        "is_trending":    s.get("is_trending", False),
        "is_popular":     s.get("is_popular", False),
        "badge":          s.get("badge", ""),
        "points_per_scan":s.get("points_per_scan", 0),
        "rating":         s.get("admin_rating") or s.get("rating") or 0,
        "image":          image,
        "image_url":      image,  # also expose as image_url for JS consistency
        "merchant_id":    mid,
        "merchant_name":  merchant.get("name", s.get("merchant_name", "")),
        "merchant_phone": str(merchant.get("phone", s.get("merchant_phone", ""))),
        "subscription":   sub_label,
        "sub_plan":       sub_plan,
        "sub_status":     sub_status,
        "sub_end_date":   sub_end_date,
        "deal_count":     len(deals),
        "best_deal":      best_deal,
        "lat":            s.get("lat", ""),
        "lng":            s.get("lng", ""),
        "created_at":     s.get("created_at", ""),
    }

@router.get("/stores")
def list_stores(a=Depends(get_current_admin)):
    global _store_cache
    city_f = _scope(a)
    is_restricted = bool(city_f)  # True if user has city or country restrictions
    now_ts = _time.time()
    # Only use cache for unrestricted (Super Admin) users
    if not is_restricted and _store_cache["data"] is not None and (now_ts - _store_cache["ts"]) < _STORE_CACHE_TTL:
        return _store_cache["data"]
    # Exclude large base64 image fields from list for performance
    base_query = {"$or": [{"is_deleted": {"$ne": True}}, {"is_deleted": {"$exists": False}}],
         "status": {"$ne": "deleted"}, **city_f}
    stores = list(db.stores.find(
        base_query,
        {
            "store_image2": 0,  # heavy base64 — loaded separately in edit form
            "qr_code": 0,       # always base64 — loaded separately in detail view
        }
    ).sort("created_at", -1))  # newest first
    if not stores:
        return []
    
    # ── Batch load all subscriptions in ONE query (avoids N per-store DB round trips) ──
    store_ids = [str(s["_id"]) for s in stores]
    all_subs = list(db.subscriptions.find(
        {"store_id": {"$in": store_ids}},
        {"store_id": 1, "status": 1, "from_date": 1, "end_date": 1, "plan": 1}
    ).sort("created_at", -1))
    
    # Map: store_id → latest subscription (first match since sorted desc)
    # Prefer the newest PAID subscription: an abandoned/failed renewal leaves a
    # newer "pending" row whose future end_date must not make the store Active.
    from services import store_status as _ss
    sub_map = {}
    for sub in all_subs:
        sid = sub.get("store_id", "")
        if _ss.counts(sub.get("status")) and sid not in sub_map:
            sub_map[sid] = sub
    for sub in all_subs:
        sub_map.setdefault(sub.get("store_id", ""), sub)
    
    # Batch load all active deals in ONE query
    all_deals = list(db.deals.find(
        {"store_id": {"$in": store_ids}, "status": "active"},
        {"store_id": 1, "discount": 1, "title": 1, "end_date": 1}
    ))
    deal_map = {}  # store_id → list of deals
    for d in all_deals:
        sid = d.get("store_id", "")
        deal_map.setdefault(sid, []).append(d)
    
    # Batch load merchants in ONE query using $in
    merchant_ids_raw = list(set(s.get("merchant_id", "") for s in stores if s.get("merchant_id")))
    merch_obj_ids = []
    for mid in merchant_ids_raw:
        try: merch_obj_ids.append(ObjectId(mid))
        except: pass
    merchants = {}
    for m in list(db.accounts.find({"_id": {"$in": merch_obj_ids}}, {"name": 1, "phone": 1, "phone_country": 1})) or list(db.merchants.find({"_id": {"$in": merch_obj_ids}}, {"name": 1, "phone": 1, "phone_country": 1})):
        merchants[str(m["_id"])] = m
    
    result = [_fmt_store_fast(s, sub_map, deal_map, merchants) for s in stores]
    if not is_restricted:
        _store_cache["data"] = result
        _store_cache["ts"] = _time.time()
    return result



@router.post("/migrate-store-images")
def migrate_store_images(a=Depends(get_current_admin)):
    _check_perm(a, "Stores", "edit")
    """Upload base64 store images to Cloudinary (or consolidate into image field if CDN not set)."""
    global _store_cache; _store_cache["data"] = None
    # NO projection — fetch every field so we catch all possible image field names
    stores = list(db.stores.find({}))
    migrated, skipped_cdn, skipped_no_img, failed = [], [], [], []

    IMG_FIELDS = ["image", "image_url", "image_thumb", "_thumb",
                  "store_image", "img", "photo", "thumbnail"]

    for s in stores:
        sid        = str(s["_id"])
        store_name = s.get("store_name", sid)

        # Already has a valid http image_url — nothing to do
        existing_url = str(s.get("image_url") or "").strip()
        if existing_url.startswith("http"):
            skipped_cdn.append(store_name)
            continue

        # Search every known field for a non-empty image value
        raw = ""
        found_field = ""
        for field in IMG_FIELDS:
            val = s.get(field) or ""
            if isinstance(val, list):
                val = val[0] if val else ""
            val = str(val).strip()
            if val and val not in ("None", "null", "undefined") and len(val) > 10:
                raw = val
                found_field = field
                break

        if not raw:
            skipped_no_img.append(store_name)
            continue

        try:
            # Already an http URL (non-CDN) — normalise it into image_url
            if raw.startswith("http"):
                db.stores.update_one(
                    {"_id": s["_id"]},
                    {"$set": {"image_url": raw, "image_thumb": raw, "image": None}}
                )
                migrated.append(f"{store_name} (url-normalised)")
                continue

            cdn = _cloudinary_upload(raw, folder="offro/stores")
            if cdn and cdn.startswith("http"):
                db.stores.update_one(
                    {"_id": s["_id"]},
                    {"$set": {
                        "image_url":   cdn,
                        "image_thumb": _make_thumb_url(cdn),
                        "image":       None,
                    }}
                )
                migrated.append(f"{store_name} (cloudinary)")
            else:
                # Cloudinary not configured — move base64 into canonical "image" field
                db.stores.update_one(
                    {"_id": s["_id"]},
                    {"$set": {
                        "image":       raw,
                        "image_url":   "",
                        "image_thumb": "",
                    }}
                )
                migrated.append(f"{store_name} (base64-from:{found_field})")
        except Exception as e:
            failed.append({"store": store_name, "error": str(e)})

    return {
        "migrated":       len(migrated),
        "skipped_cdn":    len(skipped_cdn),
        "skipped_no_img": len(skipped_no_img),
        "failed":         len(failed),
        "details": {
            "migrated":       migrated,
            "skipped_cdn":    skipped_cdn,
            "skipped_no_img": skipped_no_img,
            "failed":         failed,
        }
    }

# ── Country <-> city rules for Stores and Influencers (the one City Master + country master; nothing is stored apart from `country`) ──
def _country_input(a, value) -> str:
    """ISO code of an explicitly chosen country: 400 when blank/unsupported, 403 outside a country-restricted dashboard user's country."""
    from services import city_master as _cm
    try:
        iso = _cm.require_country(value)
    except _cm.CityError as e:
        raise HTTPException(400, e.message)
    scope = _dc.scope(a)
    if scope and scope != iso:
        raise HTTPException(403, "Your account is limited to another country")
    return iso


def _check_city_country(city, iso, strict=True):
    """Reject a city that does not belong to the country (City Master). `strict` False = the country was only derived, not chosen."""
    from services import city_master as _cm
    err = _cm.check_city_in_country(city, iso, strict)
    if err:
        raise HTTPException(400, err.message)


def _iso_of(doc) -> str:
    info = _countries_mod.account_country(doc or {})
    return info["iso"] if info else ""


@router.get("/country-options")
def country_options(a=Depends(get_current_admin)):
    """Supported countries (the one country master) for the Store / Influencer / Popup forms. A country-restricted user sees theirs only."""
    scope = _dc.scope(a)
    return [c for c in _countries_mod.supported_countries() if c and (not scope or c["iso"] == scope)]


@router.get("/country-cities")
def country_cities(country: str = "", a=Depends(get_current_admin)):
    """Active cities of one country (English names) for the forms' City selects: [{id, name, state}]."""
    from services import city_master as _cm
    return _cm.country_cities(_country_input(a, country))


@router.post("/stores")
def create_store(data: dict, a=Depends(get_current_admin)):
    _check_perm(a, "Stores", "add")
    global _store_cache; _store_cache["data"] = None
    mid = data.get("merchant_id","").strip()
    name = data.get("store_name","").strip()
    if not mid: raise HTTPException(400, "merchant_id required")
    if not name: raise HTTPException(400, "store_name required")
    try: merchant = db.accounts.find_one({"_id": ObjectId(mid)}) or db.merchants.find_one({"_id": ObjectId(mid)})
    except: raise HTTPException(400, "Invalid merchant_id")
    if not merchant: raise HTTPException(404, "Merchant not found")
    _guard_account(a, merchant)
    # Country: chosen in the form (validated, must match the owner's country when that is known) else the owner's. A city from
    # another country is never saved. No `country` sent (older clients) = the previous behaviour, minus a clear cross-country city.
    _explicit = str(data.get("country") or "").strip()
    _owner = _iso_of(merchant)
    _iso = _country_input(a, _explicit) if _explicit else _owner
    if _explicit and _owner and _owner != _iso:
        raise HTTPException(400, "The store's country must match its merchant's country (%s)." % _countries_mod.country_info(_owner)["name"])
    _city_in = data.get("city") or merchant.get("city", "")
    if not _dc.city_value_allowed(a, _city_in):               # a city-restricted user only creates stores in the assigned cities
        raise HTTPException(403, "You can only add stores in your assigned cities")
    if _iso and _city_in:
        _check_city_country(_city_in, _iso, strict=bool(_explicit))

    # Upload image to Cloudinary once; fall back to storing base64 in "image" if CDN not set
    _raw_img  = data.get("image","") or ""
    _cdn_url  = _cloudinary_upload(_raw_img, folder="offro/stores") if _raw_img else ""
    _use_cdn  = bool(_cdn_url and _cdn_url.startswith("http"))
    store = {
        "merchant_id": mid, "store_name": name,
        "category": data.get("category",""),
        "city": data.get("city") or merchant.get("city",""),
        "area": data.get("area") or merchant.get("area",""),
        "address": data.get("address",""),
        "phone": data.get("phone") or merchant.get("phone",""),
        "status": "active",
        "points_per_scan": int(data.get("points_per_scan", 0)),
        "lat": data.get("lat",""), "lng": data.get("lng",""),
        "image_url":   _cdn_url if _use_cdn else "",
        "image_thumb": _make_thumb_url(_cdn_url) if _use_cdn else "",
        "image":       None if _use_cdn else (_raw_img or None),
        "is_new_in_town": bool(data.get("is_new_in_town", False)),
        "is_trending":    bool(data.get("is_trending", False)),
        "is_popular":     bool(data.get("is_popular", False)),
        "badge": data.get("badge", ""),
        "created_at": datetime.utcnow()
    }
    if _explicit:
        store["country"] = _iso
    result = db.stores.insert_one(store)
    sid = str(result.inserted_id)
    qr = generate_qr_base64(sid)
    db.stores.update_one({"_id": result.inserted_id}, {"$set": {"qr_code": qr}})
    return {"message": "Store created", "store_id": sid, "qr_code": qr}

@router.get("/stores/slim")
def get_stores_slim(a=Depends(get_current_admin)):
    """Lightweight store list for ratings — no images, no heavy data."""
    stores = list(db.stores.find(_scope(a), {
        "_id":1,"store_name":1,"category":1,"city":1,"area":1,
        "rating":1,"admin_rating":1,"user_rating":1,"rating_count":1,"status":1
    }))
    return [{
        "_id": str(s["_id"]),
        "store_name": s.get("store_name",""),
        "category": s.get("category",""),
        "city": s.get("city",""),
        "area": s.get("area",""),
        "rating": s.get("admin_rating") or s.get("rating") or 0,
        "admin_rating": s.get("admin_rating",0),
        "user_rating": s.get("user_rating",0),
        "rating_count": s.get("rating_count",0),
        "status": s.get("status","active"),
    } for s in stores]

@router.get("/stores/{id}")
def get_store_detail(id: str, a=Depends(get_current_admin)):
    """Get full store detail including image2 — used by edit form."""
    try:
        s = db.stores.find_one({"_id": ObjectId(id)})
    except Exception:
        raise HTTPException(404, "Not found")
    if not s: raise HTTPException(404, "Not found")
    _guard_store(a, s)
    return {
        "_id":            str(s["_id"]),
        "store_name":     s.get("store_name", ""),
        "category":       s.get("category", ""),
        "city":           s.get("city", ""),
        "state":          s.get("state", ""),
        "area":           s.get("area", ""),
        "address":        s.get("address", ""),
        "phone":          s.get("phone", ""),
        "lat":            s.get("lat", ""),
        "lng":            s.get("lng", ""),
        "about":          s.get("about", ""),
        "points_per_scan":s.get("points_per_scan", 0),
        "visit_points":   s.get("visit_points", 0),
        "image":          s.get("image") or "",
        "image2":         s.get("store_image2") or s.get("image2") or "",
        "is_new_in_town": s.get("is_new_in_town", False),
        "badge": s.get("badge", ""),
        "status":         s.get("status", "active"),
        "merchant_id":    s.get("merchant_id", ""),
    }

@router.get("/stores/{id}/qr")
def get_store_qr(id: str, a=Depends(get_current_admin)):
    """Fetch or generate QR code for a store. Called by dashboard showQR()."""
    try:
        store = db.stores.find_one({"_id": ObjectId(id)})
        if not store:
            raise HTTPException(404, "Store not found")
        _guard_store(a, store)
        qr = store.get("qr_code", "")
        # Generate if missing
        if not qr:
            qr = generate_qr_base64(id)
            db.stores.update_one({"_id": ObjectId(id)}, {"$set": {"qr_code": qr}})
        return {"qr_code": qr, "store_name": store.get("store_name", "")}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"QR generation failed: {str(e)}")

@router.put("/stores/{id}")
def update_store(id: str, data: dict, a=Depends(get_current_admin)):
    _check_perm(a, "Stores", "edit")
    global _store_cache; _store_cache["data"] = None
    """Update any store field — used by admin dashboard Edit Store form."""
    store = db.stores.find_one({"_id": ObjectId(id)})
    if not store: raise HTTPException(404, "Not found")
    _guard_store(a, store)
    if data.get("merchant_id") and str(data["merchant_id"]).strip() and _dc.scope(a):   # cannot hand a store to another country's merchant
        _dc.require_account(a, _dc._account_by_key(str(data["merchant_id"]).strip()))
    upd = {f: data[f] for f in ["store_name","category","city","state","area","address","phone","lat","lng","about"] if data.get(f) is not None}
    # Country / city rules - checked only when the country or the city is actually being changed, so unrelated edits and status
    # toggles on existing records keep working. A changed country needs a city of that country (and a merchant of that country).
    _new_mid = str(data.get("merchant_id") or "").strip()

    def _owner_of(key):
        try:
            return (db.accounts.find_one({"_id": ObjectId(key)}) or db.merchants.find_one({"_id": ObjectId(key)})) if key else None
        except Exception:
            return None
    _owner = _iso_of(_owner_of(_new_mid or str(store.get("merchant_id") or "")))
    _cur = str(store.get("country") or "").upper() or _iso_of(_owner_of(str(store.get("merchant_id") or "")))
    _explicit = str(data.get("country") or "").strip()
    _iso = _country_input(a, _explicit) if _explicit else (str(store.get("country") or "").upper() or _owner)
    _city_changed = data.get("city") is not None and str(data["city"]).strip() != str(store.get("city") or "").strip()
    _country_changed = bool(_explicit) and _iso != _cur
    if _city_changed and not _dc.city_value_allowed(a, data["city"]):      # nor may it be moved out of the assigned cities
        raise HTTPException(403, "You can only use your assigned cities")
    if _explicit and _owner and _owner != _iso:
        raise HTTPException(400, "The store's country must match its merchant's country (%s). Choose a merchant of %s to move it." % (
            _countries_mod.country_info(_owner)["name"], _countries_mod.country_info(_iso)["name"]))
    if _new_mid and not _explicit and store.get("country") and _owner and _owner != str(store["country"]).upper():
        raise HTTPException(400, "This store belongs to another country than that merchant; set the store's country as well.")
    if _iso and (_city_changed or _country_changed):
        _check_city_country(data["city"] if data.get("city") is not None else store.get("city"), _iso, strict=bool(_explicit))
    if _explicit:
        upd["country"] = _iso
    if "points_per_scan" in data and data["points_per_scan"] is not None:
        upd["points_per_scan"] = int(data["points_per_scan"])
    if "visit_points" in data and data["visit_points"] is not None:
        upd["visit_points"] = int(data["visit_points"])
    if "merchant_id" in data and data["merchant_id"] and data["merchant_id"].strip():
        upd["merchant_id"] = data["merchant_id"].strip()
    # Accept image — upload to Cloudinary if base64, else store base64 in "image" field
    if data.get("image"):
        _img_raw = data["image"]
        if _img_raw.startswith("http"):
            # already a CDN URL — store as-is
            upd["image_url"]   = _img_raw
            upd["image_thumb"] = _make_thumb_url(_img_raw)
            upd["image"]       = None
        else:
            # base64 — try Cloudinary upload
            _cdn = _cloudinary_upload(_img_raw, folder="offro/stores")
            if _cdn.startswith("http"):
                # Cloudinary worked
                upd["image_url"]   = _cdn
                upd["image_thumb"] = _make_thumb_url(_cdn)
                upd["image"]       = None
            else:
                # Cloudinary not configured — store base64 in "image" field for Flutter rendering
                upd["image"]       = _img_raw
                upd["image_url"]   = ""
                upd["image_thumb"] = ""
    if data.get("image2"):         # save image2 as store_image2 (matches public.py field name)
        upd["store_image2"] = data["image2"]
    if "is_new_in_town" in data: upd["is_new_in_town"] = bool(data["is_new_in_town"])
    if "is_trending"    in data: upd["is_trending"]    = bool(data["is_trending"])
    if "is_popular"     in data: upd["is_popular"]     = bool(data["is_popular"])
    if "badge" in data: upd["badge"] = data.get("badge", "")
    if "status" in data: upd["status"] = data["status"]
    if upd: db.stores.update_one({"_id": ObjectId(id)}, {"$set": upd})
    return {"message": "Updated"}

# ===================== SUBSCRIPTION RENEWAL (admin) =====================
# "Renew" for a store whose newest subscription has expired. Uses the SAME
# subscription document / invoice / store-field conventions as the merchant
# payment flow (routers/merchant_app.py) and the SAME plan durations
# (merchant_app.plan_days). History is never touched: a renewal INSERTS a new
# subscription (newest created_at wins in the Stores list); old rows stay.
_RENEW_PAY_MODES = ("cash", "upi", "bank_transfer", "cheque", "free")
_KNOWN_PLANS = ("1month", "3months", "6months", "12months")


def _to_naive_dt(v):
    """datetime | 'YYYY-MM-DD' / ISO / 'DD Mon YYYY' string -> naive datetime, else None."""
    if isinstance(v, datetime):
        return v.replace(tzinfo=None) if v.tzinfo else v
    if isinstance(v, str) and v.strip():
        t = v.strip().replace("Z", "")
        try:
            d = datetime.fromisoformat(t)
            return d.replace(tzinfo=None) if d.tzinfo else d
        except Exception:
            pass
        for fmt in ("%d %b %Y", "%Y-%m-%d"):
            try:
                return datetime.strptime(t, fmt)
            except Exception:
                pass
    return None


def _newest_store_subscription(store_id: str):
    """Newest subscription for a store - same ordering the Stores list uses."""
    ids = [store_id]
    try:
        ids.append(ObjectId(store_id))
    except Exception:
        pass
    return db.subscriptions.find_one({"store_id": {"$in": ids}}, sort=[("created_at", -1)])


def _store_owner_ctx(store: dict, prev: dict = None):
    """Country context of the store's owner (None for India / legacy accounts: the existing India renewal, unchanged). For an international
    owner: that country's own plans, currency and tax - 409 with a clear message when they are not configured. Never India's values."""
    from services import country_context as _cc
    mid = str((store or {}).get("merchant_id") or (prev or {}).get("merchant_id") or "").strip()
    if not mid:
        return None
    acct = db.accounts.find_one({"merchant_id": mid})
    if not acct:
        try:
            acct = db.merchants.find_one({"_id": ObjectId(mid)})
        except Exception:
            acct = None
    return _cc.resolve_for_admin(acct) if acct else None


def _country_plan_price(ctx: dict, plan: str):
    for p in ctx["prices"]["store_plans"]:
        if p["id"] == plan and p["configured"] and p["active"]:
            return float(p["price"])
    return None


def _renewal_store(a, id):
    try:
        oid = ObjectId(id)
    except Exception:
        raise HTTPException(404, "Store not found")
    store = db.stores.find_one({"_id": oid, **_city_filter(a)})
    if store:
        _guard_store(a, store)
    if not store:
        raise HTTPException(404, "Store not found")
    return store


@router.get("/stores/{id}/renewal-info")
def store_renewal_info(id: str, a=Depends(get_current_admin)):
    """Latest subscription details + suggested renewal dates for the Renew dialog."""
    _check_perm(a, "Stores", "edit")
    store = _renewal_store(a, id)
    prev = _newest_store_subscription(id)
    if not prev:
        raise HTTPException(404, "This store has no subscription to renew.")
    from routers.merchant_app import plan_days

    now = datetime.utcnow()
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    prev_from = _to_naive_dt(prev.get("from_date"))
    prev_end = _to_naive_dt(prev.get("end_date"))
    # Same test the Stores list uses: active while end_date >= now.
    expired = prev_end is None or prev_end < now
    # Expired -> start today. Still active -> day after the current end date.
    start = today if expired else prev_end.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)

    plan = str(prev.get("plan") or "")
    if plan in _KNOWN_PLANS:
        days = plan_days(plan)
    elif prev_from and prev_end and prev_end > prev_from:
        days = max(1, (prev_end - prev_from).days)  # custom plan: repeat the previous term length
    else:
        days = 30
    end = start + timedelta(days=days)

    from services import country_context as _cc
    ctx = _store_owner_ctx(store, prev)
    pricing = db.pricing.find_one({}) or {}
    price = prev.get("price", prev.get("amount", prev.get("base_price", 0))) or 0
    gst_pct = prev.get("gst_percent")
    if gst_pct is None:
        gst_pct = pricing.get("gst_percent", 18)
    price_note = ""
    if ctx:
        # International store: the renewal is priced from THAT country's plans and tax (the previous subscription's amount is not reused,
        # and India's GST is never applied). A plan with no configured price is left blank for the admin to enter.
        gst_pct = ctx["tax_percent"]
        cp = _country_plan_price(ctx, plan)
        price = cp if cp is not None else None
        if cp is None:
            price_note = f"No {plan or 'plan'} price is configured for {ctx['name']}. Enter the amount received."
    pay_mode = prev.get("pay_mode") if prev.get("pay_mode") in _RENEW_PAY_MODES else "cash"
    return {
        **_cc.labels(ctx), "price_note": price_note,
        "store_id": id,
        "store_name": store.get("store_name", ""),
        "subscription_id": str(prev["_id"]),
        "expired": bool(expired),
        "plan": plan,
        "amount": price,
        "gst_percent": gst_pct,
        "pay_mode": pay_mode,
        "prev_from_date": prev_from.strftime("%Y-%m-%d") if prev_from else "",
        "prev_end_date": prev_end.strftime("%Y-%m-%d") if prev_end else "",
        "suggested_from_date": start.strftime("%Y-%m-%d"),
        "suggested_end_date": end.strftime("%Y-%m-%d"),
        "plan_days": {p: plan_days(p) for p in _KNOWN_PLANS},
    }


@router.post("/stores/{id}/renew-subscription")
def renew_store_subscription(id: str, data: dict, a=Depends(get_current_admin)):
    """Create the renewal subscription for a store (history is preserved)."""
    _check_perm(a, "Stores", "edit")
    global _store_cache
    store = _renewal_store(a, id)
    prev = _newest_store_subscription(id)
    if not prev:
        raise HTTPException(404, "This store has no subscription to renew.")

    from_dt = _to_naive_dt(data.get("from_date"))
    end_dt = _to_naive_dt(data.get("end_date"))
    if not from_dt or not end_dt:
        raise HTTPException(400, "Please enter a valid start date and end date.")
    from_dt = from_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    end_dt = end_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    if end_dt <= from_dt:
        raise HTTPException(400, "End date must be after the start date.")
    if end_dt < datetime.utcnow():
        raise HTTPException(400, "End date must be in the future, otherwise the subscription would still be expired.")

    from services import country_context as _cc
    ctx = _store_owner_ctx(store, prev)
    plan = str(data.get("plan") or prev.get("plan") or "custom").strip() or "custom"
    try:
        _raw_amt = data.get("amount")
        if ctx and _raw_amt in (None, "") and str(data.get("pay_mode") or "").strip().lower() != "free":
            _cp = _country_plan_price(ctx, plan)          # no amount typed: the country's own plan price, else refuse (never India's)
            if _cp is None:
                raise HTTPException(409, f"No {plan} price is configured for {ctx['name']}. Enter the amount received.")
            _raw_amt = _cp
        price = round(float(_raw_amt or 0), 2)
        # An international store is always taxed at ITS country's configured rate (a rate sent by the form is ignored).
        gst_pct = ctx["tax_percent"] if ctx else float(data.get("gst_percent") if data.get("gst_percent") not in (None, "") else 0)
    except (TypeError, ValueError):
        raise HTTPException(400, "Amount and GST % must be numbers.")
    if price < 0 or not (0 <= gst_pct <= 100):
        raise HTTPException(400, "Amount must be 0 or more and GST % between 0 and 100.")
    pay_mode = str(data.get("pay_mode") or "cash").strip().lower()
    if pay_mode not in _RENEW_PAY_MODES:
        raise HTTPException(400, "Invalid payment mode.")
    pay_ref = str(data.get("payment_ref") or "").strip()[:200]

    # Guard against an accidental double submit of the same renewal.
    if _to_naive_dt(prev.get("from_date")) == from_dt and _to_naive_dt(prev.get("end_date")) == end_dt:
        raise HTTPException(409, "A subscription with these dates already exists for this store.")

    is_free = pay_mode == "free"
    gst_amt = 0.0 if is_free else round(price * gst_pct / 100, 2)
    total = 0.0 if is_free else round(price + gst_amt, 2)
    now = datetime.utcnow()
    merchant_id = str(store.get("merchant_id") or prev.get("merchant_id") or "")
    admin_name = str(a.get("full_name") or a.get("name") or a.get("email") or "admin")

    sub_doc = {
        "store_id":        id,
        "merchant_id":     merchant_id,
        "plan":            plan,
        "from_date":       from_dt,
        "end_date":        end_dt,
        "price":           price,
        "gst":             gst_amt,
        "gst_percent":     gst_pct,
        "total":           total,
        "status":          "paid",
        "pay_mode":        pay_mode,
        "payment_ref":     pay_ref,
        "discount_code":   "",
        "discount_type":   None,
        "discount_scope":  None,
        "discount_value":  0,
        "discount_amount": 0,
        "original_amount": price,
        "final_amount":    0 if is_free else price,
        "created_at":      now,     # newest created_at => the Stores list picks this one
        "paid_at":         now,
        "renewal":         True,
        "renewal_of":      str(prev["_id"]),
        "renewed_by":      admin_name,
        **_cc.labels(ctx),
    }
    if is_free:
        sub_doc["free_activation"] = True
    res = db.subscriptions.insert_one(sub_doc)
    sub_id = str(res.inserted_id)
    stamp = now.strftime("%Y%m%d")
    invoice_no = f"LS-FREE-{stamp}-{sub_id[-6:].upper()}" if is_free else f"LS-{stamp}-{sub_id[-6:].upper()}"
    db.subscriptions.update_one({"_id": res.inserted_id}, {"$set": {"invoice_no": invoice_no}})

    # Same store fields the merchant payment flow maintains. Store "status"
    # is deliberately NOT touched (an expired store is still status "active").
    db.stores.update_one({"_id": store["_id"]}, {"$set": {
        "subscription_plan":  plan,
        "subscription_start": from_dt,
        "subscription_end":   end_dt,
    }})
    _store_cache["data"] = None

    m_name, m_phone = "", ""
    try:
        mdoc = (db.accounts.find_one({"_id": ObjectId(merchant_id)}) or
                db.merchants.find_one({"_id": ObjectId(merchant_id)}) or {})
        m_name, m_phone = mdoc.get("name", ""), str(mdoc.get("phone", ""))
    except Exception:
        pass
    try:
        db.invoices.insert_one({
            "invoice_no":      invoice_no,
            "merchant_id":     merchant_id,
            "merchant_name":   m_name,
            "merchant_phone":  m_phone,
            "store_id":        id,
            "store_name":      store.get("store_name", ""),
            "plan":            plan,
            "base_price":      price,
            "original_amount": price,
            "discount_code":   "",
            "discount_type":   None,
            "discount_scope":  None,
            "discount_value":  0,
            "discount_amount": 0,
            "final_amount":    0 if is_free else price,
            "gst":             gst_amt,
            **({"gst_percent": gst_pct} if ctx else {}),       # India's invoice document is unchanged
            "total":           total,
            "from_date":       from_dt,
            "end_date":        end_dt,
            "created_at":      now,
            **_cc.labels(ctx),
        })
    except Exception as e:
        print(f"[RENEW] invoice insert failed (subscription saved): {e}")
    try:
        db.activity_logs.insert_one({
            "user_id":   str(a.get("_id", "")),
            "user_name": admin_name,
            "module":    "Stores",
            "action":    "edit",
            "detail":    f"Renewed subscription for store {id} ({plan}) {from_dt:%Y-%m-%d} to {end_dt:%Y-%m-%d}",
            "timestamp": now,
        })
    except Exception:
        pass
    return {
        "ok":              True,
        "message":         "Subscription renewed successfully",
        "subscription_id": sub_id,
        "invoice_no":      invoice_no,
        "from_date":       from_dt.strftime("%Y-%m-%d"),
        "end_date":        end_dt.strftime("%Y-%m-%d"),
    }


@router.put("/stores/{id}/rating")
def set_store_rating(id: str, data: dict, a=Depends(get_current_admin)):
    _check_perm(a, "Stores", "edit")
    """Set the admin-controlled rating for a store (1-5 stars).
    This overwrites the displayed rating so the admin can curate what users see.
    The raw user ratings are preserved separately in the 'user_rating' field.
    """
    rating = float(data.get("admin_rating", 0))
    if not (0 <= rating <= 5):
        raise HTTPException(400, "Rating must be between 0 and 5")
    if _dc.restricted(a):
        try:
            _guard_store(a, db.stores.find_one({"_id": ObjectId(id)}))
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(404, "Not found")
    db.stores.update_one(
        {"_id": ObjectId(id)},
        {"$set": {"admin_rating": rating, "rating": rating}}
    )
    return {"message": "Rating updated", "rating": rating}


# ===================== REVIEWS (ADMIN) =====================

@router.get("/reviews")
def list_reviews(store_id: str = "", a=Depends(get_current_admin)):
    """List all user reviews. Optionally filter by store_id."""
    from datetime import datetime as _dt
    query = {}
    if store_id:
        query["store_id"] = store_id
    _ok = _ids_in_country(a, "store")
    if _ok is not None:
        query = {"$and": [query, {"store_id": {"$in": sorted(_ok)}}]}
    result = []
    for r in db.reviews.find(query).sort("created_at", -1).limit(500):
        store_name = ""
        try:
            s = db.stores.find_one({"_id": ObjectId(r["store_id"])}, {"store_name":1})
            if s:
                store_name = s.get("store_name","")
        except Exception:
            pass
        result.append({
            "_id":        str(r["_id"]),
            "store_id":   r.get("store_id",""),
            "store_name": store_name,
            "user_id":    r.get("user_id",""),
            "user_name":  r.get("user_name","Anonymous"),
            "rating":     r.get("rating",0),
            "text":       r.get("text",""),
            "created_at": r.get("created_at",""),
            "updated_at": r.get("updated_at",""),
            "visible":    r.get("visible", True),
        })
    return result

@router.patch("/reviews/{review_id}/visibility")
def set_review_visibility(review_id: str, body: dict, a=Depends(get_current_admin)):
    _check_perm(a, "Reports", "edit")
    """Toggle a store review's visibility in the app."""
    _guard_review(a, "reviews", review_id, "store")
    try:
        visible = bool(body.get("visible", True))
        result = db.reviews.update_one(
            {"_id": ObjectId(review_id)},
            {"$set": {"visible": visible, "updated_at": datetime.utcnow()}}
        )
        if result.matched_count == 0:
            raise HTTPException(404, "Review not found")
        return {"ok": True, "visible": visible}
    except Exception as e:
        raise HTTPException(400, str(e))

@router.delete("/reviews/{review_id}")
def delete_review(review_id: str, a=Depends(get_current_admin)):
    _check_perm(a, "Reports", "delete")
    """Delete an inappropriate review and recalculate store rating."""
    _guard_review(a, "reviews", review_id, "store")
    try:
        r = db.reviews.find_one({"_id": ObjectId(review_id)})
        if not r:
            raise HTTPException(404, "Review not found")
        store_id = r.get("store_id","")
        db.reviews.delete_one({"_id": ObjectId(review_id)})
        # Recalculate store avg rating
        if store_id:
            all_ratings = list(db.ratings.find({"store_id": store_id}, {"rating":1}))
            all_reviews = list(db.reviews.find({"store_id": store_id}, {"rating":1}))
            combined = [x["rating"] for x in all_ratings + all_reviews]
            avg = round(sum(combined)/len(combined),1) if combined else 0
            store = db.stores.find_one({"_id": ObjectId(store_id)}, {"admin_rating":1})
            if store and not store.get("admin_rating"):
                db.stores.update_one({"_id": ObjectId(store_id)}, {"$set": {"rating": avg}})
        return {"ok": True, "message": "Review deleted"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, str(e))

@router.put("/stores/{id}/approve")
def approve_store(id: str, a=Depends(get_current_admin)):
    _check_perm(a, "Stores", "approve")
    global _store_cache; _store_cache["data"] = None
    if _dc.restricted(a):
        try:
            _guard_store(a, db.stores.find_one({"_id": ObjectId(id)}))
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(404, "Not found")
    db.stores.update_one({"_id": ObjectId(id)}, {"$set": {"status": "active"}})
    return {"message": "Store approved and live"}

@router.put("/stores/{id}/status")
def toggle_store(id: str, a=Depends(get_current_admin)):
    _check_perm(a, "Stores", "edit")
    global _store_cache; _store_cache["data"] = None
    s = db.stores.find_one({"_id": ObjectId(id)})
    if not s: raise HTTPException(404, "Not found")
    _guard_store(a, s)
    ns = "inactive" if s.get("status") == "active" else "active"
    db.stores.update_one({"_id": ObjectId(id)}, {"$set": {"status": ns}})
    return {"status": ns}

@router.delete("/stores/{id}")
def delete_store(id: str, a=Depends(get_current_admin)):
    _check_perm(a, "Stores", "delete")
    global _store_cache; _store_cache["data"] = None
    # Soft delete: marks store instead of hard-removing.
    # Prevents phantom duplicates (waiting_approval siblings) re-appearing after delete.
    ts = datetime.utcnow().isoformat()
    if _dc.restricted(a):
        try:
            _guard_store(a, db.stores.find_one({"_id": ObjectId(id)}))
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(404, "Not found")
    db.stores.update_one(
        {"_id": ObjectId(id)},
        {"$set": {"status": "deleted", "is_deleted": True, "deleted_at": ts}}
    )
    return {"message": "Deleted"}

# ===================== USERS =====================

@router.get("/users")
def list_users(a=Depends(get_current_admin)):
    # DEPRECATED: Use /accounts instead. Returns from accounts collection.
    result = []
    cols = db.list_collection_names()
    _iso = _dc.scope(a)
    for u in db.accounts.find(_dc.account_query(_iso) if _iso else {}):
        uid = str(u["_id"])
        result.append({
            "_id": uid, "name": u.get("name"), "phone": u.get("phone"),
            "city": u.get("city",""),
            "visit_points": u.get("visit_points",0), "pool_points": u.get("pool_points",0),
            "total_points": u.get("visit_points",0) + u.get("pool_points",0),
            "redemption_count": db.redemptions.count_documents({"user_id": uid}) if "redemptions" in cols else 0,
            "withdraw_count": db.withdraw_requests.count_documents({"user_id": uid}) if "withdraw_requests" in cols else 0,
            "pending_withdraw": db.withdraw_requests.count_documents({"user_id": uid, "status": "pending"}) > 0 if "withdraw_requests" in cols else False,
            "registered_on": u["_id"].generation_time.strftime("%d %b %Y") if hasattr(u["_id"],"generation_time") else ""
        })
    return result

@router.get("/users/{id}/history")
def user_history(id: str, a=Depends(get_current_admin)):
    u = db.accounts.find_one({"_id": ObjectId(id)}) or db.users.find_one({"_id": ObjectId(id)})
    if not u: raise HTTPException(404, "Not found")
    _guard_account(a, u)
    cols = db.list_collection_names()
    history = []

    def add(kind, desc, pts, when, ts=None):
        history.append({"type": kind, "description": desc, "points": pts, "date": when, "_ts": ts or ""})

    def fmt(dt):
        return dt.strftime("%d %b %Y %H:%M") if isinstance(dt, datetime) else ""

    if "redemptions" in cols:
        for r in db.redemptions.find({"user_id": id}).sort("created_at",-1):
            add("credit", f"QR Scan — {r.get('store_name','')}", r.get("points",0), fmt(r.get("created_at")), _iso(r.get("created_at")))
    if "withdraw_requests" in cols:
        for w in db.withdraw_requests.find({"user_id": id}).sort("_id",-1):
            gt = w["_id"].generation_time if hasattr(w["_id"],"generation_time") else None
            add("debit", f"Withdrawal — {w.get('status','')}", w.get("amount",0), fmt(gt), _iso(gt.replace(tzinfo=None)) if gt else "")
    if "point_adjustments" in cols:
        for adj in db.point_adjustments.find({"user_id": id}).sort("_id",-1):
            gt = adj.get("created_at") or (adj["_id"].generation_time if hasattr(adj["_id"],"generation_time") else None)
            if gt is not None and getattr(gt, "tzinfo", None): gt = gt.replace(tzinfo=None)
            add(adj.get("type","credit"), f"Admin — {adj.get('note','')}", adj.get("points",0), fmt(gt), _iso(gt))
    # The existing points ledger, for the entries nothing above shows: Store Subscription payments and their reversals (Pay by Points)
    # and Share & Earn credits. Vouchers and admin adjustments are NOT repeated from the ledger (they already appear above).
    for t in db.point_transactions.find({"user_id": id, "source": {"$in": [_PTS_SUB, _PTS_SUB_REV, _PTS_SHARE]}}).sort("created_at", -1):
        src = t.get("source")
        if src == _PTS_SUB:
            tag = " (Reversed)" if t.get("status") == "REVERSED" else ""
            add("debit", f"Store Subscription — {t.get('store_name','')} {t.get('description','')}{tag}".replace("  ", " ").strip(), t.get("points",0), fmt(t.get("created_at")), _tx_ts(t))
        elif src == _PTS_SUB_REV:
            add("credit", f"Store Subscription Reversal — {t.get('store_name','')} {t.get('description','')}".replace("  ", " ").strip(), t.get("points",0), fmt(t.get("created_at")), _tx_ts(t))
        else:
            add("credit", "Share & Earn referral reward", t.get("points",0), fmt(t.get("created_at")), _tx_ts(t))
    history.sort(key=lambda x: x["_ts"], reverse=True)          # a real timestamp, not the display text ("09 Dec" would sort before "10 Nov")
    for h in history:
        h.pop("_ts", None)
    visit, pool = _acct_balance(u)
    return {"user":{"name":u.get("name"),"phone":u.get("phone"),
        "visit_points":visit,"pool_points":pool,"total_points":visit+pool},"history":history}

@router.post("/users/{id}/adjust-points")
def adjust_points(id: str, data: dict, a=Depends(get_current_admin)):
    """Add (credit -> pool points, as before) or Debit (pool points first, then visit points, as vouchers do) points.
    The debit is ONE atomic compare-and-set (no stale read), it is recorded once in `point_adjustments` (the existing record that Rewards
    History reads), and a repeated request id (double click / retry) is answered with the first result and never applied twice."""
    _check_perm(a, "Users", "edit")
    try:
        oid = ObjectId(id)
    except Exception:
        raise HTTPException(404, "Not found")
    u = db.accounts.find_one({"_id": oid}) or db.users.find_one({"_id": oid})
    if not u: raise HTTPException(404, "Not found")
    _guard_account(a, u)
    if not db.accounts.find_one({"_id": oid}):
        raise HTTPException(409, "This legacy record has no account to adjust")
    t = data.get("type","credit")
    if t not in ("credit", "debit"):
        raise HTTPException(400, "type must be credit or debit")
    try:
        pts = int(data.get("points",0))
    except (TypeError, ValueError):
        raise HTTPException(400, "Points must be a whole number")
    if pts <= 0: raise HTTPException(400, "Points must be > 0")
    rid = str(data.get("request_id") or "").strip()[:64]
    claim = None
    if rid:
        claim = f"{id}:{rid}"
        try:
            db.point_adjustment_claims.insert_one({"_id": claim, "created_at": datetime.utcnow()})
        except Exception as e:
            if "duplicate" in str(e).lower() or "E11000" in str(e):
                prev = db.point_adjustments.find_one({"user_id": id, "request_id": rid})
                if not prev:
                    raise HTTPException(409, "This adjustment is already being processed")
                cur = db.accounts.find_one({"_id": oid}) or {}
                v, p = _acct_balance(cur)
                return {"message": f"{'Added' if prev.get('type')=='credit' else 'Deducted'} {prev.get('points')} pts (already applied)",
                        "new_total": v + p, "visit_points": v, "pool_points": p, "duplicate": True}
            raise
    try:
        if t == "credit":
            db.accounts.update_one({"_id": oid}, {"$inc": {"pool_points": pts}})
            visit_d, pool_d = 0, pts
        else:
            for _ in range(6):
                cur = db.accounts.find_one({"_id": oid}) or {}
                raw_v, raw_p = cur.get("visit_points"), cur.get("pool_points")
                vp, pp = _acct_balance(cur)
                if vp + pp < pts:
                    raise HTTPException(400, f"User has only {vp+pp} pts")
                take_pool = min(pp, pts); take_visit = pts - take_pool
                flt = {"_id": oid,
                       "visit_points": raw_v if raw_v is not None else {"$exists": False},
                       "pool_points": raw_p if raw_p is not None else {"$exists": False}}
                inc = {}
                if take_visit: inc["visit_points"] = -take_visit
                if take_pool: inc["pool_points"] = -take_pool
                if db.accounts.update_one(flt, {"$inc": inc}).modified_count == 1:
                    visit_d, pool_d = -take_visit, -take_pool
                    break
            else:
                raise HTTPException(409, "The balance changed while deducting. Please try again.")
        upd = db.accounts.find_one({"_id": oid}) or {}
        v, p = _acct_balance(upd)
        db.point_adjustments.insert_one({"user_id": id, "type": t, "points": pts, "note": data.get("note",""),
                                         "created_at": datetime.utcnow(), "request_id": rid, "visit_delta": visit_d, "pool_delta": pool_d,
                                         "balance_after": {"visit": v, "pool": p, "total": v + p}, "admin": a.get("full_name") or a.get("mobile") or ""})
    except HTTPException:
        if claim:
            db.point_adjustment_claims.delete_one({"_id": claim})        # nothing was applied: the same request id may be retried
        raise
    return {"message":f"{'Added' if t=='credit' else 'Deducted'} {pts} pts",
            "new_total": v + p, "visit_points": v, "pool_points": p}

# ===================== STATS =====================

@router.get("/stats")
def admin_stats(a=Depends(get_current_admin)):
    cols = db.list_collection_names()
    _iso = _dc.scope(a)
    _aq = _dc.account_query(_iso) if _iso else {}
    def _and(q):
        return {"$and": [q, _aq]} if _aq else q
    total_accounts  = db.accounts.count_documents(_aq)
    total_merchants = db.accounts.count_documents(_and({"roles": "merchant"}))
    # App Users = accounts that are NOT merchants (pure user accounts)
    app_users = db.accounts.count_documents(_and({"roles": {"$not": {"$elemMatch": {"$eq": "merchant"}}}}))
    # Fallback: also check 'users' collection if app_users is 0 and it exists
    if app_users == 0 and "users" in cols and not _iso:
        app_users = db.users.count_documents({})
    _sq = _scope(a) if _iso else {}
    def _sand(q):
        return {"$and": [q, _sq]} if _sq else q
    return {
        "total_accounts":  total_accounts,
        "total_users":     total_accounts,
        "app_users":       app_users,
        "total_merchants": total_merchants,
        "active_merchants": db.accounts.count_documents(_and({"roles": "merchant", "status": "active"})),
        "total_stores":    db.stores.count_documents(_sand({"is_deleted": {"$ne": True}, "status": {"$ne": "deleted"}})),
        "waiting_approval": db.stores.count_documents(_sand({"status": "waiting_approval"})),
        "total_deals":     (db.deals.count_documents(_sand({}) if _iso else {}) if "deals" in cols else 0),
    }

# ===================== SUBSCRIPTIONS (Admin view) =====================

@router.get("/subscriptions")
def list_subscriptions(country: str = "", a=Depends(get_current_admin)):
    _check_perm(a, "Payments", "view")
    _pc_want = _pcountry.parse_filter(country)
    _pcs = _pcountry.PaymentCountries()
    result = []
    for s in db.subscriptions.find(_scope(a, ("merchant_id",), ("merchant_phone",))).sort("created_at", -1):
        fd = s.get("from_date"); ed = s.get("end_date")
        if s.get("entity_type") == "influencer":
            # Influencer pending orders have no merchant_id/store_id at all —
            # looking those up (as the branch below does for Store/Product/
            # Banner) would always miss and render "Unknown"/blank. Pull the
            # real influencer's own name/phone instead, and tag the row so
            # the dashboard classifies it as "Influencer", never defaulting
            # to "Store" the way an untagged row would (see list_all_invoices
            # for the paid-invoice half of this same fix).
            infl = None
            try:
                infl = db.influencers.find_one({"_id": ObjectId(s.get("influencer_id",""))}, {"name":1,"phone":1})
            except: pass
            result.append({
                "type":           "influencer",
                "item_label":     "Influencer Subscription",
                "merchant_name":  infl.get("name","") if infl else "",
                "merchant_phone": infl.get("phone","") if infl else "",
                "store_name":     "Influencer Subscription",
                "plan":           "One-Time Subscription",
                "base_price":     s.get("base_price", 0),
                "discount_code":  s.get("discount_code",""),
                "discount_amount":s.get("discount_amount", 0),
                "total":          s.get("total", 0),
                "gst":            s.get("gst_amount", 0),
                "status":         s.get("status"),
                "from_date":      fd.strftime("%d %b %Y") if isinstance(fd, datetime) else str(fd or ""),
                "end_date":       ed.strftime("%d %b %Y") if isinstance(ed, datetime) else str(ed or ""),
                "created_at":     (s["created_at"] + __import__("datetime").timedelta(hours=5,minutes=30)).strftime("%d %b %Y, %I:%M %p") if s.get("created_at") else "",
                **_pcs.fields(s, (infl or {}).get("account_id") and [infl.get("account_id")] or [], [(infl or {}).get("phone")]),
            })
            continue
        merchant = None
        try:
            merchant = (db.accounts.find_one({"_id": ObjectId(s.get("merchant_id",""))}) or db.merchants.find_one({"_id": ObjectId(s.get("merchant_id",""))}))
        except: pass
        store_doc = {}
        try:
            store_doc = db.stores.find_one({"_id": ObjectId(s.get("store_id",""))}, {"store_name":1}) or {}
        except: pass
        result.append({
            "merchant_name":  merchant.get("name") if merchant else "Unknown",
            "merchant_phone": merchant.get("phone") if merchant else "",
            "store_name":     store_doc.get("store_name", s.get("store_id","")),
            "plan":           s.get("plan"),
            "total":          s.get("total", 0),
            "gst":            s.get("gst", 0),
            "status":         s.get("status"),
            # Pay by Reward Points (Store subscriptions): shown in the existing list, no separate module
            "payment_method": s.get("payment_method") or ("RAZORPAY" if s.get("razorpay_payment_id") else ""),
            "points_redeemed": int(s.get("points_redeemed") or 0),
            "redemption_status": ("Redeemed" if s.get("points_status") == "redeemed" else
                                  "Reversed" if s.get("points_status") == "reversed" else
                                  "Not deducted" if s.get("points_status") == "not_deducted" else
                                  "In progress" if s.get("points_status") in ("reserved", "deducted") else ""),
            "reversal_status": "Reversed" if s.get("points_status") == "reversed" else ("None" if s.get("points_status") else ""),
            "subscription_ref": str(s.get("_id")),
            "from_date":      fd.strftime("%d %b %Y") if isinstance(fd, datetime) else str(fd or ""),
            "end_date":       ed.strftime("%d %b %Y") if isinstance(ed, datetime) else str(ed or ""),
            "created_at":     (s["created_at"] + __import__("datetime").timedelta(hours=5,minutes=30)).strftime("%d %b %Y, %I:%M %p") if s.get("created_at") else "",
            **_pcs.fields(s, [s.get("merchant_id")], [merchant.get("phone") if merchant else None]),
        })
    return [r for r in result if _pcountry.keep(r, _pc_want)]


# ===================== MERCHANT PAYMENT TRANSACTIONS =====================

@router.get("/merchant-transactions")
def list_merchant_transactions(country: str = "", a=Depends(get_current_admin)):
    """All payment transactions made by merchants (subscriptions + invoices)."""
    _check_perm(a, "Payments", "view")
    _pc_want = _pcountry.parse_filter(country)
    _pcs = _pcountry.PaymentCountries()
    result = []
    for inv in db.invoices.find(_scope(a, ("merchant_id",), ("merchant_phone",))).sort("created_at", -1):
        fd = inv.get("from_date"); ed = inv.get("end_date")
        result.append({
            "invoice_no":    inv.get("invoice_no", ""),
            "merchant_name": inv.get("merchant_name", ""),
            "merchant_phone":inv.get("merchant_phone", ""),
            "store_name":    inv.get("store_name", ""),
            "plan":          inv.get("plan", ""),
            "base_price":    inv.get("base_price", 0),
            "gst":           inv.get("gst", 0),
            "total":         inv.get("total", 0),
            "razorpay_payment_id": inv.get("razorpay_payment_id", ""),
            "from_date":     fd.strftime("%d %b %Y") if isinstance(fd, datetime) else str(fd or ""),
            "end_date":      ed.strftime("%d %b %Y") if isinstance(ed, datetime) else str(ed or ""),
            "created_at":    (inv["created_at"] + timedelta(hours=5,minutes=30)).strftime("%d %b %Y, %I:%M %p") if inv.get("created_at") else "",
            **_pcs.fields(inv, [inv.get("merchant_id"), inv.get("account_id")], [inv.get("merchant_phone")]),
        })
    return [r for r in result if _pcountry.keep(r, _pc_want)]

# ===================== POLICY MANAGEMENT =====================

@router.put("/policy/{policy_type}")
def save_policy(policy_type: str, body: dict, a=Depends(get_current_admin)):
    _check_perm(a, "Settings", "edit")
    allowed = ["privacy", "refund", "kyc"]
    if policy_type not in allowed:
        raise HTTPException(status_code=400, detail="Invalid policy type")
    db.policies.update_one(
        {"type": policy_type},
        {"$set": {"type": policy_type, "content": body.get("content", ""), "updated_at": datetime.utcnow()}},
        upsert=True
    )
    return {"ok": True, "type": policy_type}

# ===================== SOCIAL MEDIA LINKS =====================

@router.get("/social")
def get_social(a=Depends(get_current_admin)):
    doc = db.settings.find_one({"key": "social_links"}) or {}
    return {
        "whatsapp":  doc.get("whatsapp", ""),
        "facebook":  doc.get("facebook", ""),
        "instagram": doc.get("instagram", ""),
        "youtube":   doc.get("youtube", ""),
    }

@router.put("/social")
@router.post("/social")
def save_social(body: dict, a=Depends(get_current_admin)):
    """The pre-country endpoint, kept for older dashboard pages. The global WhatsApp number can only be CHANGED by a Super Admin; the
    facebook / instagram / youtube values are India's fallback links (the country-wise screen edits them per country)."""
    _check_perm(a, "Settings", "edit")
    if "whatsapp" in body and str(body.get("whatsapp") or "") != str((db.settings.find_one({"key": "social_links"}) or {}).get("whatsapp", "") or ""):
        _require_system_super_admin(a, "The global WhatsApp number can only be changed by a Super Admin")
    db.settings.update_one(
        {"key": "social_links"},
        {"$set": {"key": "social_links", **{k: body.get(k,"") for k in ["whatsapp","facebook","instagram","youtube"]}, "updated_at": datetime.utcnow()}},
        upsert=True
    )
    return {"ok": True}


# --- country-wise social links + the ONE global WhatsApp number (services/social_links.py) ---
def _is_system_super_admin(a) -> bool:
    role = a.get("role") if isinstance(a.get("role"), dict) else {}
    return a.get("role_name") == "Super Admin" and role.get("is_system_role") is True


def _require_system_super_admin(a, message="Only a Super Admin can do this"):
    if not _is_system_super_admin(a):
        raise HTTPException(403, message)


def _social_http(e: _social.SocialError) -> HTTPException:
    return HTTPException(e.status, {"code": e.code, "message": e.message, "field": e.field})


def _social_country(a, iso) -> str:
    """The country this admin may work on: a valid supported code, inside the country restriction of the admin."""
    try:
        code = _social.normalize_country(iso)
    except _social.SocialError as e:
        raise _social_http(e)
    if not code:
        raise HTTPException(422, {"code": "invalid_country", "message": "Select a country.", "field": "country"})
    scope = _dc.scope(a)
    if scope and scope != code:
        raise HTTPException(403, "You can only manage the social links of your own country")
    return code


@router.get("/social/countries")
def social_countries(a=Depends(get_current_admin)):
    """Countries offered by the Social Media screen (the one country master); a country-restricted admin sees only its own."""
    scope = _dc.scope(a)
    if scope == _dc.INVALID_SCOPE:
        return []
    return _social.selectable_countries(scope)


@router.get("/social/countries/{iso}")
def social_get_country(iso: str, a=Depends(get_current_admin)):
    code = _social_country(a, iso)
    return {"country": code, **_social.country_links(code)}


@router.put("/social/countries/{iso}")
def social_save_country(iso: str, body: dict, a=Depends(get_current_admin)):
    _check_perm(a, "Settings", "edit")
    code = _social_country(a, iso)
    try:
        links = _social.save_country(code, body, str(a.get("_id")))
    except _social.SocialError as e:
        raise _social_http(e)
    return {"ok": True, "country": code, **links}


@router.put("/social/whatsapp")
def social_save_whatsapp(body: dict, a=Depends(get_current_admin)):
    """The ONE global WhatsApp number (never per country). Super Admin only."""
    _require_system_super_admin(a, "The global WhatsApp number can only be changed by a Super Admin")
    try:
        wa = _social.save_whatsapp(body.get("whatsapp"), str(a.get("_id")))
    except _social.SocialError as e:
        raise _social_http(e)
    return {"ok": True, "whatsapp": wa}


# ===================== DISCOUNT CODES =====================

_DISCOUNT_TYPES  = {"VALUE", "PERCENTAGE"}
_DISCOUNT_SCOPES = {"STORE", "BANNERS", "PRODUCTS", "INFLUENCER", "ALL"}

@router.get("/discounts")
def list_discounts(a=Depends(get_current_admin)):
    # BUG FIX (QA): `active` was a stored boolean set once at creation and
    # never recomputed, so a code whose expiry_date had already passed kept
    # showing "Active" forever. Status is now derived at read time from the
    # real expiry_date (same real-time-status pattern used elsewhere, e.g.
    # admin.py's _compute_voucher_status for merchant vouchers), without
    # touching the stored `active` flag itself — an admin can still
    # manually deactivate/reactivate a non-expired code as before.
    docs = list(db.discounts.find().sort("created_at", -1))
    now = datetime.utcnow()
    result = []
    for d in docs:
        expiry_dt = d.get("expiry_date")
        is_expired = bool(expiry_dt and expiry_dt < now)
        result.append({
            "_id":         str(d["_id"]),
            "code":        d.get("code",""),
            "type":        d.get("type","VALUE"),
            "value":       d.get("value",0),
            "applies_to":  d.get("applies_to","ALL"),
            "max_uses":    d.get("max_uses",0),
            "used_count":  d.get("used_count",0),
            "active":      d.get("active",True),
            "is_expired":  is_expired,
            "expiry_date": expiry_dt.strftime("%Y-%m-%d") if expiry_dt else None,
            "created_at":  d["created_at"].strftime("%d %b %Y") if d.get("created_at") else "",
        })
    return result

@router.post("/discounts")
def create_discount(body: dict, a=Depends(get_current_admin)):
    _check_perm(a, "Deals", "add")
    code = (body.get("code","")).strip().upper()
    dtype = str(body.get("type","VALUE")).strip().upper()
    applies_to = str(body.get("applies_to","ALL")).strip().upper()
    value = float(body.get("value",0))
    if not code:
        raise HTTPException(400, "Code is required")
    if dtype not in _DISCOUNT_TYPES:
        raise HTTPException(400, "Type of Discount must be VALUE or PERCENTAGE")
    if applies_to not in _DISCOUNT_SCOPES:
        raise HTTPException(400, "Map With must be one of STORE, BANNERS, PRODUCTS, INFLUENCER, ALL")
    if dtype == "PERCENTAGE":
        if not (0 < value <= 100):
            raise HTTPException(400, "Percentage value must be between 1 and 100")
    else:
        if value < 1:
            raise HTTPException(400, "Value must be at least ₹1")
    if db.discounts.find_one({"code": code}):
        raise HTTPException(400, "Code already exists")
    expiry = None
    if body.get("expiry_date"):
        try: expiry = datetime.strptime(body["expiry_date"], "%Y-%m-%d")
        except: pass
    db.discounts.insert_one({
        "code": code,
        "type": dtype,
        "value": value,
        "applies_to": applies_to,
        "max_uses": int(body.get("max_uses",0)),
        "used_count": 0,
        "active": True,
        "expiry_date": expiry,
        "created_at": datetime.utcnow(),
    })
    return {"ok": True}

@router.put("/discounts/{discount_id}")
def update_discount(discount_id: str, body: dict, a=Depends(get_current_admin)):
    _check_perm(a, "Deals", "edit")
    update = {}
    if "active" in body: update["active"] = body["active"]
    if "type" in body:
        dtype = str(body["type"]).strip().upper()
        if dtype not in _DISCOUNT_TYPES:
            raise HTTPException(400, "Type of Discount must be VALUE or PERCENTAGE")
        update["type"] = dtype
    if "applies_to" in body:
        applies_to = str(body["applies_to"]).strip().upper()
        if applies_to not in _DISCOUNT_SCOPES:
            raise HTTPException(400, "Map With must be one of STORE, BANNERS, PRODUCTS, INFLUENCER, ALL")
        update["applies_to"] = applies_to
    if "value" in body:
        value = float(body["value"])
        # Validate against the resulting type (new type if provided in this
        # same request, else whatever's already stored on the document).
        effective_type = update.get("type")
        if not effective_type:
            existing = db.discounts.find_one({"_id": ObjectId(discount_id)}, {"type": 1}) or {}
            effective_type = existing.get("type", "VALUE")
        if effective_type == "PERCENTAGE":
            if not (0 < value <= 100):
                raise HTTPException(400, "Percentage value must be between 1 and 100")
        elif value < 1:
            raise HTTPException(400, "Value must be at least ₹1")
        update["value"] = value
    if "max_uses" in body: update["max_uses"] = int(body["max_uses"])
    if "expiry_date" in body:
        if body["expiry_date"]:
            try: update["expiry_date"] = datetime.strptime(body["expiry_date"], "%Y-%m-%d")
            except Exception: pass
        else:
            update["expiry_date"] = None
    if not update:
        raise HTTPException(400, "Nothing to update")
    db.discounts.update_one({"_id": ObjectId(discount_id)}, {"$set": update})
    return {"ok": True}

@router.delete("/discounts/{discount_id}")
def delete_discount(discount_id: str, a=Depends(get_current_admin)):
    _check_perm(a, "Deals", "delete")
    db.discounts.delete_one({"_id": ObjectId(discount_id)})
    return {"ok": True}

# ===================== INFLUENCERS (Phase 1: Admin CRUD only) =====================
# PRIVACY: `phone` is stored for future promotion-request functionality but is
# never included in any response here — the admin list/get responses below
# deliberately omit it, same discipline as the eventual public API will need.
# No public-facing endpoint is added in this phase.

def _influencer_row(d):
    """Admin-facing influencer representation. Phone is intentionally
    included here (admin-only view) but this shape must never be reused
    for a public/merchant-facing endpoint."""
    _ci = _countries_mod.country_info(str(d.get("country") or "").upper()) or _countries_mod.account_country({"phone": str(d.get("phone") or "")})
    return {
        "_id":          str(d["_id"]),
        "name":         d.get("name", ""),
        "state":        d.get("state", ""),
        "city":         d.get("city", ""),
        "category":     d.get("category", ""),
        "categories":   _derive_influencer_categories(d),
        "photo_url":    d.get("photo_url", ""),
        "social":       d.get("social", {}) or {},
        "rating":       d.get("rating", 0),
        "review_count": d.get("review_count", 0),
        "status":       d.get("status", "active"),
        "phone":        d.get("phone", ""),
        # Country: the profile's own `country` when it has one, else the one its phone number belongs to (country master; never from the city).
        "country":      str(d.get("country") or ""),
        "country_iso":  (_ci or {}).get("iso", ""),
        "country_name": (_ci or {}).get("name", ""),
        "country_flag": (_ci or {}).get("flag", ""),
        "created_at":   d["created_at"].strftime("%d %b %Y") if d.get("created_at") else "",
        "updated_at":   d["updated_at"].strftime("%d %b %Y") if d.get("updated_at") else "",
        # Influencer subscription/publish feature: absent on every record
        # created before this feature (admin-created records, and any
        # self-service profile created before this change) — defaulted here
        # to PAID/published/enabled so existing profiles display exactly as
        # "already published, no payment needed" rather than looking unpaid.
        "payment_status":   d.get("payment_status", "PAID"),
        "publish_status":   d.get("publish_status", "published"),
        "is_active":        d.get("is_active", True),
        "subscription_amount": d.get("subscription_amount", 0),
        "gst_percent_paid":    d.get("gst_percent", 0),
        "gst_amount":       d.get("gst_amount", 0),
        "total_amount":     d.get("total_amount", 0),
        "razorpay_order_id":   d.get("razorpay_order_id", ""),
        "razorpay_payment_id": d.get("razorpay_payment_id", ""),
        "paid_at":      d["paid_at"].strftime("%d %b %Y %I:%M %p") if d.get("paid_at") else "",
    }

def _validate_influencer_city(city: str) -> str:
    """Validate against the existing db.cities collection (single source of
    truth for city names — same pattern used for stores) and return the
    CANONICAL name/casing as stored there, not whatever case the admin typed."""
    city = (city or "").strip()
    if not city:
        raise HTTPException(400, "City is required")
    existing = db.cities.find_one({"name": {"$regex": f"^{city}$", "$options": "i"}})
    if not existing:
        raise HTTPException(400, f"'{city}' is not a recognized city. Add it under Cities first.")
    return existing["name"]

def _normalize_influencer_categories(raw_categories, raw_category_str):
    """Issue 3 (multi-category support): accepts either a new-style
    `categories` list or the legacy single `category` string, and returns
    (category_str, categories_list) always kept in sync — category_str is
    ", ".join(categories_list), so every EXISTING reader that expects a
    single string (admin dashboard JS, Flutter's public listing/profile/
    share-card) keeps working completely unchanged, while `categories_list`
    is the new canonical field for anything that wants real multi-select
    (the C2 authenticated influencer profile form). One consistent
    representation is always written to the document; nothing reads a
    stale/inconsistent pairing of the two fields."""
    if isinstance(raw_categories, list) and raw_categories:
        cats = [str(c).strip() for c in raw_categories if str(c).strip()]
    elif raw_category_str:
        cats = [str(raw_category_str).strip()]
    else:
        cats = []
    return ", ".join(cats), cats

def _derive_influencer_categories(d):
    """Read-path helper: for a document written before this change (only
    has the legacy `category` string, no `categories` list at all), derive
    a sensible categories list on the fly rather than requiring a
    migration. Existing records are never modified just by being read."""
    if isinstance(d.get("categories"), list) and d["categories"]:
        return d["categories"]
    legacy = str(d.get("category", "") or "").strip()
    return [legacy] if legacy else []

def _resolve_influencer_photo(raw: str, existing_url: str = "") -> str:
    """Same idiom used throughout admin.py for other entities' photos:
    if it's already a URL, keep it as-is (no re-upload); if it's new
    base64 data, upload it; if empty, keep whatever existed before.

    FIX (Item 2 — photos not appearing): this previously fell back to
    `existing_url` SILENTLY whenever the Cloudinary upload failed, so a
    save would report success while actually storing no photo at all —
    with nothing anywhere (server logs the admin can see, or the API
    response) indicating a photo was even attempted. That silent-fallback
    is the confirmed, reproducible bug: every other layer (storage field,
    both API responses, Flutter rendering) reads/returns whatever is
    actually in `photo_url` correctly — there was simply nothing valid
    there to read. Now a genuine upload failure raises a clear error
    instead, so it can be caught, reported here, and reproduced with
    real evidence in Railway logs.
    """
    raw = (raw or "").strip()
    if not raw:
        return existing_url
    if raw.startswith("http"):
        return raw
    cdn = _cloudinary_upload(raw, folder="offro/influencers")
    if cdn and cdn.startswith("http"):
        return cdn
    raise HTTPException(502, "Photo upload to Cloudinary failed — the influencer was not saved with a new photo. Please try again or use a smaller image.")

@router.get("/influencers")
def list_influencers(a=Depends(get_current_admin)):
    query = _scope(a, ("account_id",), ("phone",))
    docs = list(db.influencers.find(query).sort("created_at", -1))
    return [_influencer_row(d) for d in docs]

@router.post("/influencers")
def create_influencer(body: dict, a=Depends(get_current_admin)):
    _check_perm(a, "Influencers", "add")
    name = (body.get("name", "")).strip()
    if not name:
        raise HTTPException(400, "Name is required")
    # City handling matches Store create/update (create_store / update_store
    # above): the submitted value already comes from the shared
    # INDIA_STATES_CITIES State->City dropdown (same one the Store form
    # uses), so it is trusted as-is here rather than re-validated against
    # the separate, unmaintained db.cities collection (_validate_influencer_city,
    # defined above but no longer called here — that collection has no admin
    # UI to manage it, which is why real OffrO cities like "Ballari" were
    # being rejected even though Store accepts them with the same check-free
    # handling). Only a simple required/non-empty check remains, exactly
    # like Store performs no city validation at all beyond what the form itself
    # already constrains.
    city = (body.get("city", "") or "").strip()
    if not city:
        raise HTTPException(400, "City is required")
    if not _dc.city_value_allowed(a, city):                    # a city-restricted user only adds influencers in the assigned cities
        raise HTTPException(403, "Not permitted to add influencers outside your assigned cities")
    # Country: chosen in the form -> the city must belong to it (City Master) and the phone, when it carries a calling code, must be
    # of that country. Not sent (older clients) = unchanged behaviour, except a city that clearly belongs to another country.
    _explicit = str(body.get("country") or "").strip()
    _pci = _countries_mod.account_country({"phone": (body.get("phone", "") or "").strip()})
    _iso = _country_input(a, _explicit) if _explicit else (_pci["iso"] if _pci else "")
    if _explicit and str(body.get("phone", "") or "").strip().startswith("+") and _pci and _pci["iso"] != _iso:
        raise HTTPException(400, "The phone number's country must match the influencer's country (%s)." % _countries_mod.country_info(_iso)["name"])
    if _iso:
        _check_city_country(city, _iso, strict=bool(_explicit))
    category_str, categories_list = _normalize_influencer_categories(body.get("categories"), body.get("category", ""))
    status = str(body.get("status", "active")).strip().lower()
    if status not in ("active", "inactive"):
        raise HTTPException(400, "Status must be 'active' or 'inactive'")
    social_in = body.get("social") or {}
    social = {
        "instagram": str(social_in.get("instagram", "")).strip(),
        "facebook":  str(social_in.get("facebook", "")).strip(),
        "youtube":   str(social_in.get("youtube", "")).strip(),
    }
    photo_url = _resolve_influencer_photo(body.get("photo_url", ""))
    now = datetime.utcnow()

    # FIX (duplicate submissions): backend-level safety net behind the
    # frontend's disable-button guard. If an influencer with the exact same
    # name+city was created by ANY admin in the last 10 seconds, treat this
    # as a duplicate double-submit (e.g. a slow network + repeated click
    # racing past the disabled button) and return that existing record
    # instead of creating a second one. The window is intentionally short —
    # long enough to absorb a rapid double-click, far too short to ever
    # block two genuinely different admins legitimately adding two
    # different influencers who simply happen to share a name and city.
    if _dc.scope(a):                                # the influencer's phone decides its country
        _ci = _countries_mod.account_country({"phone": (body.get("phone", "") or "").strip()})
        if not _ci or _ci["iso"] != _dc.scope(a):
            raise HTTPException(403, "The phone number must belong to your country")
    _dedup_window_start = now - timedelta(seconds=10)
    _recent_dup = db.influencers.find_one({
        "name": {"$regex": f"^{name}$", "$options": "i"},
        "city": city,
        "created_at": {"$gte": _dedup_window_start},
    })
    if _recent_dup:
        return {"ok": True, "_id": str(_recent_dup["_id"])}

    doc = {
        "name": name,
        "state": (body.get("state", "") or "").strip(),
        "city": city,
        "category": category_str,
        "categories": categories_list,
        "photo_url": photo_url,
        "social": social,
        "rating": 0,
        "review_count": 0,
        "status": status,
        "phone": (body.get("phone", "")).strip(),
        "created_at": now,
        "updated_at": now,
    }
    if _explicit:
        doc["country"] = _iso
    res = db.influencers.insert_one(doc)
    return {"ok": True, "_id": str(res.inserted_id)}

@router.put("/influencers/{influencer_id}")
def update_influencer(influencer_id: str, body: dict, a=Depends(get_current_admin)):
    _check_perm(a, "Influencers", "edit")
    try:
        oid = ObjectId(influencer_id)
    except Exception:
        raise HTTPException(400, "Invalid influencer id")
    existing = db.influencers.find_one({"_id": oid})
    if not existing:
        raise HTTPException(404, "Influencer not found")
    _dc.require_record(a, existing, ("account_id",), ("phone",))
    if not _dc.city_allows(a, existing):
        raise HTTPException(403, "Not permitted to edit influencers outside your assigned cities")

    update = {}
    if "name" in body:
        name = (body["name"] or "").strip()
        if not name:
            raise HTTPException(400, "Name cannot be empty")
        update["name"] = name
    if "state" in body:
        update["state"] = (body["state"] or "").strip()
    if "city" in body:
        # Matches create_influencer() above: trust the submitted value (it
        # already comes from the shared INDIA_STATES_CITIES dropdown, same
        # as Store) instead of re-validating against the unmaintained
        # db.cities collection via _validate_influencer_city.
        new_city = (body["city"] or "").strip()
        if not new_city:
            raise HTTPException(400, "City cannot be empty")
        # FIX: validating that the city exists is not the same as validating
        # that THIS admin is allowed to move an influencer there. Without
        # this check, a city-scoped admin who legitimately owns an
        # influencer (per the check above) could move it to any other real
        # city, escaping their assigned_cities scope. Super Admin is
        # unaffected, matching the existing check above exactly.
        if not _dc.city_value_allowed(a, new_city):
            raise HTTPException(403, "Not permitted to move an influencer to a city outside your assigned cities")
        update["city"] = new_city
    if "category" in body or "categories" in body:
        category_str, categories_list = _normalize_influencer_categories(body.get("categories"), body.get("category", ""))
        update["category"] = category_str
        update["categories"] = categories_list
    if "status" in body:
        status = str(body["status"]).strip().lower()
        if status not in ("active", "inactive"):
            raise HTTPException(400, "Status must be 'active' or 'inactive'")
        update["status"] = status
    if "phone" in body:
        update["phone"] = (body["phone"] or "").strip()
    if "social" in body:
        social_in = body.get("social") or {}
        update["social"] = {
            "instagram": str(social_in.get("instagram", "")).strip(),
            "facebook":  str(social_in.get("facebook", "")).strip(),
            "youtube":   str(social_in.get("youtube", "")).strip(),
        }
    if "photo_url" in body:
        update["photo_url"] = _resolve_influencer_photo(body["photo_url"], existing.get("photo_url", ""))
    # Country / city rules - only when the country or the city is being changed (a status toggle or a name edit on an existing record
    # is never blocked); a changed country needs a city of that country, and nothing is reassigned silently.
    _explicit = str(body.get("country") or "").strip()
    _cur = str(existing.get("country") or "").upper() or (_countries_mod.account_country({"phone": str(existing.get("phone") or "")}) or {}).get("iso", "")
    _iso = _country_input(a, _explicit) if _explicit else (str(existing.get("country") or "").upper() or _cur)
    _city_changed = "city" in body and update.get("city") != str(existing.get("city") or "").strip()
    _country_changed = bool(_explicit) and _iso != _cur
    if _explicit:
        _ph = str(update.get("phone", existing.get("phone", "")) or "").strip()
        _pci = _countries_mod.account_country({"phone": _ph}) if _ph.startswith("+") else None
        if _pci and _pci["iso"] != _iso:
            raise HTTPException(400, "The phone number's country must match the influencer's country (%s)." % _countries_mod.country_info(_iso)["name"])
        update["country"] = _iso
    if _iso and (_city_changed or _country_changed):
        _check_city_country(update.get("city", existing.get("city", "")), _iso, strict=bool(_explicit))
    if not update:
        raise HTTPException(400, "Nothing to update")
    update["updated_at"] = datetime.utcnow()
    db.influencers.update_one({"_id": oid}, {"$set": update})
    return {"ok": True}

@router.delete("/influencers/{influencer_id}")
def delete_influencer(influencer_id: str, a=Depends(get_current_admin)):
    _check_perm(a, "Influencers", "delete")
    try:
        oid = ObjectId(influencer_id)
    except Exception:
        raise HTTPException(400, "Invalid influencer id")
    existing = db.influencers.find_one({"_id": oid})
    if not existing:
        raise HTTPException(404, "Influencer not found")
    _dc.require_record(a, existing, ("account_id",), ("phone",))
    if not _dc.city_allows(a, existing):
        raise HTTPException(403, "Not permitted to delete influencers outside your assigned cities")
    db.influencers.delete_one({"_id": oid})
    # Keep accounts.influencer_id from ever pointing at a now-deleted
    # document — same "delete permanently ends the profile/payment
    # relationship" rule as the self-service DELETE in routers/users.py.
    # A subsequent self-service profile creation for this account will
    # correctly be treated as brand new (fresh payment_status=UNPAID).
    account_id = existing.get("account_id")
    if account_id:
        db.accounts.update_one(
            {"_id": ObjectId(account_id), "influencer_id": influencer_id},
            {"$unset": {"influencer_id": ""}},
        )
    return {"ok": True}

# ===================== ABOUT US =====================

@router.get("/about")
def get_about(a=Depends(get_current_admin)):
    doc = db.settings.find_one({"key": "about_us"}) or {}
    return {"content": doc.get("content", "")}

@router.put("/about")
def save_about(body: dict, a=Depends(get_current_admin)):
    _check_perm(a, "Settings", "edit")
    db.settings.update_one(
        {"key": "about_us"},
        {"$set": {"key": "about_us", "content": body.get("content",""), "updated_at": datetime.utcnow()}},
        upsert=True
    )
    return {"ok": True}

# ===================== REVIEW VISIBILITY SETTINGS =====================

@router.get("/review-visibility")
def get_review_visibility(a=Depends(get_current_admin)):
    """Return which review sections are visible in the app."""
    doc = db.settings.find_one({"key": "review_visibility"}) or {}
    return {
        "store_reviews":   doc.get("store_reviews",   True),
        "product_reviews": doc.get("product_reviews", True),
    }

@router.post("/review-visibility")
def save_review_visibility(body: dict, a=Depends(get_current_admin)):
    _check_perm(a, "Settings", "edit")
    """Persist which review sections are visible in the app."""
    db.settings.update_one(
        {"key": "review_visibility"},
        {"$set": {
            "key":             "review_visibility",
            "store_reviews":   bool(body.get("store_reviews",   True)),
            "product_reviews": bool(body.get("product_reviews", True)),
            "updated_at":      datetime.utcnow(),
        }},
        upsert=True
    )
    return {"ok": True}


# ===================== GIFT VOUCHER / WITHDRAW REQUESTS =====================

# ── gift voucher requests: per-request currency / partners (Pricing & Plans -> Reward Redemption Points) ─────────────────────
_INDIA_VOUCHER_PARTNERS = ["Amazon", "Flipkart"]


def _wd_points(r) -> int:
    try:
        return int(r.get("points", r.get("amount", 200)))
    except (TypeError, ValueError):
        return 200


def _wd_currency(r) -> tuple:
    """(code, symbol) stored with the request. Requests made before per-country rewards carry none: they were all rupees."""
    code = str(r.get("currency_code") or "INR").strip().upper() or "INR"
    sym = str(r.get("currency_symbol") or ("₹" if code == "INR" else code))
    return code, sym


def _wd_value(r) -> float:
    """The voucher value stored with the request (points x the conversion rate of ITS country at the time). A legacy request without
    one was always points / 10 in rupees."""
    v = r.get("voucher_value")
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    return round(_wd_points(r) / 10, 2)


def _wd_money(r) -> str:
    """"₹20" for rupees, "SAR 5" for any other currency - never a rupee sign on a non-INR request."""
    code, sym = _wd_currency(r)
    n = _wd_value(r)
    num = str(int(n)) if n == int(n) else ("%.2f" % n).rstrip("0").rstrip(".")
    return f"{sym}{num}" if code == "INR" else f"{code} {num}"


def _wd_partner_options(r) -> list:
    """The voucher providers the Fulfill dialog offers for THIS request: the partner names stored with it (its country's settings).
    Rupee requests without any keep India's Amazon / Flipkart; another country without partner names gets none (the admin types one)."""
    partners = [str(x).strip() for x in (r.get("voucher_partners") or []) if str(x).strip()]
    if partners:
        return partners
    return list(_INDIA_VOUCHER_PARTNERS) if _wd_currency(r)[0] == "INR" else []


@router.get("/withdraw-requests")
def get_withdraw_requests(a=Depends(get_current_admin)):
    """Get all pending gift voucher withdrawal requests"""
    requests = list(db.withdraw_requests.find(_scope(a, ("user_id",), ("phone",))).sort("_id", -1))
    result = []
    for r in requests:
        result.append({
            "_id": str(r["_id"]),
            "user_id": r.get("user_id",""),
            "user_name": r.get("user_name",""),
            "phone": r.get("phone",""),
            "email": r.get("email",""),
            "points": r.get("points", r.get("amount", 200)),
            "voucher_value": r.get("voucher_value", round(r.get("points", r.get("amount", 200)) / 10, 2)),
            # Requests made before per-country rewards have no currency: they were all rupees.
            "country": r.get("country") or "IN",
            "currency_code": r.get("currency_code") or "INR",
            "currency_symbol": r.get("currency_symbol") or "₹",
            "voucher_partners": r.get("voucher_partners") or [],
            "voucher_partner_options": _wd_partner_options(r),
            "status": r.get("status","pending"),
            "voucher_code": r.get("voucher_code",""),
            "voucher_type": r.get("voucher_type",""),
            "fulfilled_at": r.get("fulfilled_at",""),
            "created_at": str(r.get("created_at",""))[:10] if r.get("created_at") else "",
        })
    return result

@router.post("/withdraw-requests/{request_id}/fulfill")
def fulfill_withdraw_request(request_id: str, body: dict, a=Depends(get_current_admin)):
    _check_perm(a, "Payments", "edit")
    """Send gift voucher to user - deduct points and clear pending flag"""
    # product_code / product_type are the names the Fulfill dialog used to send; both spellings are accepted.
    voucher_code = str(body.get("voucher_code", body.get("product_code", "")) or "").strip()
    if not voucher_code:
        raise HTTPException(400, "Voucher code is required")
    try:
        req = db.withdraw_requests.find_one({"_id": ObjectId(request_id)})
    except Exception:
        req = None
    if not req:
        raise HTTPException(404, "Request not found")
    _dc.require_record(a, req, ("user_id",), ("phone",))
    if req.get("status") == "fulfilled":
        raise HTTPException(400, "Already fulfilled")
    # The provider must be one this request's country offers; a country without partner names takes any plain name the admin types.
    voucher_type = " ".join(str(body.get("voucher_type", body.get("product_type", "")) or "").split())
    options = _wd_partner_options(req)
    if options:
        if not voucher_type:
            voucher_type = options[0]
        hit = [o for o in options if o.lower() == voucher_type.lower()]
        if not hit:
            raise HTTPException(400, {"code": "invalid_voucher_type", "field": "voucher_type",
                                      "message": "Choose one of this request's voucher partners: " + ", ".join(options)})
        voucher_type = hit[0]
    else:
        if not voucher_type:
            raise HTTPException(400, {"code": "voucher_type_required", "field": "voucher_type", "message": "Enter the voucher provider"})
        if len(voucher_type) < 2 or len(voucher_type) > 40 or "<" in voucher_type or ">" in voucher_type or any(ord(c) < 32 for c in voucher_type):
            raise HTTPException(400, {"code": "invalid_voucher_type", "field": "voucher_type",
                                      "message": "The voucher provider must be 2 to 40 characters without markup"})
    
    user_id = req.get("user_id")
    points = _wd_points(req)
    code, _sym = _wd_currency(req)

    # Deduct points from user now
    user = db.accounts.find_one({"_id": ObjectId(user_id)}) or db.users.find_one({"_id": ObjectId(user_id)})
    if user:
        pool = user.get("pool_points", 0)
        visit = user.get("visit_points", 0)
        remaining = points
        new_pool = pool
        new_visit = visit
        if new_pool >= remaining:
            new_pool -= remaining
        else:
            remaining -= new_pool
            new_pool = 0
            new_visit = max(0, new_visit - remaining)
        db.accounts.update_one(
            {"_id": ObjectId(user_id)},
            {"$set": {
                "visit_points": new_visit,
                "pool_points": new_pool,
                "pending_withdraw": False
            }}
        )
        # Log transaction
        db.point_transactions.insert_one({
            "user_id": user_id,
            "type": "debit",
            "points": points,
            # The value and currency stored with the request (never a rupee calculation for another country).
            "description": f"Gift Voucher Redeemed: {voucher_type} {_wd_money(req)}",
            "currency_code": code,
            "voucher_value": _wd_value(req),
            "date": datetime.utcnow().strftime("%Y-%m-%d")
        })
    
    # Update request as fulfilled
    db.withdraw_requests.update_one(
        {"_id": ObjectId(request_id)},
        {"$set": {
            "status": "fulfilled",
            "voucher_code": voucher_code,
            "voucher_type": voucher_type,
            "fulfilled_at": datetime.utcnow().strftime("%Y-%m-%d %H:%M")
        }}
    )
    return {"ok": True, "message": f"{voucher_type} voucher sent successfully"}


# ===================== PROMO SLIDERS =====================

def _slider_visible(a, d) -> bool:
    """A country-restricted user sees a promo slider only when it is theirs: targeted to ONLY their country (`countries`), else - for a
    merchant-attributed slider with no targeting - when its merchant is in their country. Global / legacy sliders stay with unrestricted users.
    On top of that a city-restricted user sees a merchant's slider only when its city is one of their assigned cities."""
    from services import banner_countries as _bc
    if _dc.scope(a):
        if _bc.of(d):
            ok = _bc.visible_to_admin(a, d)
        elif d.get("merchant_id") or d.get("merchant_phone"):
            ok = _dc.record_in_scope(a, d, ("merchant_id",), ("merchant_phone",))
        else:
            ok = False
        if not ok:
            return False
    return _slider_city_ok(a, d)


@router.get("/promo-sliders")
def list_promo_sliders(a=Depends(get_current_admin)):
    from services import banner_countries as _bc
    docs = [d for d in db.promo_sliders.find().sort("sort_order", 1) if _slider_visible(a, d)]
    result = []
    for d in docs:
        created = d.get("created_at", "")
        created_str = created.strftime("%d %b %Y %H:%M") if isinstance(created, datetime) else str(created)[:16]
        result.append({
            "id":            str(d["_id"]),
            "_id":           str(d["_id"]),
            "title":         d.get("title", ""),
            "image_url":     d.get("image_url", ""),
            "media_type":    d.get("media_type") or "image",
            "link_url":      d.get("link_url", ""),
            "sort_order":    d.get("sort_order", 0),
            "is_active":     d.get("is_active", True),
            # expiry & dates
            "from_date":     d.get("from_date", ""),
            "end_date":      d.get("end_date", d.get("expires_at", "")),
            "expires_at":    d.get("end_date", d.get("expires_at", "")),
            "duration_days": d.get("duration_days", d.get("days", "")),
            # merchant attribution
            "merchant_name":  d.get("merchant_name", ""),
            "merchant_phone": d.get("merchant_phone", ""),
            "source":         d.get("source", "admin"),
            "source_banner_id": d.get("source_banner_id", ""),
            "city":           d.get("city", ""),
            "store_id":       str(d.get("store_id", "") or ""),
            "store_name":     d.get("store_name", ""),
            # audit
            "created_at":    created_str,
            # soft-delete & toggle fields
            "deleted_by_admin": d.get("deleted_by_admin", False),
            "invoice_no":    d.get("invoice_no", ""),
            "approval_status": d.get("approval_status", "approved"),
            "countries":     _bc.of(d),              # [] = all countries
        })
    return result

@router.post("/promo-sliders")
def create_promo_slider(data: dict, a=Depends(get_current_admin)):
    _check_perm(a, "Banners", "add")
    if not data.get("image_url"):
        raise HTTPException(400, "image_url required")
    from services import banner_countries as _bc
    _countries_sel = _bc.for_admin(a, data.get("countries"))
    # Auto-calculate end_date from from_date + days if not provided
    from_date = data.get("from_date", "")
    days      = int(data.get("days", 0))
    end_date  = data.get("end_date", "")
    if from_date and days > 0 and not end_date:
        from datetime import timedelta
        try:
            fd = datetime.strptime(from_date, "%Y-%m-%d")
            end_date = (fd + timedelta(days=days - 1)).strftime("%Y-%m-%d")
        except Exception:
            pass
    # Normalize merchant_phone to last 10 digits for consistent matching
    import re as _re
    raw_phone = str(data.get("merchant_phone", "") or "").strip()
    from utils.phone import slider_phone_key as _spk      # Indian -> last 10 digits (unchanged); international -> digits-only E.164
    merchant_phone_norm = _spk(raw_phone) if raw_phone else ""

    doc = {
        "title":          data.get("title", ""),
        "image_url":      _cloudinary_upload(data["image_url"], folder="offro/sliders"),
        "link_url":       data.get("link_url", ""),
        "sort_order":     int(data.get("sort_order", 0)),
        "is_active":      bool(data.get("is_active", True)),
        "from_date":      from_date,
        "end_date":       end_date,
        "expires_at":     end_date,
        "duration_days":  days,
        "merchant_name":  data.get("merchant_name", ""),
        "merchant_phone": merchant_phone_norm,
        "source":         "admin",
        "countries":      _countries_sel,
        "created_at":     datetime.utcnow(),
    }
    r = db.promo_sliders.insert_one(doc)
    return {"message": "Slider created", "id": str(r.inserted_id)}

@router.put("/promo-sliders/{sid}")
def update_promo_slider(sid: str, data: dict, a=Depends(get_current_admin)):
    _check_perm(a, "Banners", "edit")
    upd = {}
    import re as _re
    from services import banner_countries as _bc
    if _dc.restricted(a) or "countries" in data:
        try:
            _cur = db.promo_sliders.find_one({"_id": ObjectId(sid)})
        except Exception:
            raise HTTPException(400, "Invalid slider ID")
        if _cur is None:
            if _dc.restricted(a):
                raise HTTPException(404, "Not found")
        elif not _slider_visible(a, _cur):
            raise HTTPException(404, "Not found")
    if "countries" in data:
        upd["countries"] = _bc.for_admin(a, data.get("countries"))
    for f in ["title", "image_url", "link_url", "from_date", "end_date", "merchant_name"]:
        if f in data: upd[f] = data[f]
    if "merchant_phone" in data:
        raw_p = str(data["merchant_phone"] or "").strip()
        from utils.phone import slider_phone_key as _spk
        upd["merchant_phone"] = _spk(raw_p) if raw_p else ""
    if "sort_order"    in data: upd["sort_order"]    = int(data["sort_order"])
    if "is_active"     in data: upd["is_active"]     = bool(data["is_active"])
    if "days"          in data: upd["duration_days"]  = int(data["days"])
    # Keep expires_at in sync with end_date
    if "end_date" in upd: upd["expires_at"] = upd["end_date"]
    # Auto-calculate end_date from from_date + days
    if "from_date" in data and "days" in data and "end_date" not in data:
        from datetime import timedelta
        try:
            fd = datetime.strptime(data["from_date"], "%Y-%m-%d")
            calc_end = (fd + timedelta(days=int(data["days"]) - 1)).strftime("%Y-%m-%d")
            upd["end_date"]   = calc_end
            upd["expires_at"] = calc_end
        except Exception:
            pass
    if not upd: raise HTTPException(400, "Nothing to update")
    upd["updated_at"] = datetime.utcnow().isoformat()
    db.promo_sliders.update_one({"_id": ObjectId(sid)}, {"$set": upd})
    return {"message": "Updated"}

@router.delete("/promo-sliders/{sid}")
def delete_promo_slider(sid: str, a=Depends(get_current_admin)):
    _check_perm(a, "Banners", "delete")
    if _dc.restricted(a):
        try:
            _cur = db.promo_sliders.find_one({"_id": ObjectId(sid)})
        except Exception:
            raise HTTPException(400, "Invalid slider ID")
        if _cur is None or not _slider_visible(a, _cur):
            raise HTTPException(404, "Not found")
    db.promo_sliders.delete_one({"_id": ObjectId(sid)})
    return {"message": "Deleted"}


# ===================== NOTIFICATIONS =====================

@router.post("/upload-image")
async def upload_notification_image(file: UploadFile = File(...), a=Depends(get_current_admin)):
    _check_perm(a, "Notifications", "edit")
    _check_perm(a, "Notifications", "edit")
    """Upload an image for use in notifications. Returns a public URL."""
    import base64, mimetypes, time
    try:
        if not file.content_type or not file.content_type.startswith("image/"):
            raise HTTPException(status_code=400, detail="Only image files are allowed")

        contents = await file.read()
        if len(contents) > 2 * 1024 * 1024:  # 2 MB max
            raise HTTPException(status_code=400, detail="Image too large (max 2 MB)")

        # Store in MongoDB GridFS-style as a document with base64 content
        # And return a URL that serves it via a GET endpoint
        ext = mimetypes.guess_extension(file.content_type) or ".jpg"
        ext = ext.replace(".jpe", ".jpg")
        img_id = str(int(time.time() * 1000))
        doc = {
            "_id": img_id,
            "content_type": file.content_type,
            "data": base64.b64encode(contents).decode(),
            "filename": file.filename or f"notif_{img_id}{ext}",
            "created": time.time(),
        }
        db.notification_images.replace_one({"_id": img_id}, doc, upsert=True)

        # Return public serving URL
        base_url = os.environ.get("BASE_URL", "https://offro-backend-production.up.railway.app")
        url = f"{base_url}/admin/notification-image/{img_id}{ext}"
        return {"url": url, "id": img_id}
    except HTTPException:
        raise
    except Exception as e:
        print(f"[UPLOAD] Error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/notification-image/{img_id}")
def serve_notification_image(img_id: str):
    """Serve a previously uploaded notification image."""
    from fastapi.responses import Response
    # Strip extension from img_id
    bare_id = img_id.split(".")[0]
    doc = db.notification_images.find_one({"_id": bare_id})
    if not doc:
        raise HTTPException(status_code=404, detail="Image not found")
    import base64
    data = base64.b64decode(doc["data"])
    return Response(content=data, media_type=doc.get("content_type", "image/jpeg"),
                    headers={"Cache-Control": "public, max-age=86400"})


@router.get("/notifications")
def list_notifications(a=Depends(get_current_admin)):
    _own = _dc.scope(a)
    _full = _dc.sees_full_numbers(a)
    docs = list(db.notifications.find({"country": _own} if _own else {}).sort("_id", -1).limit(100))
    result = []
    for d in docs:
        _tp = d.get("target_phone", "")
        result.append({
            "_id": str(d["_id"]),
            "id": str(d["_id"]),
            "title": d.get("title",""),
            "body": d.get("body",""),
            "target": d.get("target","all_users"),
            "target_phone": _tp if _full else _dc.mask_phone(_tp),
            "target_city":  d.get("target_city",""),
            "image_url": d.get("image_url",""),
            "status": d.get("status","sent"),
            "sent_at": d.get("sent_at",""),
            "created_at": d.get("created_at",""),
            "processed": d.get("processed", d.get("sent_count", 0)),
            # additive (Stage 1): counts of the send; absent on older records
            "country": d.get("country", ""),
            "sent_count": d.get("sent_count", 0),
            "failed_count": d.get("failed_count", 0),
            "skipped_count": d.get("skipped_count", 0),
            "eligible_records": d.get("eligible_records"),
        })
    return result


@router.delete("/notifications/{notif_id}")
def delete_notification(notif_id: str, a=Depends(get_current_admin)):
    _check_perm(a, "Notifications", "delete")
    """Delete a single notification record from history."""
    from bson import ObjectId
    try:
        result = db.notifications.delete_one({"_id": ObjectId(notif_id)})
        if result.deleted_count == 0:
            raise HTTPException(status_code=404, detail="Notification not found")
        return {"message": "Notification deleted"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

@router.post("/notifications/process-queue")
def process_notification_queue(a=Depends(get_current_admin)):
    _check_perm(a, "Notifications", "edit")
    """Retry all queued/failed notifications."""
    queued = list(db.notifications.find(
        {"status": {"$in": ["queued", "failed", "error"]}},
        {"_id": 1, "title": 1, "body": 1, "target": 1, "target_phone": 1,
         "target_city": 1, "image_url": 1}
    ).limit(50))
    processed = failed = skipped = 0
    for n in queued:
        try:
            # Re-trigger send by calling the function with same data
            from bson import ObjectId
            result = db.notifications.update_one(
                {"_id": n["_id"]},
                {"$set": {"status": "retried"}}
            )
            skipped += 1  # Mark as retried — actual resend requires full send logic
        except Exception as e:
            failed += 1
    return {"processed": processed, "failed": failed, "skipped": skipped, "total": len(queued)}

@router.post("/notifications/send")
def send_notification(data: dict, a=Depends(get_current_admin)):
    _check_perm(a, "Notifications", "add")
    import json as _json, time as _time, urllib.request as _ureq, base64 as _b64

    title      = (data.get("title") or "").strip()
    body       = (data.get("body")  or "").strip()
    target     = (data.get("target") or "all_users").strip()
    use_topic  = data.get("use_topic", target != "specific")
    image_url  = (data.get("image_url") or "").strip()
    dry_run    = bool(data.get("dry_run"))

    if not title or not body:
        raise HTTPException(400, "title and body are required")

    from services import notification_audience as _aud
    from services import security_audit as _sec
    _iso = _dc.scope(a)
    _city_limit = _aud.city_restriction(a)
    _plan = None
    if target == "specific":
        if _iso or _city_limit is not None:
            # A restricted user may only message an account inside their own country / assigned cities.
            from routers.users import _phone_variants as _pv
            _rec = db.accounts.find_one({"phone": {"$in": _pv((data.get("target_phone") or "").strip())}})
            _dc.require_account(a, _rec)
            if _city_limit is not None and not _aud._in_assigned((_rec or {}).get("city"), _city_limit):
                raise HTTPException(404, "Not found")
    elif target in _aud.BROADCAST_TARGETS or target == "offers":
        # Offers is refused and city / all are resolved here, BEFORE anything is uploaded or sent (HTTPException = nothing happened).
        _plan = _aud.build(a, "all_users" if target == "all" else target,
                           (data.get("target_city") or "").strip(), (data.get("target_country") or "").strip())
        use_topic = False
    else:
        raise HTTPException(400, "Unknown notification target")

    if dry_run:                                        # counts only: nothing is uploaded, sent, stored or audited
        return {"dry_run": True, "target": target, **_aud.summary(_plan or {})}

    # Upload to Cloudinary if it's a base64 image
    if image_url and (image_url.startswith("data:") or not image_url.startswith("http")):
        image_url = _cloudinary_upload(image_url, folder="offro/notifications")

    sent_at = (datetime.utcnow() + timedelta(hours=5, minutes=30)).strftime("%d %b %Y, %I:%M %p")
    sent_count = 0
    fail_count = 0
    fcm_error  = ""
    status     = "queued"

    sa_json    = os.environ.get("FIREBASE_SERVICE_ACCOUNT_JSON", "").strip()
    project_id = os.environ.get("FIREBASE_PROJECT_ID", "").strip()

    def _get_access_token(sa_json_str, pid):
        """Build a JWT and exchange it for a Google OAuth2 access token."""
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding
        from cryptography.hazmat.backends import default_backend
        sa = _json.loads(sa_json_str)
        client_email   = sa["client_email"]
        private_key_pem = sa["private_key"]
        now = int(_time.time())
        header  = _b64.urlsafe_b64encode(_json.dumps({"alg":"RS256","typ":"JWT"}).encode()).rstrip(b"=")
        payload = _b64.urlsafe_b64encode(_json.dumps({
            "iss": client_email,
            "scope": "https://www.googleapis.com/auth/firebase.messaging",
            "aud": "https://oauth2.googleapis.com/token",
            "iat": now, "exp": now + 3600
        }).encode()).rstrip(b"=")
        pk = serialization.load_pem_private_key(
            private_key_pem.encode(), password=None, backend=default_backend())
        sign_input = header + b"." + payload
        sig = pk.sign(sign_input, padding.PKCS1v15(), hashes.SHA256())
        jwt_token = (sign_input + b"." + _b64.urlsafe_b64encode(sig).rstrip(b"=")).decode()
        token_data = (
            "grant_type=urn%3Aietf%3Aparams%3Aoauth%3Agrant-type%3Ajwt-bearer"
            f"&assertion={jwt_token}"
        ).encode()
        req = _ureq.Request("https://oauth2.googleapis.com/token", data=token_data,
                            headers={"Content-Type": "application/x-www-form-urlencoded"})
        with _ureq.urlopen(req, timeout=12) as r:
            return _json.loads(r.read())["access_token"], sa.get("project_id", pid)

    def _build_fcm_message(*, token=None, topic=None):
        """Build FCM v1 message body for a token or topic."""
        dest = {"token": token} if token else {"topic": topic}
        # FCM v1 API only accepts https:// image URLs — reject base64/data URIs
        _fcm_image = image_url if (image_url and image_url.startswith("https://")) else ""
        notif_android = {
            "channel_id": "offro_high_importance",
            "click_action": "FLUTTER_NOTIFICATION_CLICK",
            "sound": "default",
        }
        if _fcm_image:
            notif_android["image"] = _fcm_image
        # APNs payload for iOS.
        # CRITICAL: We include an explicit "alert" key with title+body.
        # Without it, FCM v1 may not auto-generate alert from the notification
        # block when custom aps fields are present, causing iOS to treat the
        # push as a SILENT notification (no alert) and throttle subsequent
        # deliveries. With explicit alert + content-available:1, iOS sees a
        # VISIBLE notification with background delivery — NOT throttled.
        # content-available:1 is required for the FCM plugin to fire
        # onMessage (foreground) via didReceiveRemoteNotification:fetchCompletionHandler:
        #
        # BUG FIX (badge stuck / wrong count): this used to hardcode
        # "badge": 1 on every single push. Since APNs applies whatever
        # absolute number the payload carries the instant a push is
        # delivered — even while the app is backgrounded, with no app code
        # involved — every notification reset the visible badge to exactly
        # 1, regardless of how many notifications were already unread, and
        # nothing ever set it back to 0 on read (the OS badge is a separate
        # system counter from anything stored in the app). There is no
        # server-side per-device unread-count tracking in this codebase, so
        # the backend cannot know the correct absolute number to send here.
        # The badge key is intentionally omitted — the app now owns the
        # real, live badge count itself (see main.dart's `_badgeChannel`/
        # `setBadge`/`clearBadge` calls, which read the same
        # Prefs.getUnreadCount() already used for the in-app bell badge) and
        # asserts the true count via the existing native method channel on
        # every receive/read/app-restart, instead of relying on this payload.
        _aps = {
            "alert": {"title": title, "body": body},
            "sound": "default",
            "mutable-content": 1,
            "content-available": 1,
        }
        _apns = {
            "payload": {"aps": _aps},
            "headers": {"apns-priority": "10"},
        }
        if _fcm_image:
            # iOS image in FCM notification: needs fcm_options.image
            _apns["fcm_options"] = {"image": _fcm_image}

        return {
            "message": {
                **dest,
                "notification": {"title": title, "body": body},
                "android": {
                    "priority": "high",
                    "notification": notif_android,
                },
                "apns": _apns,
                "data": {
                    "type": "promo",
                    "title": title,
                    "body": body,
                    "image_url": image_url,
                    "screen": data.get("screen", ""),
                },
            }
        }

    def _fcm_send(access_token, project, msg_body):
        """POST one message to FCM v1 API. Returns message_id on success."""
        fcm_url = f"https://fcm.googleapis.com/v1/projects/{project}/messages:send"
        req = _ureq.Request(
            fcm_url,
            data=_json.dumps(msg_body).encode(),
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
            },
        )
        try:
            with _ureq.urlopen(req, timeout=12) as r:
                return _json.loads(r.read()).get("name", "ok")
        except _ureq.HTTPError as e:
            error_body = e.read().decode("utf-8", errors="replace") if hasattr(e, "read") else ""
            print(f"[FCM] HTTP {e.code} from FCM: {error_body}")
            raise

    if sa_json and (project_id or "project_id" in sa_json):
        try:
            access_token, _pid = _get_access_token(sa_json, project_id)

            # ── Determine how to send ──
            if _plan is not None:
                # Direct-token broadcast ONLY (no topic send: it caused duplicate notifications). The audience was already resolved
                # (country, city, role, duplicates) by services/notification_audience.build; there is no recipient cap.
                _tokens = _plan["tokens"]

                def _send_tok(tok):
                    _fcm_send(access_token, _pid, _build_fcm_message(token=tok))

                if len(_tokens) > _aud.INLINE_MAX:
                    # Large audience: persist the record first, send in the background, and let the history show the final counts.
                    _bg_doc = {
                        "title": title, "body": body, "target": target, "target_phone": "",
                        "target_city": data.get("target_city", "") if target == "city" else "",
                        "country": _plan["country"], "image_url": image_url, "status": "sending", "sent_at": sent_at,
                        "sent_count": 0, "processed": 0, "failed_count": 0,
                        "eligible_records": _plan["eligible_records"], "unique_tokens": _plan["unique_tokens"],
                        "skipped_no_token": _plan["skipped_no_token"], "skipped_duplicate": _plan["skipped_duplicate"],
                        "skipped_count": _plan["skipped_no_token"] + _plan["skipped_duplicate"],
                        "sent_by": {k: v for k, v in _sec.admin_ref(a).items() if k != "id"},
                        "created_at": datetime.utcnow(),
                    }
                    _nid = db.notifications.insert_one(_bg_doc).inserted_id
                    _admin_ref = _sec.admin_ref(a)

                    def _bg():
                        def _progress(s_, f_):
                            db.notifications.update_one({"_id": _nid}, {"$set": {"sent_count": s_, "processed": s_, "failed_count": f_}})
                        res = _aud.deliver(_tokens, _send_tok, _progress)
                        st = _aud.final_status(res["sent"], res["failed"])
                        db.notifications.update_one({"_id": _nid}, {"$set": {
                            "status": st, "sent_count": res["sent"], "processed": res["sent"], "failed_count": res["failed"],
                            "error_class": res["error"]}})
                        _sec.record("notification.send", _admin_ref, "ok" if st == "sent" else "failed", module="Notifications",
                                    target={"type": "notification", "id": str(_nid), "country": _plan["country"]},
                                    details={"target": target, "city": _bg_doc["target_city"], **_aud.summary(_plan),
                                             "sent": res["sent"], "failed": res["failed"], "final_status": st})
                    import threading as _threading
                    _threading.Thread(target=_bg, daemon=True, name="notif-send-" + str(_nid)).start()
                    return {"message": "Sending to %d devices in the background. Check the history for the final counts." % len(_tokens),
                            "status": "sending", "notification_id": str(_nid), "sent_count": 0, "failed_count": 0,
                            "skipped_count": _bg_doc["skipped_count"], **_aud.summary(_plan), "error": ""}

                _res = _aud.deliver(_tokens, _send_tok)
                sent_count = _res["sent"]
                fail_count = _res["failed"]
                fcm_error = ("%d of %d sends failed (%s)" % (fail_count, len(_tokens), _res["error"])) if fail_count else ""
                print(f"[FCM] broadcast target={target}: sent={sent_count} failed={fail_count} unique_tokens={len(_tokens)}")
                status = _aud.final_status(sent_count, fail_count)

            else:
                # Token-based send: used for specific user only
                phone = (data.get("target_phone") or "").strip()
                # ── Phone normalisation: use shared _phone_variants for consistency ──
                from routers.users import _phone_variants
                phone_variants = _phone_variants(phone)
                u = (db.accounts.find_one({"phone": {"$in": phone_variants}}, {"fcm_token": 1, "phone": 1}) or
                     db.users.find_one({"phone": {"$in": phone_variants}}, {"fcm_token": 1, "phone": 1}))
                print(f"[FCM] specific: phone={phone} variants={phone_variants} found={u is not None} stored_phone={u.get('phone') if u else None} has_token={bool(u and u.get('fcm_token'))}")
                
                # Fallback: check fcm_pending if user found but token missing, or user not found
                if not (u and u.get("fcm_token")):
                    pending = db.fcm_pending.find_one({"phone": {"$in": phone_variants}}, {"fcm_token": 1})
                    if pending and pending.get("fcm_token"):
                        print(f"[FCM] Found token in fcm_pending for phone={phone}")
                        tokens = [pending["fcm_token"]]
                    else:
                        tokens = []
                else:
                    tokens = [u["fcm_token"]]

                if not tokens:
                    status = "skipped_no_tokens"
                    matched_phone = u.get("phone","?") if u else "not_found"
                    fcm_error = f"No FCM token for phone={phone} (matched_phone={matched_phone}, user_found={u is not None})"
                else:
                    fail_count = 0
                    for tok in tokens:
                        try:
                            mid = _fcm_send(access_token, _pid, _build_fcm_message(token=tok))
                            print(f"[FCM] token send ok message_id={mid}")
                            sent_count += 1
                        except Exception as fe:
                            fail_count += 1
                            fcm_error = str(fe)
                            print(f"[FCM] token send FAILED: {fe}")
                    status = "sent" if fail_count == 0 else ("partial" if sent_count > 0 else "failed")

        except Exception as e:
            status = "error"
            fcm_error = str(e)
            print(f"[FCM] send_notification exception: {e}")
    else:
        status = "queued"
        fcm_error = "FIREBASE_SERVICE_ACCOUNT_JSON or FIREBASE_PROJECT_ID not set in Railway env"
        print(f"[FCM] env vars missing — queued only")

    # ── Persist to DB always ──
    _fail = fail_count
    doc = {
        "title": title, "body": body, "target": target,
        "target_phone": data.get("target_phone", ""),
        "target_city":  data.get("target_city", ""),
        "image_url": image_url,
        "status": status, "sent_at": sent_at,
        "sent_count": sent_count, "processed": sent_count,
        "created_at": datetime.utcnow(),
        "country": (_plan or {}).get("country", "") or _iso,
        "sent_by": {k: v for k, v in _sec.admin_ref(a).items() if k != "id"},
    }
    _extra = {}
    if _plan is not None:
        _extra = {**_aud.summary(_plan), "failed_count": _fail, "skipped_count": _plan["skipped_no_token"] + _plan["skipped_duplicate"]}
        doc.update({k: v for k, v in _extra.items() if k not in ("city", "country")})
    _nid = db.notifications.insert_one(doc).inserted_id
    if target != "specific":
        _sec.record("notification.send", _sec.admin_ref(a), "ok" if status == "sent" else "failed", module="Notifications",
                    target={"type": "notification", "id": str(_nid), "country": doc["country"]},
                    details={"target": target, "city": doc["target_city"] if target == "city" else "", **_extra,
                             "sent": sent_count, "final_status": status})

    msg_out = "Notification sent!" if status == "sent" else f"Notification saved (status: {status})"
    return {
        "message": msg_out,
        "status": status,
        "sent_count": sent_count,
        "notification_id": str(_nid),
        **_extra,
        "error": fcm_error if status not in ("sent", "queued") else "",
    }


# ═══════════════════════════════════════════════════════════
# ADMIN — FCM TOKEN DIAGNOSTIC (read-only)
# ═══════════════════════════════════════════════════════════

@router.get("/fcm-tokens")
def fcm_tokens_list(a=Depends(get_current_admin)):
    """
    READ-ONLY diagnostic — lists all registered FCM tokens.
    iOS tokens are typically longer and have a different format than Android.
    Use this to verify that an iOS device's token is actually registered.
    """
    tokens = []
    seen = set()
    _iso = _dc.scope(a)
    for coll_name, coll in [("accounts", db.accounts), ("users", db.users)]:
        if _iso and coll_name != "accounts":        # the legacy users collection has no reliable country -> never shown to a restricted user
            continue
        _fq = {"fcm_token": {"$exists": True, "$ne": ""}}
        if _iso:
            _fq = {"$and": [_fq, _dc.account_query(_iso)]}
        for rec in coll.find(_fq, {"fcm_token": 1, "phone": 1}).limit(500):
            tok = (rec.get("fcm_token") or "").strip()
            if not tok or tok in seen:
                continue
            seen.add(tok)
            # iOS FCM tokens are typically 160+ chars, start with a hex-like string
            # Android FCM tokens are typically 150+ chars, start with various prefixes
            is_ios = len(tok) > 150 and not tok.startswith("APA")
            tokens.append({
                "phone": rec.get("phone", "?"),
                "token_preview": tok[:30] + "...",
                "token_length": len(tok),
                "likely_platform": "iOS" if is_ios else "Android",
                "source": coll_name,
            })
    return {
        "total_tokens": len(tokens),
        "ios_count": len([t for t in tokens if t["likely_platform"] == "iOS"]),
        "android_count": len([t for t in tokens if t["likely_platform"] == "Android"]),
        "tokens": tokens,
    }


@router.get("/fcm-debug")
def fcm_debug(phone: str = "", a=Depends(get_current_admin)):
    """
    READ-ONLY diagnostic — checks all 3 collections for FCM tokens matching
    the given phone number. Returns exactly what the send-notification endpoint
    would find. Use this to verify iOS token registration after app rebuild.
    """
    from routers.users import _phone_variants

    raw_phone = phone.strip()
    if not raw_phone:
        raise HTTPException(400, "phone parameter is required")

    variants = _phone_variants(raw_phone)
    result = {
        "query_phone": raw_phone,
        "variants_tried": variants,
        "accounts": None,
        "users": None,
        "fcm_pending": None,
        "token_found": False,
        "token_source": "",
        "token_preview": "",
    }

    acc = db.accounts.find_one({"phone": {"$in": variants}}, {"fcm_token": 1, "phone": 1, "fcm_updated_at": 1})
    if acc:
        tok = acc.get("fcm_token", "")
        result["accounts"] = {
            "phone": acc.get("phone"),
            "has_token": bool(tok),
            "token_preview": tok[:20] + "..." if tok else "",
            "fcm_updated_at": str(acc.get("fcm_updated_at", "")),
        }
        if tok:
            result["token_found"] = True
            result["token_source"] = "accounts"
            result["token_preview"] = tok[:20] + "..."

    usr = db.users.find_one({"phone": {"$in": variants}}, {"fcm_token": 1, "phone": 1})
    if usr:
        tok = usr.get("fcm_token", "")
        result["users"] = {
            "phone": usr.get("phone"),
            "has_token": bool(tok),
            "token_preview": tok[:20] + "..." if tok else "",
        }
        if tok and not result["token_found"]:
            result["token_found"] = True
            result["token_source"] = "users"
            result["token_preview"] = tok[:20] + "..."

    pending = db.fcm_pending.find_one({"phone": {"$in": variants}}, {"fcm_token": 1, "phone": 1, "updated_at": 1})
    if pending:
        tok = pending.get("fcm_token", "")
        result["fcm_pending"] = {
            "phone": pending.get("phone"),
            "has_token": bool(tok),
            "token_preview": tok[:20] + "..." if tok else "",
            "updated_at": str(pending.get("updated_at", "")),
        }
        if tok and not result["token_found"]:
            result["token_found"] = True
            result["token_source"] = "fcm_pending"
            result["token_preview"] = tok[:20] + "..."

    return result


# ═══════════════════════════════════════════════════════════
# ADMIN — MERCHANT BANNER APPROVAL
# ═══════════════════════════════════════════════════════════

@router.get("/banner-forensics")
def banner_forensics(title: str = "", phone: str = "", a=Depends(get_current_admin)):
    """
    READ-ONLY FORENSIC TOOL — added specifically to investigate the recurring
    banner-duplication reports without guessing. Does ZERO writes. Queries the
    THREE raw collections directly (banner_orders, merchant_banners,
    promo_sliders) and returns every matching document EXACTLY as stored in
    MongoDB — no merging, no deduplication, no interpretation layer. This is
    the ground truth the admin dashboard's unified table is built FROM.

    Usage: log into the admin dashboard normally, then open this URL directly
    in the SAME browser tab/session (it reuses your existing admin_token
    cookie) — e.g.:
      https://admin.theoffro.com/admin/banner-forensics?title=test%20afterbuld
    or by phone:
      https://admin.theoffro.com/admin/banner-forensics?phone=8106074906

    Workflow to answer the open question definitively:
    1. Create ONE banner from the Merchant App.
    2. Immediately call this endpoint (by title or phone) → note counts/records.
    3. Approve it ONCE from the Admin dashboard.
    4. Immediately call this endpoint again (same title/phone) → diff the output.
       - If merchant_banners still shows exactly 1 doc, and its approval_status
         flipped pending -> approved, and promo_sliders shows exactly 1 new
         doc: the DB is completely correct — the duplicate row is a display
         bug in loadSliders()/renderBanners(), not a data problem.
       - If merchant_banners shows 2 (or more) docs at ANY point: that's the
         real, physical duplicate, and this output shows exactly which fields
         differ between them (title casing/spacing, store_id, from_date/
         end_date format) — the reason any exact-match dedup check missed it.
    """
    _check_perm(a, "Banners", "view")
    if not title and not phone:
        raise HTTPException(400, "Provide ?title=... or ?phone=... to search")

    def _clean(doc):
        # Return every stored field as-is (converted to JSON-safe types) —
        # no filtering, no renaming, no "helpful" transformation.
        out = {}
        for k, v in doc.items():
            if isinstance(v, ObjectId):
                out[k] = str(v)
            elif isinstance(v, datetime):
                out[k] = v.isoformat()
            else:
                out[k] = v
        return out

    from utils.phone import owner_key as _okey
    phone_digits = _okey(phone) if phone else ""

    mb_query_parts = []
    if title:
        mb_query_parts.append({"title": {"$regex": title, "$options": "i"}})
    if phone_digits:
        mb_query_parts.append({"merchant_phone": {"$regex": phone_digits}})
    mb_query = {"$or": mb_query_parts} if len(mb_query_parts) > 1 else mb_query_parts[0]

    mb_docs = list(db.merchant_banners.find(mb_query).sort("created_at", 1))
    ps_docs = list(db.promo_sliders.find(mb_query).sort("created_at", 1))

    # banner_orders never stores "title" (only set later at activation), so we
    # find it via merchant_phone directly AND via source_order_id referenced
    # on any matched merchant_banners doc — covers orders that never even
    # reached activation (e.g. an abandoned/duplicate order attempt).
    order_ids = set()
    for b in mb_docs:
        soid = b.get("source_order_id")
        if soid:
            order_ids.add(str(soid))
    bo_query_parts = []
    if phone_digits:
        bo_query_parts.append({"merchant_phone": {"$regex": phone_digits}})
    if order_ids:
        try:
            bo_query_parts.append({"_id": {"$in": [ObjectId(x) for x in order_ids]}})
        except Exception:
            pass
    bo_docs = []
    if bo_query_parts:
        bo_query = {"$or": bo_query_parts} if len(bo_query_parts) > 1 else bo_query_parts[0]
        bo_docs = list(db.banner_orders.find(bo_query).sort("created_at", 1))

    # ── Test 3, automated: call the ACTUAL list endpoints the admin dashboard
    # uses (same functions, same logic, zero duplication) and filter their
    # output for this search — shows exactly what the UI's two data sources
    # return, without anyone having to scroll a huge Network tab response.
    def _matches(row):
        t = (row.get("title") or "").lower()
        p = _okey(row.get("merchant_phone") or "")
        return (title and title.lower() in t) or (phone_digits and phone_digits == p)

    try:
        api_merchant_banners_full = list_merchant_banners(a)
    except Exception as e:
        api_merchant_banners_full = []
        _mb_api_error = str(e)
    else:
        _mb_api_error = None
    try:
        api_promo_sliders_full = list_promo_sliders(a)
    except Exception as e:
        api_promo_sliders_full = []
        _ps_api_error = str(e)
    else:
        _ps_api_error = None

    api_merchant_banners_matched = [r for r in api_merchant_banners_full if _matches(r)]
    api_promo_sliders_matched    = [r for r in api_promo_sliders_full if _matches(r)]

    return {
        "query": {"title": title, "phone": phone},
        "counts": {
            "banner_orders":    len(bo_docs),
            "merchant_banners": len(mb_docs),
            "promo_sliders":    len(ps_docs),
        },
        "records": {
            "banner_orders":    [_clean(d) for d in bo_docs],
            "merchant_banners": [_clean(d) for d in mb_docs],
            "promo_sliders":    [_clean(d) for d in ps_docs],
        },
        "TEST_3_live_api_check": {
            "note": "This calls the SAME /admin/merchant-banners and /admin/promo-sliders "
                    "functions the dashboard uses, filtered to your search term. If a title "
                    "appears more than once in EITHER list below, that endpoint is the source "
                    "of the duplicate row. If each appears exactly once total (combined), the "
                    "bug is purely in how the frontend JS merges/renders these two lists.",
            "merchant_banners_api_error": _mb_api_error,
            "promo_sliders_api_error":    _ps_api_error,
            "merchant_banners_api_matches": api_merchant_banners_matched,
            "promo_sliders_api_matches":    api_promo_sliders_matched,
            "merchant_banners_api_match_count": len(api_merchant_banners_matched),
            "promo_sliders_api_match_count":    len(api_promo_sliders_matched),
        },
    }


@router.get("/merchant-banners")
def list_merchant_banners(a=Depends(get_current_admin)):
    """All merchant-submitted banners with approval status.
    Returns ALL banners: pending/rejected from merchant_banners + approved from promo_sliders.
    Auto-enriches city/store_name from stores collection when missing (fixes old records)."""
    result = []
    seen_ids = set()

    def _enrich_and_build(b, source_col="merchant_banners", override_status=None):
        bid_str = str(b["_id"])
        if bid_str in seen_ids:
            return None
        seen_ids.add(bid_str)

        store_id   = str(b.get("store_id",   "") or "").strip()
        city       = str(b.get("city", "")       or b.get("store_city", "") or "").strip()
        store_name = str(b.get("store_name", "") or "").strip()
        merchant_id    = str(b.get("merchant_id",    "") or "").strip()
        merchant_phone = str(b.get("merchant_phone", b.get("phone", "")) or "").strip()

        if not city or not store_name:
            store_doc = None
            if store_id:
                try: store_doc = db.stores.find_one({"_id": ObjectId(store_id)}, {"city": 1, "store_name": 1})
                except Exception: pass
            if not store_doc and merchant_id:
                store_doc = db.stores.find_one({"merchant_id": merchant_id}, {"city": 1, "store_name": 1, "_id": 1})
            if not store_doc and merchant_phone:
                store_doc = db.stores.find_one({"merchant_phone": merchant_phone}, {"city": 1, "store_name": 1, "_id": 1})
            if store_doc:
                if not city:       city       = str(store_doc.get("city",       "") or "")
                if not store_name: store_name = str(store_doc.get("store_name", "") or "")
                if not store_id:   store_id   = str(store_doc.get("_id",        "") or "")
            if (city or store_name) and (not b.get("city") or not b.get("store_name")):
                try:
                    db[source_col].update_one(
                        {"_id": b["_id"]},
                        {"$set": {k: v for k, v in
                                  {"city": city, "store_name": store_name, "store_id": store_id}.items() if v}}
                    )
                except Exception: pass

        approval_status = override_status or b.get("approval_status", b.get("status", "pending_approval"))
        is_active        = bool(b.get("is_active", True))
        deleted_by_admin = bool(b.get("deleted_by_admin", False))
        if deleted_by_admin:
            approval_status = "removed"
        return {
            "_id":             bid_str,
            "merchant_id":     merchant_id,
            "merchant_name":   b.get("merchant_name", ""),
            "merchant_phone":  merchant_phone,
            "title":           b.get("title", ""),
            "image_url":       b.get("image_url", ""),
            "media_type":      b.get("media_type") or "image",
            "duration_days":   b.get("duration_days", b.get("duration", 30)),
            "duration":        b.get("duration_days", b.get("duration", 30)),
            "plan":            b.get("plan", ""),
            "status":          approval_status,
            "from_date":       b.get("from_date", b.get("start_date", "")),
            "end_date":        b.get("end_date", ""),
            "invoice_no":      b.get("invoice_no", ""),
            "amount":          b.get("total", 0),
            "created_at":      b["created_at"].strftime("%d %b %Y %H:%M") if isinstance(b.get("created_at"), datetime) else str(b.get("created_at", ""))[:16],
            "store_id":        store_id,
            "city":            city,
            "store_name":      store_name,
            "is_active":       is_active,
            "deleted_by_admin": deleted_by_admin,
            "source":          source_col,
        }

    # ── 1. promo_sliders — approved merchant banners (have source_banner_id) ──
    # Build this FIRST so we can also dedupe stray "pending" merchant_banners docs
    # below that are content-duplicates of an already-approved banner (e.g. from a
    # double-tap on "Activate Free Banner" creating 2 separate documents for the
    # same submission — one got approved, the other stayed pending forever).
    # NOTE: signature intentionally EXCLUDES from_date/end_date. Duplicate
    # submissions (double-tap race condition) always share the same
    # merchant+title+store, but from_date/end_date can differ trivially in
    # stored format (datetime vs string vs slightly different serialization),
    # which made the old exact-match signature silently fail to catch real
    # duplicates — that's why "stray" pending banners kept reappearing even
    # after the approved twin existed.
    # FIX (duplicate banners bug root cause): promo_sliders docs historically
    # never stored merchant_id (only merchant_name/merchant_phone), so a
    # signature keyed on merchant_id always compared "" against the real
    # merchant_id on the stray pending duplicate in merchant_banners — never
    # matching, so the duplicate was never hidden. merchant_phone IS reliably
    # present on both sides (mirrored during approval), so use phone as the
    # primary identity key, with merchant_id as a secondary fallback for the
    # rare case phone is blank on both.
    def _identity_key(doc):
        phone = str(doc.get("merchant_phone", "") or "").strip()
        if phone:
            return phone
        return str(doc.get("merchant_id", "") or "").strip()

    # FIX (false-positive dedup): the signature match below used to have no
    # time dimension, so a brand-new, legitimate banner submission that
    # happens to reuse the same title/store as an already-approved banner
    # (e.g. a merchant repeatedly testing with the title "test") was
    # incorrectly treated as a stray duplicate of that old approved banner
    # and silently dropped from the admin list. The fix mirrors the same
    # 15-minute dedup window already used in merchant_app.verify_banner_payment()
    # for content-duplicate detection at creation time: a pending banner is
    # only suppressed as a duplicate if its signature matches an approved
    # banner's AND the two were created within that window of each other —
    # which is what a genuine double-tap/duplicate submission looks like.
    # A submission made minutes/hours/days later with a reused title is a
    # separate, legitimate banner and must still appear for approval.
    _DEDUP_WINDOW = timedelta(minutes=15)

    def _safe_parse_dt(val):
        """Robustly parse a created_at value that may be a native datetime
        or an ISO string (merchant_banners and promo_sliders both currently
        store ISO strings via .isoformat(), but this stays defensive against
        older/inconsistent data). Never raises; returns None on failure."""
        if val is None:
            return None
        if hasattr(val, "strftime"):
            return val
        s = str(val).strip()
        if not s:
            return None
        try:
            return datetime.fromisoformat(s.replace("Z", "")[:26])
        except Exception:
            pass
        for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%d %b %Y"):
            try:
                return datetime.strptime(s[:len(fmt)+2].strip(), fmt)
            except Exception:
                continue
        return None

    # signature -> list of approved created_at datetimes sharing that signature
    _approved_signatures = {}
    for s in db.promo_sliders.find({"$and": [{"source_banner_id": {"$exists": True, "$ne": ""}}, _scope(a, ("merchant_id",), ("merchant_phone",))]} if _dc.restricted(a) else {"source_banner_id": {"$exists": True, "$ne": ""}}).sort("created_at", -1):
        row = _enrich_and_build(s, "promo_sliders", override_status="approved")
        if row:
            result.append(row)
            _sig = (
                _identity_key(s),
                str(s.get("title", "")).strip().lower(),
                str(s.get("store_id", "")).strip(),
            )
            _approved_signatures.setdefault(_sig, []).append(_safe_parse_dt(s.get("created_at")))

    # ── 2. merchant_banners — ONLY pending/rejected/removed ──
    # Once approved, the SAME banner already exists in promo_sliders (loop #1 above).
    # Skip approved ones here, AND skip stray pending duplicates that share the
    # same merchant/title/store AND were created within the dedup window of an
    # already-approved banner ("duplicate" bug) — see _DEDUP_WINDOW note above.
    for b in db.merchant_banners.find(_scope(a, ("merchant_id",), ("merchant_phone",)) if _dc.restricted(a) else {}).sort("created_at", -1):
        _st = b.get("approval_status", b.get("status", "pending_approval"))
        if _st == "approved" and not b.get("deleted_by_admin"):
            continue
        _sig = (
            _identity_key(b),
            str(b.get("title", "")).strip().lower(),
            str(b.get("store_id", "")).strip(),
        )
        _approved_times = _approved_signatures.get(_sig)
        _is_stray_duplicate = False
        if _approved_times and not b.get("deleted_by_admin"):
            _pending_dt = _safe_parse_dt(b.get("created_at"))
            # Suppression requires BOTH created_at values to parse
            # successfully and fall within the dedup window. If either
            # can't be parsed, we cannot prove this is a duplicate, so the
            # pending banner is NOT suppressed (fails open, not closed).
            if _pending_dt is not None:
                for _approved_dt in _approved_times:
                    if _approved_dt is not None and abs(_pending_dt - _approved_dt) <= _DEDUP_WINDOW:
                        _is_stray_duplicate = True
                        break
        if _is_stray_duplicate:
            continue
        row = _enrich_and_build(b, "merchant_banners")
        if row:
            result.append(row)

    # Sort all combined by created_at desc
    result.sort(key=lambda x: x.get("created_at",""), reverse=True)
    return result




@router.post("/merchant-banners/cleanup-duplicates")
def cleanup_duplicate_merchant_banners(a=Depends(get_current_admin)):
    if _dc.scope(a):                                # a bulk operation across every country
        raise HTTPException(403, "Not permitted for a country-restricted user")
    """
    Hard-deletes duplicate banners — both plain merchant_banners duplicates AND
    the cross-collection case where one duplicate got approved (→ promo_sliders)
    while its sibling stayed stuck pending in merchant_banners forever.

    ROOT CAUSE FIXED: promo_sliders docs never stored merchant_id (only
    merchant_name/merchant_phone), so any merchant_id-based duplicate signature
    always compared "" against the real merchant_id on the stray pending twin —
    never matching. Now keyed on merchant_phone (reliably present on both
    sides) with merchant_id as fallback.
    """
    _check_perm(a, "Banners", "approve")

    def _identity_key(doc):
        phone = str(doc.get("merchant_phone", "") or "").strip()
        if phone:
            return phone
        return str(doc.get("merchant_id", "") or "").strip()

    def _rank(doc):
        st = doc.get("approval_status", doc.get("status", "pending_approval"))
        order = {"approved": 0, "paid": 1}.get(st, 2)
        created = doc.get("created_at")
        created_key = created.isoformat() if isinstance(created, datetime) else str(created or "")
        return (order, created_key)

    cleaned = 0
    cleaned_ids = []

    # ── PART 1: Deduplicate plain merchant_banners docs (both pending, e.g.
    # double-tap before either got approved) ──
    mb_groups = {}
    for b in db.merchant_banners.find({"deleted_by_admin": {"$ne": True}}):
        key = (_identity_key(b), str(b.get("title", "")).strip().lower(), str(b.get("store_id", "")).strip())
        mb_groups.setdefault(key, []).append(b)

    for key, docs in mb_groups.items():
        if len(docs) < 2 or not key[0] or not key[1]:
            continue
        docs_sorted = sorted(docs, key=_rank)
        keeper = docs_sorted[0]
        for dup in docs_sorted[1:]:
            dup_id_str = str(dup["_id"])
            db.merchant_banners.delete_one({"_id": dup["_id"]})
            db.promo_sliders.delete_many({"source_banner_id": dup_id_str})
            db.banner_orders.update_many(
                {"banner_id": dup_id_str},
                {"$set": {"banner_id": str(keeper["_id"]), "duplicate_cleanup_at": datetime.utcnow()}}
            )
            cleaned += 1
            cleaned_ids.append(dup_id_str)

    # ── PART 2: Cross-collection case — one twin got approved (now lives in
    # promo_sliders) while the OTHER twin is still sitting pending/rejected in
    # merchant_banners. This is the exact scenario from the admin dashboard
    # screenshot: one row "Merchant ✓ Approved", one row "Merchant Pending",
    # same title/store — the pending one is a dead duplicate and should go. ──
    approved_sig_map = {}
    for s in db.promo_sliders.find({"source_banner_id": {"$exists": True, "$ne": ""}}):
        key = (_identity_key(s), str(s.get("title", "")).strip().lower(), str(s.get("store_id", "")).strip())
        if key[0] and key[1]:
            approved_sig_map[key] = s

    for b in db.merchant_banners.find({"deleted_by_admin": {"$ne": True}}):
        _st = b.get("approval_status", b.get("status", "pending_approval"))
        if _st == "approved":
            continue  # already handled by PART 1 / already has its own promo_slider
        key = (_identity_key(b), str(b.get("title", "")).strip().lower(), str(b.get("store_id", "")).strip())
        if key in approved_sig_map:
            dup_id_str = str(b["_id"])
            db.merchant_banners.delete_one({"_id": b["_id"]})
            db.banner_orders.update_many(
                {"banner_id": dup_id_str},
                {"$set": {"duplicate_cleanup_at": datetime.utcnow(),
                          "note": "Superseded by an already-approved duplicate banner."}}
            )
            cleaned += 1
            cleaned_ids.append(dup_id_str)

    # ── PART 3: Deduplicate promo_sliders itself (two independent approvals
    # of content-duplicate merchant_banners docs) ──
    ps_groups = {}
    for s in db.promo_sliders.find({"source_banner_id": {"$exists": True, "$ne": ""}}):
        key = (_identity_key(s), str(s.get("title", "")).strip().lower(), str(s.get("store_id", "")).strip())
        ps_groups.setdefault(key, []).append(s)

    for key, docs in ps_groups.items():
        if len(docs) < 2 or not key[0] or not key[1]:
            continue
        docs_sorted = sorted(docs, key=_rank)
        for dup in docs_sorted[1:]:
            dup_id_str = str(dup["_id"])
            dup_src = dup.get("source_banner_id", "")
            db.promo_sliders.delete_one({"_id": dup["_id"]})
            if dup_src:
                try:
                    db.merchant_banners.delete_one({"_id": ObjectId(dup_src)})
                except Exception:
                    pass
            cleaned += 1
            cleaned_ids.append(dup_id_str)

    return {"ok": True, "cleaned": cleaned, "cleaned_ids": cleaned_ids,
            "message": f"Removed {cleaned} duplicate banner(s)." if cleaned else "No duplicates found."}


@router.put("/merchant-banners/{bid}/approve")
def approve_merchant_banner(bid: str, a=Depends(get_current_admin)):
    _check_perm(a, "Banners", "approve")
    _guard_banner(a, bid)
    """Approve a merchant banner — publishes it as a promo slider.
    IDEMPOTENT: If already approved, returns success without creating
    a duplicate promo_slider. One submitted banner = one banner record."""
    _req_id = str(uuid.uuid4())[:8]
    _t0 = datetime.utcnow().isoformat()
    b = db.merchant_banners.find_one({"_id": ObjectId(bid)})
    if not b: raise HTTPException(404, "Banner not found")
    _status_before = b.get("approval_status")
    print(f"[BANNER-TRACE][{_req_id}] APPROVE requested banner_id={bid} merchant_id={b.get('merchant_id')} "
          f"admin={a.get('mobile', a.get('username',''))} status_before={_status_before} at={_t0}")

    # ATOMIC CLAIM ON THE APPROVAL ITSELF: closes the same double-click race
    # window as the submission side — two admins (or one admin double-clicking)
    # hitting Approve on the same bid in the same instant could both read
    # approval_status="pending" before either write lands. This atomically
    # transitions pending -> approving so only ONE request proceeds past this
    # point; the loser sees the updated state and takes the idempotent path.
    _claim = db.merchant_banners.find_one_and_update(
        {"_id": ObjectId(bid), "approval_status": {"$nin": ["approved", "approving"]}},
        {"$set": {"approval_status": "approving"}},
    )
    if _claim is None:
        # Someone else is approving this right now, or it's already approved.
        # Briefly poll for the in-flight "approving" request to finish (mirrors
        # the submission-side pattern) so we return the FINAL state, not a
        # transient one, and never fall through to re-run approval logic
        # concurrently with the request that's already doing it.
        b = db.merchant_banners.find_one({"_id": ObjectId(bid)})
        for _ in range(20):
            if b.get("approval_status") != "approving":
                break
            _time.sleep(0.15)
            b = db.merchant_banners.find_one({"_id": ObjectId(bid)})
        print(f"[BANNER-TRACE][{_req_id}] APPROVE short-circuit — concurrent claim already in flight/done, "
              f"final status={b.get('approval_status')}")
        if b.get("approval_status") == "approved":
            return {"ok": True, "message": "Banner already approved.", "already_approved": True}
        # If it's neither approving nor approved after polling (e.g. the other
        # request failed), fall through and retry approval normally below.

    # IDEMPOTENCY GUARD: If already approved, return success.
    # This prevents duplicate promo_sliders from double-clicks, retries,
    # or concurrent requests — the #1 cause of the duplicate banner bug.
    if b.get("approval_status") == "approved":
        # Verify promo_slider exists; if missing (edge case), re-create it
        _existing = db.promo_sliders.find_one({"source_banner_id": bid})
        if _existing:
            # Even on the "already approved" fast path, sweep for sibling
            # duplicates (same content, different _id) that never got
            # cleaned up — this is what makes re-clicking Approve on an
            # already-approved banner also fix a stuck "pending twin".
            db.merchant_banners.delete_many({
                "merchant_id": str(b.get("merchant_id", "")),
                "title":       b.get("title", ""),
                "store_id":    str(b.get("store_id", "") or "").strip(),
                "from_date":   b.get("from_date", ""),
                "end_date":    b.get("end_date", ""),
                "_id":         {"$ne": ObjectId(bid)},
                "approval_status": {"$ne": "approved"},
            })
            return {"ok": True, "message": "Banner already approved.", "already_approved": True}
        # Fall through to re-create the promo_slider if it was deleted somehow

    db.merchant_banners.update_one({"_id": ObjectId(bid)}, {"$set": {"approval_status":"approved","approved_at":datetime.utcnow()}})
    # TASK 9 FIX: upsert into promo_sliders — never create duplicates
    # Enrich city/store_name from stores if missing on old records
    _approve_city       = str(b.get("city", "")       or "").strip()
    _approve_store_id   = str(b.get("store_id", "")   or "").strip()
    _approve_store_name = str(b.get("store_name", "") or "").strip()
    if not _approve_city or not _approve_store_name:
        _st_doc = None
        if _approve_store_id:
            try: _st_doc = db.stores.find_one({"_id": ObjectId(_approve_store_id)}, {"city":1,"store_name":1})
            except Exception: pass
        if not _st_doc:
            _st_doc = db.stores.find_one({"merchant_id": str(b.get("merchant_id",""))}, {"city":1,"store_name":1,"_id":1})
        if _st_doc:
            if not _approve_city:       _approve_city       = str(_st_doc.get("city","")       or "")
            if not _approve_store_name: _approve_store_name = str(_st_doc.get("store_name","") or "")
            if not _approve_store_id:   _approve_store_id   = str(_st_doc.get("_id","")        or "")
        # Persist back to merchant_banners too
        if _approve_city or _approve_store_name:
            db.merchant_banners.update_one({"_id": ObjectId(bid)},
                {"$set": {k: v for k, v in {"city": _approve_city, "store_name": _approve_store_name, "store_id": _approve_store_id}.items() if v}})
    # DEDUP GUARD: Multi-layered check to prevent duplicate promo_sliders.
    # Layer 1: Match by source_banner_id (same banner re-approved after toggle)
    # Layer 2: Match by (merchant_id, image_url, source) — content dedup
    # Layer 3: Match by (merchant_phone, title, store_id) — identity dedup
    _existing_dup = db.promo_sliders.find_one({"source_banner_id": bid})
    if not _existing_dup:
        _existing_dup = db.promo_sliders.find_one({
            "image_url": b.get("image_url",""),
            "merchant_id": str(b.get("merchant_id","")),
            "source": "merchant",
        })
    if not _existing_dup and b.get("merchant_phone"):
        _existing_dup = db.promo_sliders.find_one({
            "merchant_phone": str(b.get("merchant_phone","")),
            "title": b.get("title",""),
            "store_id": _approve_store_id,
            "source": "merchant",
        })
    # If we found an existing promo_slider, update IT (no new doc created).
    # Otherwise upsert by source_banner_id (creates new only if truly new).
    _match_query = {"_id": _existing_dup["_id"]} if _existing_dup else {"source_banner_id": bid}
    # Delete any OTHER stray duplicates that might exist before upserting
    if _existing_dup:
        db.promo_sliders.delete_many({
            "source_banner_id": {"$ne": bid},
            "merchant_id": str(b.get("merchant_id","")),
            "image_url": b.get("image_url",""),
            "source": "merchant",
            "_id": {"$ne": _existing_dup["_id"]},
        })
    _promo_set_fields = {
        "title":         b.get("title",""),
        "image_url":     b.get("image_url",""),
        "media_type":    b.get("media_type") or "image",
        "is_active":     True,
        "sort_order":    50,
        "source":        "merchant",
        "source_banner_id": bid,
        "merchant_id":   str(b.get("merchant_id","")),
        "merchant_name": b.get("merchant_name",""),
        "expires_at":    b.get("end_date",""),
        "from_date":     b.get("from_date",""),
        "end_date":      b.get("end_date",""),
        "duration_days": b.get("duration_days",""),
        "merchant_phone": b.get("merchant_phone",""),
        "city":          _approve_city,
        "store_id":      _approve_store_id,
        "store_name":    _approve_store_name,
        # CTA destination chosen by the merchant (older banners default to the store)
        "cta_type":      b.get("cta_type") or "store",
        "cta_id":        b.get("cta_id") or _approve_store_id,
        "updated_at":    datetime.utcnow().isoformat(),
    }
    # DB-LEVEL SAFETY NET (PERMANENT DUPLICATE-BANNER FIX): promo_sliders now
    # has a unique index on source_banner_id (see server.py _ensure_indexes).
    # Two concurrent "Approve" clicks racing past the _existing_dup check above
    # (both saw "no existing promo_slider yet") can no longer both succeed —
    # the loser's upsert-insert is rejected by the unique index, we catch that
    # and fall back to a plain update on the winner's now-existing document.
    try:
        db.promo_sliders.update_one(
            _match_query,
            {"$set": _promo_set_fields,
             "$setOnInsert": {"created_at": datetime.utcnow().isoformat()}},
            upsert=True
        )
    except DuplicateKeyError:
        db.promo_sliders.update_one({"source_banner_id": bid}, {"$set": _promo_set_fields})
    # PERMANENT FIX for "pending twin" duplicates: the old version of this
    # cleanup matched on a field called "order_id" — but merchant_banners
    # documents NEVER actually have that field set (only banner_orders docs
    # do). So `_order_id` was always "" and this delete_many never ran —
    # it was dead code. This is why sibling duplicates (two separate
    # merchant_banners docs for the same banner content, e.g. from a
    # double-tap submit) survived forever: one gets approved here, the
    # other(s) stay stuck as "pending" and both show up in the dashboard.
    #
    # Real fix: match by CONTENT (merchant + title + store + date range) —
    # this is origin-agnostic (catches duplicates regardless of which
    # order_id/order flow created them) and hard-deletes any sibling
    # merchant_banners docs that were never approved. Never touches other
    # already-approved records (those have their own promo_slider already).
    db.merchant_banners.delete_many({
        "merchant_id": str(b.get("merchant_id", "")),
        "title":       b.get("title", ""),
        "store_id":    _approve_store_id,
        "from_date":   b.get("from_date", ""),
        "end_date":    b.get("end_date", ""),
        "_id":         {"$ne": ObjectId(bid)},
        "approval_status": {"$ne": "approved"},
    })
    # DEFENSIVE: Delete any stray promo_sliders duplicates that might have
    # been created by race conditions before the idempotency guard was added
    _all_promo_for_bid = list(db.promo_sliders.find({"source_banner_id": bid}))
    if len(_all_promo_for_bid) > 1:
        # Keep the first one, delete the rest
        for _dup in _all_promo_for_bid[1:]:
            db.promo_sliders.delete_one({"_id": _dup["_id"]})
    print(f"[BANNER-TRACE][{_req_id}] APPROVE completed banner_id={bid} status_before={_status_before} status_after=approved at={datetime.utcnow().isoformat()}")
    return {"ok": True, "message": "Banner approved and published to app."}

@router.put("/merchant-banners/{bid}/reject")
def reject_merchant_banner(bid: str, body: dict = {}, a=Depends(get_current_admin)):
    _check_perm(a, "Banners", "approve")
    _guard_banner(a, bid)
    reason = body.get("reason","")
    db.merchant_banners.update_one({"_id": ObjectId(bid)}, {"$set": {
        "approval_status":"rejected",
        "rejection_reason": reason,
        "rejected_at": datetime.utcnow()
    }})
    # Remove from promo_sliders if it was previously approved
    db.promo_sliders.delete_many({"source_banner_id": bid})
    return {"ok": True, "message": "Banner rejected."}

@router.put("/merchant-banners/{bid}")
def update_merchant_banner(bid: str, data: dict, a=Depends(get_current_admin)):
    _check_perm(a, "Banners", "edit")
    _guard_banner(a, bid)
    """FIX 9: Admin edit merchant banner fields + status."""
    allowed = {"title", "image_url", "from_date", "end_date", "status", "duration_days"}
    update_data = {k: v for k, v in data.items() if k in allowed}
    if not update_data:
        raise HTTPException(status_code=400, detail="No valid fields to update")
    update_data["updated_at"] = datetime.utcnow().isoformat()
    result = db.merchant_banners.update_one(
        {"_id": ObjectId(bid)},
        {"$set": update_data}
    )
    if result.matched_count == 0:
        raise HTTPException(404, detail="Banner not found")
    # If banner is approved, sync image/title changes to the linked promo_slider
    # so the app shows the updated image immediately without re-approval.
    _slider_sync = {}
    if "image_url" in update_data:
        _slider_sync["image_url"] = update_data["image_url"]
    if "title" in update_data:
        _slider_sync["title"] = update_data["title"]
    if _slider_sync:
        _slider_sync["updated_at"] = datetime.utcnow().isoformat()
        db.promo_sliders.update_many(
            {"source_banner_id": bid},
            {"$set": _slider_sync}
        )
    return {"ok": True, "updated": update_data}


@router.delete("/merchant-banners/{bid}")
def delete_merchant_banner(bid: str, a=Depends(get_current_admin)):
    _check_perm(a, "Banners", "delete")
    _guard_banner(a, bid)
    """Soft-delete: marks banner as inactive + deleted_by_admin in BOTH collections.
    PERMANENT FIX: Searches merchant_banners first, then promo_sliders.
    Always syncs deleted_by_admin flag to both so Flutter shows 'Removed by Admin'."""
    try:
        oid = ObjectId(bid)
    except Exception:
        raise HTTPException(400, "Invalid banner id")

    ts = datetime.utcnow().isoformat()
    delete_set = {"is_active": False, "deleted_by_admin": True, "approval_status": "removed", "deleted_at": ts}

    b = db.merchant_banners.find_one({"_id": oid})
    if b:
        db.merchant_banners.update_one({"_id": oid}, {"$set": delete_set})
        # Sync promo_sliders linked record
        db.promo_sliders.update_many({"source_banner_id": bid}, {"$set": {
            "is_active": False, "deleted_by_admin": True, "deleted_at": ts
        }})
    else:
        # Banner might be a promo_slider id (admin-created banners or direct promo)
        ps = db.promo_sliders.find_one({"_id": oid})
        if not ps:
            raise HTTPException(404, "Banner not found")
        db.promo_sliders.update_one({"_id": oid}, {"$set": {
            "is_active": False, "deleted_by_admin": True, "deleted_at": ts
        }})
        # Sync back to merchant_banners if source exists
        src_bid = ps.get("source_banner_id", "")
        if src_bid:
            try:
                db.merchant_banners.update_one({"_id": ObjectId(src_bid)}, {"$set": delete_set})
            except Exception:
                pass

    return {"ok": True}


@router.delete("/merchant-banners/{bid}/hard")
def hard_delete_merchant_banner(bid: str, a=Depends(get_current_admin)):
    _check_perm(a, "Banners", "delete")
    _guard_banner(a, bid)
    """Permanently delete ONE specific banner record by id, plus its DIRECT
    linked counterpart only (merchant_banners doc <-> its own promo_slider via
    source_banner_id). Intentionally never matches by title/content — that
    would risk deleting an unrelated content-duplicate banner too. If stray
    duplicates keep appearing, fix them at the source with
    POST /merchant-banners/cleanup-duplicates (or the root-cause dedup
    signature in list_merchant_banners), not by making this delete broader."""
    try:
        oid = ObjectId(bid)
    except Exception:
        raise HTTPException(400, "Invalid banner id")

    b = db.merchant_banners.find_one({"_id": oid})
    if b:
        db.merchant_banners.delete_one({"_id": oid})
        # Only removes the promo_slider whose source_banner_id equals THIS
        # exact banner's id — never a content-based match.
        db.promo_sliders.delete_many({"source_banner_id": bid})
        return {"ok": True, "message": "Banner permanently deleted."}
    else:
        # Try promo_sliders directly:
        ps = db.promo_sliders.find_one({"_id": oid})
        if ps:
            src_bid = ps.get("source_banner_id", "")
            db.promo_sliders.delete_one({"_id": oid})
            # Only removes the ONE source merchant_banners doc this promo_slider
            # was created from — never any other content-duplicate.
            if src_bid:
                try:
                    db.merchant_banners.delete_one({"_id": ObjectId(src_bid)})
                except Exception:
                    pass
            return {"ok": True, "message": "Promo slider deleted."}
        raise HTTPException(404, "Banner not found")

@router.put("/merchant-banners/{bid}/toggle")
def toggle_merchant_banner(bid: str, a=Depends(get_current_admin)):
    _check_perm(a, "Banners", "edit")
    _guard_banner(a, bid)
    """Toggle is_active ON/OFF for a merchant banner.
    PERMANENT FIX: Searches merchant_banners first, then promo_sliders (approved banners live there).
    Always syncs both collections to stay in agreement."""
    try:
        oid = ObjectId(bid)
    except Exception:
        raise HTTPException(400, "Invalid banner id")

    # 1. Try merchant_banners first (pending/rejected/not-yet-approved)
    b = db.merchant_banners.find_one({"_id": oid})
    found_in = "merchant_banners"

    # 2. Fall back to promo_sliders (approved banners live here)
    if not b:
        b = db.promo_sliders.find_one({"_id": oid})
        found_in = "promo_sliders"

    if not b:
        raise HTTPException(404, "Banner not found in any collection")

    new_active = not bool(b.get("is_active", True))
    ts = datetime.utcnow().isoformat()

    if found_in == "merchant_banners":
        update_fields = {"is_active": new_active, "toggled_at": ts}
        if new_active:
            update_fields["deleted_by_admin"] = False
            if b.get("approval_status") == "removed":
                update_fields["approval_status"] = "approved"
        db.merchant_banners.update_one({"_id": oid}, {"$set": update_fields})
        # Also sync the linked promo_slider (if it was approved)
        db.promo_sliders.update_many({"source_banner_id": bid}, {"$set": {"is_active": new_active, "toggled_at": ts}})
    else:
        # Found directly in promo_sliders — toggle it there
        db.promo_sliders.update_one({"_id": oid}, {"$set": {"is_active": new_active, "toggled_at": ts}})
        # Also sync back to merchant_banners if source_banner_id is present
        src_bid = b.get("source_banner_id", "")
        if src_bid:
            try:
                db.merchant_banners.update_one({"_id": ObjectId(src_bid)}, {"$set": {"is_active": new_active, "toggled_at": ts}})
            except Exception:
                pass

    return {"ok": True, "is_active": new_active, "found_in": found_in}


# ═══════════════════════════════════════════════════════════
# ADMIN — MERCHANT VOUCHER APPROVAL
# ═══════════════════════════════════════════════════════════


# ═══════════════════════════════════════════════════════════
# ADMIN — FULL INVOICE VIEW (store + banner + voucher)
# ═══════════════════════════════════════════════════════════

@router.get("/invoices/full")
def list_all_invoices(country: str = "", a=Depends(get_current_admin)):
    """All merchant invoices: stores, banners, and vouchers — TASK 10: no zero amounts."""
    _check_perm(a, "Payments", "view")
    _pc_want = _pcountry.parse_filter(country)
    _pcs = _pcountry.PaymentCountries()
    def _fmt(v):
        if not v: return ""
        if isinstance(v, datetime): return v.strftime("%d %b %Y")
        return str(v)[:10]
    def _fmtdt(v):
        if not v: return ""
        if isinstance(v, datetime): return v.strftime("%Y-%m-%dT%H:%M")
        return str(v)[:16]

    result = []
    seen_invoice_nos = set()   # FIX T1: dedup by invoice_no, not by ObjectId

    # 1. Primary: central invoices collection (most authoritative — always wins)
    for inv in db.invoices.find(_scope(a, ("merchant_id",), ("merchant_phone",)) if _dc.scope(a) else {}).sort("created_at", -1):
        ino = inv.get("invoice_no", str(inv["_id"])[:8].upper())
        if ino and ino in seen_invoice_nos: continue
        if ino: seen_invoice_nos.add(ino)
        fd = inv.get("from_date"); ed = inv.get("end_date")
        base = float(inv.get("base_price", inv.get("original_amount", 0)) or 0)
        gst  = float(inv.get("gst", inv.get("gst_amount", 0)) or 0)
        # BUG FIX (payment transaction amounts): this used to be
        # `float(inv.get("total", ...) or 0)` followed by
        # `if tot == 0 and base > 0: tot = base + gst`, which silently
        # overwrote a LEGITIMATE ₹0 total (a fully-discounted/100%-off
        # transaction) back up to base+gst — making a free transaction
        # display as if no discount had been applied at all. `.get()`'s
        # default only fires when the key is truly ABSENT, never when it's
        # present-but-zero, so a real stored 0 is now trusted as-is; only a
        # genuinely missing field falls back to `inv.get("amount", 0)`.
        tot  = float(inv.get("total", inv.get("amount", 0)))
        result.append({
            "invoice_no":      inv.get("invoice_no",""),
            "merchant_name":   inv.get("merchant_name",""),
            "merchant_phone":  inv.get("merchant_phone",""),
            "type":            inv.get("type","store"),
            "item_label":      inv.get("item_label") or f"Store – {inv.get('plan','')}",
            "store_name":      inv.get("store_name",""),
            "base_price":      base,
            "original_amount": float(inv.get("original_amount", base)),
            "discount_code":   inv.get("discount_code",""),
            "discount_amount": float(inv.get("discount_amount",0) or 0),
            # Same fix as `tot` above — `or base` was collapsing a real,
            # correctly-stored ₹0 final_amount (100%/full discount) back to
            # the undiscounted base price. Only a MISSING key falls back to
            # `base` now; a stored 0 stays 0.
            "final_amount":    float(inv.get("final_amount", base)),
            "gst":             gst,
            "total":           tot,
            "plan":            inv.get("plan",""),
            "from_date":       _fmt(fd),
            "end_date":        _fmt(ed),
            "created_at":      _fmtdt(inv.get("created_at")),
            "_status":         "paid",
            "payment_method":  inv.get("payment_method", ""),
            "points_redeemed": int(inv.get("points_redeemed") or 0),
            **_pcs.fields(inv, [inv.get("merchant_id"), inv.get("account_id")], [inv.get("merchant_phone")]),
        })

    # 2. Paid banners not already in invoices collection
    for b in db.merchant_banners.find({"$and": [{"payment_status":"paid"}, _scope(a, ("merchant_id",), ("merchant_phone",))]} if _dc.scope(a) else {"payment_status":"paid"}).sort("created_at",-1):
        ino = b.get("invoice_no", str(b["_id"])[:8].upper())
        if ino and ino in seen_invoice_nos: continue   # FIX T1: skip if invoice already in set
        if ino: seen_invoice_nos.add(ino)
        base = float(b.get("base_price",0) or 0)
        gst  = float(b.get("gst_amount", b.get("gst",0)) or 0)
        # Same zero-collapse fix as the invoices block above — trust a
        # stored ₹0 total/final_amount (fully-discounted banner) instead of
        # forcing it back up to base+gst.
        tot  = float(b.get("total",0))
        result.append({
            "invoice_no":      ino,
            "merchant_name":   b.get("merchant_name",""),
            "merchant_phone":  b.get("merchant_phone",""),
            "type":            "banner",
            "item_label":      f"Banner – {b.get('duration_days', b.get('duration',30))} Days",
            "store_name":      b.get("title",""),
            "base_price":      base,
            "original_amount": float(b.get("original_amount", base)),
            "discount_code":   b.get("discount_code",""),
            "discount_amount": float(b.get("discount_amount",0) or 0),
            "final_amount":    float(b.get("final_amount", base)),
            "gst":             gst,
            "total":           tot,
            "plan":            f"{b.get('from_date','')} → {b.get('end_date','')}",
            "from_date":       _fmt(b.get("from_date")),
            "end_date":        _fmt(b.get("end_date")),
            "created_at":      _fmtdt(b.get("created_at")),
            "_status":         "paid",
            **_pcs.fields(b, [b.get("merchant_id")], [b.get("merchant_phone")]),
        })

    result = [r for r in result if _pcountry.keep(r, _pc_want)]
    result.sort(key=lambda x: x.get("created_at",""), reverse=True)
    return result

@router.get("/payments/country-report")
def payments_country_report(a=Depends(get_current_admin)):
    """READ-ONLY report of historical payment records whose country / currency is not stored or cannot be told (nothing is changed).
    Counts only - no names, phones or ids."""
    _check_perm(a, "Payments", "view")
    pcs = _pcountry.PaymentCountries()
    sources = (
        ("invoices", db.invoices, ("merchant_id", "account_id"), ("merchant_phone",)),
        ("subscriptions", db.subscriptions, ("merchant_id",), ("merchant_phone",)),
        ("merchant_banners_paid", db.merchant_banners, ("merchant_id",), ("merchant_phone",)),
    )
    out, total = {}, 0
    for name, col, idf, phf in sources:
        q = {"payment_status": "paid"} if name == "merchant_banners_paid" else {}
        sc = _scope(a, idf, phf) if _dc.scope(a) else {}
        if sc:
            q = {"$and": [q, sc]} if q else sc
        stat = {"records": 0, "country_from_record": 0, "country_from_owner": 0, "country_unresolved": 0,
                "currency_recorded": 0, "currency_legacy_default_inr": 0, "currency_not_recorded": 0}
        for r in col.find(q):
            f = pcs.fields(r, [r.get(k) for k in idf], [r.get(k) for k in phf])
            stat["records"] += 1
            stat["country_from_record" if f["country_source"] == "record" else
                 "country_unresolved" if f["country_source"] == "unresolved" else "country_from_owner"] += 1
            stat["currency_" + f["currency_source"]] += 1
        out[name] = stat
        total += stat["records"]
    return {"total_records": total, "collections": out, "read_only": True,
            "note": "No record was modified. Records without a stored country take their country from the paying account."}


@router.get("/banner-pricing")
def get_banner_pricing(a=Depends(get_current_admin)):
    doc = db.pricing.find_one({}) or {}
    gst = float(doc.get("gst_percent", 18))
    return {
        # Per-day pricing (Issue 4)
        "banner_price_per_day":  float(doc.get("banner_price_per_day",  15)),
        "product_price_per_day": float(doc.get("product_price_per_day", doc.get("voucher_price_per_day", 10))),
        "gst_percent": gst,
        # Legacy fields kept for backward compat
        "banner_price_7":   doc.get("banner_price_7",  149),
        "banner_price_14":  doc.get("banner_price_14", 249),
        "banner_price_30":  doc.get("banner_price_30", 399),
        "voucher_price_30": doc.get("voucher_price_30",199),
        "voucher_price_60": doc.get("voucher_price_60",349),
        "voucher_price_90": doc.get("voucher_price_90",499),
    }

@router.put("/banner-pricing")
def update_banner_pricing(data: dict, a=Depends(get_current_admin)):
    _check_perm(a, "Settings", "edit")
    fields = ["banner_price_per_day","product_price_per_day",
              "banner_price_7","banner_price_14","banner_price_30",
              "voucher_price_30","voucher_price_60","voucher_price_90"]
    try:
        upd = {f: float(data[f]) for f in fields if f in data}
    except (TypeError, ValueError):
        raise HTTPException(400, "Prices must be numbers")
    if any(v < 0 for v in upd.values()):
        raise HTTPException(400, "Prices cannot be negative")
    doc = db.pricing.find_one({})
    if doc: db.pricing.update_one({"_id":doc["_id"]},{"$set":upd})
    else: db.pricing.insert_one(upd)
    return {"ok":True}


# ═══════════════════════════════════════════════════════════════
# REVIEWS MANAGEMENT
# ═══════════════════════════════════════════════════════════════

@router.get("/reviews")
def list_reviews(
    store_id: str = None,
    skip: int = 0,
    limit: int = 50,
    a=Depends(get_current_admin)
):
    """List all user reviews. Optionally filter by store_id."""
    query = {}
    if store_id:
        query["store_id"] = store_id
    _ok = _ids_in_country(a, "store")
    if _ok is not None:
        query = {"$and": [query, {"store_id": {"$in": sorted(_ok)}}]}
    reviews = list(
        db.reviews.find(query)
        .sort("created_at", -1)
        .skip(skip)
        .limit(limit)
    )
    total = db.reviews.count_documents(query)
    result = []
    for r in reviews:
        # Enrich with store name
        store_name = ""
        try:
            s = db.stores.find_one({"_id": ObjectId(r["store_id"])}, {"store_name": 1})
            store_name = s.get("store_name", "") if s else ""
        except Exception:
            pass
        result.append({
            "_id":        str(r["_id"]),
            "store_id":   r.get("store_id", ""),
            "store_name": store_name,
            "user_id":    r.get("user_id") or "",
            "user_name":  r.get("user_name", "Anonymous"),
            "rating":     float(r.get("rating", 0)),
            "text":       r.get("text", ""),
            "created_at": str(r.get("created_at", "")),
            "updated_at": str(r.get("updated_at", "")),
        })
    return {"reviews": result, "total": total}


@router.delete("/reviews/{review_id}")
def delete_review(review_id: str, a=Depends(get_current_admin)):
    """Admin deletes an inappropriate review."""
    _guard_review(a, "reviews", review_id, "store")
    try:
        res = db.reviews.delete_one({"_id": ObjectId(review_id)})
    except Exception:
        raise HTTPException(400, "Invalid review_id")
    if res.deleted_count == 0:
        raise HTTPException(404, "Review not found")
    return {"ok": True, "message": "Review deleted"}


@router.get("/reviews/stats")
def review_stats(a=Depends(get_current_admin)):
    """Return review counts grouped by store."""
    _ok = _ids_in_country(a, "store")
    pipeline = ([{"$match": {"store_id": {"$in": sorted(_ok)}}}] if _ok is not None else []) + [
        {"$group": {"_id": "$store_id", "count": {"$sum": 1}, "avg": {"$avg": "$rating"}}},
        {"$sort": {"count": -1}},
        {"$limit": 50},
    ]
    rows = list(db.reviews.aggregate(pipeline))
    result = []
    for row in rows:
        store_name = ""
        try:
            s = db.stores.find_one({"_id": ObjectId(row["_id"])}, {"store_name": 1})
            store_name = s.get("store_name", "") if s else ""
        except Exception:
            pass
        result.append({
            "store_id":   row["_id"],
            "store_name": store_name,
            "count":      row["count"],
            "avg_rating": round(float(row["avg"]), 1),
        })
    return {"stats": result}


# ════════════════════════════════════════════════════════
# CITIES MANAGEMENT
# ════════════════════════════════════════════════════════

@router.post("/cities/assign-country")
def admin_assign_city_country(body: dict, a=Depends(get_current_admin)):
    """One explicit, admin-triggered step: give `country` to every city that has none yet (the cities that existed before cities
    carried a country). Cities that already have a country are never changed. Returns how many were updated."""
    _check_perm(a, "Cities", "edit")
    from services import cities as _city
    iso = _city.normalize_country((body or {}).get("country"))
    if not iso:
        raise HTTPException(400, "A supported country is required")
    _no_country = {"$or": [{"country": {"$exists": False}}, {"country": ""}, {"country": None}]}
    if (body or {}).get("preview") in (True, "true", 1, "1"):
        # Preview only: which cities WOULD be assigned. Nothing is written.
        would = [{"id": str(c["_id"]), "name": c.get("name", "")} for c in db.cities.find(_no_country)]
        return {"ok": True, "preview": True, "country": iso, "would_update": len(would), "cities": would}
    res = db.cities.update_many(_no_country, {"$set": {"country": iso}})
    return {"ok": True, "country": iso, "updated": res.modified_count}




@router.post("/cities/seed")
def admin_seed_cities(a=Depends(get_current_admin)):
    _check_perm(a, "Cities", "add")
    """Auto-populate default cities with placeholder images. Skips existing cities."""
    DEFAULT_CITIES = [
        {"name": "Ballari",   "sort_order": 1, "image_url": ""},
        {"name": "Bengaluru", "sort_order": 2, "image_url": ""},
        {"name": "Hyderabad", "sort_order": 3, "image_url": ""},
        {"name": "Hubli",     "sort_order": 4, "image_url": ""},
        {"name": "Dharwad",   "sort_order": 5, "image_url": ""},
        {"name": "Mysuru",    "sort_order": 6, "image_url": ""},
    ]
    added = []
    skipped = []
    for city in DEFAULT_CITIES:
        existing = db.cities.find_one({"name": {"$regex": f"^{city['name']}$", "$options": "i"}})
        if existing:
            skipped.append(city["name"])
            continue
        doc = {
            "name":       city["name"],
            "image_url":  city["image_url"],
            "sort_order": city["sort_order"],
            "active":     True,
            "status":     "active",
            "created_at": datetime.utcnow().isoformat(),
        }
        db.cities.insert_one(doc)
        added.append(city["name"])
    # Also migrate any existing cities that have 'active' but no 'status'
    db.cities.update_many(
        {"active": True,  "status": {"$exists": False}},
        {"$set": {"status": "active"}}
    )
    db.cities.update_many(
        {"active": False, "status": {"$exists": False}},
        {"$set": {"status": "inactive"}}
    )
    return {"ok": True, "added": added, "skipped": skipped}

# NOTE: list / create / update / delete / status / popular-order / import / verify of cities live in routers/admin_cities.py
# (registered before this router). Image upload, seed and assign-country stay here.

@router.post("/cities/{city_id}/upload-image")
async def admin_upload_city_image(city_id: str, file: UploadFile = File(...), a=Depends(get_current_admin)):
    _check_perm(a, "Cities", "edit")
    content = await file.read()
    mime = file.content_type or "image/jpeg"
    b64 = base64.b64encode(content).decode()
    data_url = f"data:{mime};base64,{b64}"
    db.cities.update_one({"_id": ObjectId(city_id)}, {"$set": {"image_url": data_url}})
    return {"ok": True, "image_url": data_url}


# ════════════════════════════════════════════════════════
# DEFAULT IMAGES MANAGEMENT
# ════════════════════════════════════════════════════════

def _di_error(e):
    """Country-mapping refusals as HTTP errors: {"code", "message"} so the dashboard can show a clear message."""
    return HTTPException(status_code=e.status, detail={"code": e.code, "message": e.message})


@router.get("/default-images")
def admin_get_default_images(country: str = "", a=Depends(get_current_admin)):
    """Default images for the dashboard. `?country=` filters what is listed: omitted / all = everything (as before), an ISO code
    (e.g. SA) = images mapped to that country, global = images with no country (All countries). The URL arrays keep their original
    shape; `items` adds each image's countries, `no_service_variants` the country-specific Service Unavailable entries."""
    try:
        flt = _di.clean_filter(country)
    except _di.DefaultImageError as e:
        raise _di_error(e)
    doc = db.settings.find_one({"_type": "default_images"})
    items = _di.admin_items(doc or {}, flt)
    _yt_meta = _yt.meta_by_url([i["url"] for i in items.get("merchant_banner", [])])
    if _yt_meta:                                            # additive: only present when YouTube entries exist
        for i in items["merchant_banner"]:
            if i["url"] in _yt_meta:
                i["source"], i["video"] = "youtube", _yt_meta[i["url"]]
    extra = {"items": items, "filter": flt, "no_service_variants": _di.admin_variants(flt),
             "countries": _countries_mod.supported_countries()}

    if not doc:
        return {"store": [], "product": [], "offer": [], "city": [], "merchant_banner": [],
                "merchant_banner_explore_url": "",
                "no_service_url": "", "no_service_title": "", "no_service_message": "", **extra}
    return {
        "store":              [i["url"] for i in items["store"]],
        "product":            [i["url"] for i in items["product"]],
        "offer":              [i["url"] for i in items["offer"]],
        "city":               [i["url"] for i in items["city"]],
        "merchant_banner":    [i["url"] for i in items["merchant_banner"]],
        # The ONE default merchant-banner media marked "Explore <City>" (empty = none).
        "merchant_banner_explore_url": doc.get("merchant_banner_explore_url", "") or "",
        "no_service_url":     doc.get("no_service_url", ""),
        "no_service_title":   doc.get("no_service_title", ""),
        "no_service_message": doc.get("no_service_message", ""),
        **extra,
    }


@router.put("/default-images/urls")
def admin_update_default_image_urls(body: dict, a=Depends(get_current_admin)):
    _check_perm(a, "Settings", "edit")
    field  = body.get("type", "")
    url    = body.get("url", "")
    action = body.get("action", "add")
    if field not in ["store", "product", "offer", "city", "merchant_banner"]:
        raise HTTPException(400, "Invalid image type")
    try:
        countries = _di.clean_countries(body.get("countries"))      # validated BEFORE anything is stored; [] = All countries
    except _di.DefaultImageError as e:
        raise _di_error(e)
    if action == "add" and url and field == "merchant_banner" and _yt.is_youtube_url(url):
        # a YouTube link must go through the YouTube option (validated, channel-checked, recorded) - never in as a plain URL
        raise HTTPException(400, detail={"code": "use_youtube_option", "message": "Use the YouTube option to add a YouTube video."})
    if action == "add" and url:
        _di_add_url(field, url)
        if countries:
            _di.set_mapping(field, url, countries, str(a.get("_id", "")))
    elif action == "remove" and url:
        db.settings.update_one(
            {"_type": "default_images"},
            {"$pull": {field: url}}
        )
        _di.clear_mapping(field, url)
        if field == "merchant_banner":
            try:
                _yt.remove_record(url)      # YouTube entry: drop its details record (the YouTube video itself is never touched)
            except Exception:
                pass
        # Removing the media that carried the "Explore <City>" flag clears the flag too.
        if field == "merchant_banner":
            db.settings.update_one(
                {"_type": "default_images", "merchant_banner_explore_url": url},
                {"$unset": {"merchant_banner_explore_url": ""}}
            )
    return {"ok": True, "countries": countries if action == "add" else []}


def _di_add_url(field: str, url: str) -> None:
    """Appends one URL to a category array (same behaviour as before, including converting an old single-string value)."""
    existing_doc = db.settings.find_one({"_type": "default_images"}, {field: 1})
    existing_val = (existing_doc or {}).get(field, []) if existing_doc else []
    if isinstance(existing_val, str):
        db.settings.update_one({"_type": "default_images"},
                               {"$set": {field: [existing_val, url] if existing_val else [url]}}, upsert=True)
    else:
        db.settings.update_one({"_type": "default_images"}, {"$addToSet": {field: url}}, upsert=True)


@router.put("/default-images/countries")
def admin_set_default_image_countries(body: dict, a=Depends(get_current_admin)):
    """Edit the countries of ONE existing image: {type, url, countries}. [] = All countries. The image itself is never changed."""
    _check_perm(a, "Settings", "edit")
    try:
        return {"ok": True, **_di.update_image_countries(body.get("type"), body.get("url"), body.get("countries"), str(a.get("_id", "")))}
    except _di.DefaultImageError as e:
        raise _di_error(e)


@router.post("/default-images/no-service-variants")
def admin_create_no_service_variant(body: dict, a=Depends(get_current_admin)):
    """A country-specific Service Unavailable screen {url, title, message, countries (at least one)}. The existing single config
    stays the 'All countries' one."""
    _check_perm(a, "Settings", "edit")
    try:
        return {"ok": True, "variant": _di.create_variant(body, str(a.get("_id", "")))}
    except _di.DefaultImageError as e:
        raise _di_error(e)


@router.put("/default-images/no-service-variants/{variant_id}")
def admin_update_no_service_variant(variant_id: str, body: dict, a=Depends(get_current_admin)):
    _check_perm(a, "Settings", "edit")
    try:
        return {"ok": True, "variant": _di.update_variant(variant_id, body, str(a.get("_id", "")))}
    except _di.DefaultImageError as e:
        raise _di_error(e)


@router.delete("/default-images/no-service-variants/{variant_id}")
def admin_delete_no_service_variant(variant_id: str, a=Depends(get_current_admin)):
    _check_perm(a, "Settings", "edit")
    try:
        _di.delete_variant(variant_id)
    except _di.DefaultImageError as e:
        raise _di_error(e)
    return {"ok": True}


@router.put("/default-images/merchant-banner-explore")
def admin_set_merchant_banner_explore(body: dict, a=Depends(get_current_admin)):
    """Mark ONE default merchant-banner media as the "Explore <City>" slide (or clear it with
    url=""). Stored as a single value, so at most one media can ever carry the flag."""
    _check_perm(a, "Settings", "edit")
    url = (body.get("url") or "").strip()
    if not url:
        db.settings.update_one({"_type": "default_images"},
                               {"$unset": {"merchant_banner_explore_url": ""}})
        return {"ok": True, "merchant_banner_explore_url": ""}
    doc = db.settings.find_one({"_type": "default_images"}, {"merchant_banner": 1}) or {}
    existing = doc.get("merchant_banner", [])
    if isinstance(existing, str):
        existing = [existing]
    if url not in existing:
        raise HTTPException(400, "That media is not in the Default Merchant Banner list")
    db.settings.update_one({"_type": "default_images"},
                           {"$set": {"merchant_banner_explore_url": url}})
    return {"ok": True, "merchant_banner_explore_url": url}


@router.post("/default-images/no-service")
async def admin_save_no_service(
    no_service_file: UploadFile = File(None),
    no_service_url: str = Form(""),
    no_service_title: str = Form(""),
    no_service_message: str = Form(""),
    a=Depends(get_current_admin),
):
    _check_perm(a, "Settings", "edit")
    update = {
        "no_service_title":   no_service_title.strip(),
        "no_service_message": no_service_message.strip(),
    }
    if no_service_file and no_service_file.filename:
        import base64 as _b64mod
        content = await no_service_file.read()
        ct = no_service_file.content_type or "image/jpeg"
        b64_str = f"data:{ct};base64," + _b64mod.b64encode(content).decode()
        cdn_url = _cloudinary_upload(b64_str, folder="offro/settings")
        # Prefer CDN URL; fall back to base64 (works even without Cloudinary)
        update["no_service_url"] = cdn_url if cdn_url.startswith("http") else b64_str
    elif no_service_url.strip():
        update["no_service_url"] = no_service_url.strip()
    db.settings.update_one({"_type": "default_images"}, {"$set": update}, upsert=True)
    return {"ok": True}


@router.put("/default-images/no-service")
def admin_update_no_service_json(body: dict, a=Depends(get_current_admin)):
    _check_perm(a, "Settings", "edit")
    """JSON body version: { url, title, message }"""
    update = {}
    if body.get("url"):
        update["no_service_url"] = body["url"]
    if "title" in body:
        update["no_service_title"] = body.get("title", "")
    if "message" in body:
        update["no_service_message"] = body.get("message", "")
    if update:
        db.settings.update_one({"_type": "default_images"}, {"$set": update}, upsert=True)
    return {"ok": True}


@router.put("/default-images")
async def admin_update_default_images(
    store_file: UploadFile = File(None),
    product_file: UploadFile = File(None),
    offer_file: UploadFile = File(None),
    city_file: UploadFile = File(None),
    merchant_banner_file: UploadFile = File(None),
    countries: str = Form(""),
    a=Depends(get_current_admin),
):
    _check_perm(a, "Settings", "edit")
    """
    File-upload variant. Optional `countries` (comma separated ISO codes, validated before anything is uploaded) maps the uploaded
    image to those countries; empty = All countries (as before). All image types store as arrays ($addToSet) — uploads never replace,
    they always append. Uploads go to Cloudinary when configured; fall back to base64 otherwise.
    """
    try:
        clean_countries = _di.clean_countries(countries)
    except _di.DefaultImageError as e:
        raise _di_error(e)
    for field, f in [
        ("store", store_file),
        ("product", product_file),
        ("offer", offer_file),
        ("city", city_file),
        ("merchant_banner", merchant_banner_file),
    ]:
        if f and f.filename:
            content = await f.read()
            mime = f.content_type or "image/jpeg"
            is_video = mime == "video/mp4" or (f.filename or "").lower().endswith(".mp4")
            b64_str = "data:" + mime + ";base64," + base64.b64encode(content).decode()
            # Upload to Cloudinary: images via image endpoint, mp4 via video endpoint
            if is_video:
                cdn_url = _cloudinary_upload_video(b64_str, folder="offro/defaults/" + field)
            else:
                cdn_url = _cloudinary_upload(b64_str, folder="offro/defaults/" + field)
            final_url = cdn_url if (cdn_url and cdn_url.startswith("http")) else b64_str

            # Migrate legacy single-string field to array before $addToSet
            # (MongoDB throws 'Cannot apply $addToSet to non-array field' on string fields)
            existing_doc = db.settings.find_one({"_type": "default_images"}, {field: 1})
            existing_val = (existing_doc or {}).get(field, []) if existing_doc else []
            if isinstance(existing_val, str):
                # Convert old single-string value to array, append new URL
                new_list = [existing_val, final_url] if existing_val else [final_url]
                db.settings.update_one(
                    {"_type": "default_images"},
                    {"$set": {field: new_list}},
                    upsert=True,
                )
            else:
                # Field is already an array (or missing) — safe to $addToSet
                db.settings.update_one(
                    {"_type": "default_images"},
                    {"$addToSet": {field: final_url}},
                    upsert=True,
                )
            if clean_countries:
                _di.set_mapping(field, final_url, clean_countries, str(a.get("_id", "")))
    return {"ok": True, "countries": clean_countries}


# ══════════════════════════════════════════════════════════════════
# ADMIN BANNERS  (admin-created, shown on app home screen)
# ══════════════════════════════════════════════════════════════════

@router.get("/banners")
def list_admin_banners(a=Depends(get_current_admin)):
    """Admin-created banners — stored in admin_banners (separate from promo_sliders = merchant banners)."""
    banners = []
    from services import banner_countries as _bc
    for b in db.admin_banners.find().sort("sort_order", 1):
        if not _bc.visible_to_admin(a, b):          # country-restricted users only see banners targeted to their own country
            continue
        created = b.get("created_at", "")
        created_str = created.strftime("%d %b %Y %H:%M") if isinstance(created, datetime) else str(created)[:16]
        banners.append({
            "id":         str(b["_id"]),
            "image_url":  b.get("image_url", ""),
            "title":      b.get("title", ""),
            "subtitle":   b.get("subtitle", ""),
            "link_url":   b.get("link_url", ""),
            "sort":       b.get("sort_order", 0),
            "is_pinned":  b.get("is_pinned", False),
            "is_active":  b.get("is_active", True),
            "countries":  _bc.of(b),               # [] = all countries (every banner made before country targeting)
            "created_at": created_str,
        })
    return banners


@router.post("/banners")
def create_admin_banner(data: dict, a=Depends(get_current_admin)):
    _check_perm(a, "Banners", "add")
    """Creates an admin banner in the admin_banners collection."""
    from services import banner_countries as _bc
    _countries_sel = _bc.for_admin(a, data.get("countries"))
    doc = {
        "image_url":  data.get("image_url", ""),
        "title":      data.get("title", ""),
        "subtitle":   data.get("subtitle", ""),
        "link_url":   data.get("link_url", ""),
        "sort_order": int(data.get("sort_order", data.get("sort", 0))),
        "is_pinned":  bool(data.get("is_pinned", False)),
        "is_active":  bool(data.get("is_active", True)),
        "source":     "admin",
        "countries":  _countries_sel,
        "created_at": datetime.utcnow(),
    }
    res = db.admin_banners.insert_one(doc)
    return {"ok": True, "id": str(res.inserted_id)}


@router.put("/banners/{bid}")
def update_admin_banner(bid: str, data: dict, a=Depends(get_current_admin)):
    _check_perm(a, "Banners", "edit")
    from bson import ObjectId
    from services import banner_countries as _bc
    update = {}
    if _dc.scope(a) or "countries" in data:
        try:
            _cur = db.admin_banners.find_one({"_id": ObjectId(bid)})
        except Exception:
            raise HTTPException(400, "Invalid banner ID")
        if _cur is None and _dc.scope(a):
            raise HTTPException(404, "Not found")
        _bc.require_visible(a, _cur)
    if "countries" in data:
        update["countries"] = _bc.for_admin(a, data.get("countries"))
    for f in ["image_url", "title", "subtitle", "link_url", "is_pinned", "is_active"]:
        if f in data:
            update[f] = data[f]
    if "sort_order" in data:
        update["sort_order"] = int(data["sort_order"])
    elif "sort" in data:
        update["sort_order"] = int(data["sort"])
    try:
        db.admin_banners.update_one({"_id": ObjectId(bid)}, {"$set": update})
    except Exception:
        raise HTTPException(400, "Invalid banner ID")
    return {"ok": True}


@router.delete("/banners/{bid}")
def delete_admin_banner(bid: str, a=Depends(get_current_admin)):
    _check_perm(a, "Banners", "delete")
    from bson import ObjectId
    from services import banner_countries as _bc
    if _dc.scope(a):
        try:
            _bc.require_visible(a, db.admin_banners.find_one({"_id": ObjectId(bid)}))
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(400, "Invalid banner ID")
    try:
        db.admin_banners.delete_one({"_id": ObjectId(bid)})
    except Exception:
        raise HTTPException(400, "Invalid banner ID")
    return {"ok": True}


# ══════════════════════════════════════════════════════════════════
# ADMIN PRODUCT REVIEWS
# ══════════════════════════════════════════════════════════════════

@router.patch("/product-reviews/{review_id}/visibility")
def set_product_review_visibility(review_id: str, body: dict, a=Depends(get_current_admin)):
    _check_perm(a, "Reports", "edit")
    """Toggle a product review's visibility in the app."""
    _guard_review(a, "product_reviews", review_id, "product")
    try:
        visible = bool(body.get("visible", True))
        result = db.product_reviews.update_one(
            {"_id": ObjectId(review_id)},
            {"$set": {"visible": visible, "updated_at": datetime.utcnow()}}
        )
        if result.matched_count == 0:
            raise HTTPException(404, "Product review not found")
        return {"ok": True, "visible": visible}
    except Exception as e:
        raise HTTPException(400, str(e))

@router.delete("/product-reviews/{review_id}")
def delete_product_review(review_id: str, a=Depends(get_current_admin)):
    _check_perm(a, "Reports", "delete")
    """Admin: delete a product review by ID."""
    _guard_review(a, "product_reviews", review_id, "product")
    try:
        db.product_reviews.delete_one({"_id": ObjectId(review_id)})
    except Exception:
        raise HTTPException(400, "Invalid review ID")
    return {"ok": True}


# ===================== INFLUENCER REVIEWS (Item 4) =====================
# Same shape as list_product_reviews above — resolves the referenced
# entity's name so the dashboard doesn't show a raw ObjectId, and follows
# the same visibility/delete moderation pattern. Uses the "Influencers"
# permission module (not "Reports") for consistency with every other
# influencer admin endpoint in this file.

@router.get("/influencer-reviews")
def list_influencer_reviews(a=Depends(get_current_admin)):
    """Admin: list all influencer reviews across all influencers."""
    reviews = list(db.influencer_reviews.find().sort("created_at", -1))
    _ok = _ids_in_country(a, "influencer")
    if _ok is not None:
        reviews = [r for r in reviews if str(r.get("influencer_id") or "") in _ok]

    iids = {r.get("influencer_id") for r in reviews if r.get("influencer_id")}
    ioids = []
    for iid in iids:
        try:
            ioids.append(ObjectId(iid))
        except Exception:
            pass
    influencer_names = {}
    if ioids:
        for inf in db.influencers.find({"_id": {"$in": ioids}}, {"name": 1}):
            influencer_names[str(inf["_id"])] = inf.get("name", "")

    from routers.public import _normalize_iso_utc
    for r in reviews:
        r["_id"] = str(r["_id"])
        r["influencer_name"] = influencer_names.get(r.get("influencer_id", ""), "")
        # Match the field names admin_dashboard.html's _renderInfluencerReviews
        # already expects (date display, not a raw ISO string). Normalized to
        # an explicit-UTC timestamp (Round 4 — Bug 2 fix) so the dashboard's
        # _toIST() converts it correctly regardless of whether this record
        # predates the fix.
        r["date"] = _normalize_iso_utc(r.get("created_at", ""))
        r["text"] = r.get("text", "")
        r["user_name"] = r.get("user_name", "")
    return reviews

@router.delete("/influencer-reviews/{review_id}")
def delete_influencer_review(review_id: str, a=Depends(get_current_admin)):
    """Admin: delete an influencer review, then recompute that influencer's
    rating/review_count from whatever reviews remain.

    FIX (item 3): this used to delete the review document only — the
    influencer's rating/review_count were left exactly as they were
    computed at the time of the LAST submission, so a deleted review still
    counted toward the displayed aggregate everywhere (Flutter, admin list)
    even though it no longer existed. Now the aggregate is recomputed the
    same way submit_influencer_review computes it (simple average over
    db.influencer_reviews), including the case where the deleted review was
    the influencer's only one — that correctly resets rating/review_count
    to 0 rather than leaving a stale non-zero value with nothing behind it.
    """
    _check_perm(a, "Influencers", "delete")
    _guard_review(a, "influencer_reviews", review_id, "influencer")
    try:
        oid = ObjectId(review_id)
    except Exception:
        raise HTTPException(400, "Invalid review ID")

    review = db.influencer_reviews.find_one({"_id": oid})
    if not review:
        raise HTTPException(404, "Influencer review not found")
    influencer_id = review.get("influencer_id", "")

    db.influencer_reviews.delete_one({"_id": oid})

    # Recompute from whatever remains, then update the influencer doc — if
    # the influencer_id doesn't resolve to a real influencer anymore (e.g.
    # it was itself deleted), skip the aggregate update cleanly rather than
    # raising, since the review deletion itself already succeeded.
    try:
        inf_oid = ObjectId(influencer_id)
    except Exception:
        return {"ok": True}
    remaining = list(db.influencer_reviews.find({"influencer_id": influencer_id}, {"rating": 1}))
    new_rating = round(sum(r["rating"] for r in remaining) / len(remaining), 1) if remaining else 0
    db.influencers.update_one(
        {"_id": inf_oid},
        {"$set": {"rating": new_rating, "review_count": len(remaining)}},
    )
    return {"ok": True, "rating": new_rating, "review_count": len(remaining)}
