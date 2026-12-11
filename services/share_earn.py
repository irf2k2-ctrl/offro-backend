"""services/share_earn.py - OffrO Share & Earn (Phase 1): referral rewards for existing customers who invite NEW customers.

What this module is
  An ADDITIONAL source of Reward Points. It never calls, wraps or changes the QR credit code in routers/users.py (`_credit_redemption`),
  never touches `scans` / `visit_pts` / `pool_points`, and never changes redemption, withdrawal or balance rules. The referrer's points are
  added to the SAME balance field the wallet already shows (`accounts.visit_points`) by its own atomic, idempotent credit
  (`_credit_referrer`), and a `point_transactions` row with source SHARE_AND_EARN is written next to it.

Agreed rules (all decided here on the backend; the app is never trusted for eligibility, points or counts)
  * ONE campaign, independent per-country settings (IN, JO, NP, PH, SA): enabled, points, max referrals, title, description, share
    message, share image, terms. Nothing is hard-coded; a country that is not configured is simply off.
  * The referrer is paid ONLY when a genuinely NEW customer registers AND completes mobile OTP (the first OTP-verified login). Sharing,
    installing and registering alone pay nothing.
  * One referrer per recipient (unique indexes on the recipient account and on the recipient's phone key). A phone number that ever had an
    account (also a deleted one) is never a new referred customer.
  * Attribution window: 30 days from the recipient's FIRST referral-link open (or, for a manually typed code, the time it is presented).
  * The applicable points / limit / enabled flag are LOCKED when the referral is attributed (`locked` on the referral record).
  * Same country only (referrer's country == recipient's phone country). Self-referral is refused.
  * Referrers must be ACTIVE, OTP-verified customer accounts (role "user"); blocked, deleted, delete-requested and merchant-only
    accounts are refused.
  * Per-referrer limit is enforced with one conditional atomic update on `referral_counters` (no read-then-write), and the whole credit is
    re-entrant: every step is idempotent, so a repeated or concurrent request can never pay twice.

Privacy: the referrer only ever sees COUNTS. Recipient phone numbers are stored as a hash plus a masked form for the admin report.
Secrets: nothing here reads or logs a token, OTP, key or full phone number.
"""
import base64
import hashlib
import logging
import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

from bson import ObjectId
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from database import db
from utils import countries as _countries

log = logging.getLogger("offro.share_earn")

SOURCE = "SHARE_AND_EARN"
WINDOW_DAYS = 30
CAMPAIGN_ID = "share_and_earn"

C_CAMPAIGN = "share_earn_campaign"
C_IMAGES = "share_earn_images"
C_CODES = "referral_codes"
C_SHARES = "referral_shares"
C_OPENS = "referral_opens"
C_CLAIMS = "referral_claims"
C_REFERRALS = "referrals"
C_COUNTERS = "referral_counters"

CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"      # no 0/O/1/I: codes are typed by hand on iPhone
CODE_LEN = 8
_CODE_RE = re.compile(r"^[A-Z0-9]{6,12}$")
CLAIM_LEASE_SECONDS = 60                                  # a claim reservation is a lease; only an EXPIRED lease can be taken over
STALE_CREDIT_SECONDS = 120                                # a "crediting" record older than this may be resumed

LIMITS = {"title": 80, "description": 300, "share_message": 1000, "terms": 10000}
MAX_POINTS, MAX_REFERRALS = 100000, 10000
IMAGE_MAX_CHARS = 2_000_000
_IMAGE_RE = re.compile(r"^data:(image/(?:png|jpeg|webp));base64,([A-Za-z0-9+/=\s]+)$")

DEFAULT_CONFIG = {"enabled": False, "points": 0, "max_referrals": 0, "title": "", "description": "", "share_message": "", "terms": ""}

_INDEXED = False


class ShareEarnError(Exception):
    def __init__(self, code: str, status: int = 400, message: str = ""):
        super().__init__(message or code)
        self.code, self.status, self.message = code, status, message or code


# ── indexes ─────────────────────────────────────────────────────────────────────────────────────────────────────
def ensure_indexes() -> None:
    db[C_CODES].create_index([("account_id", 1)], unique=True, name="referral_codes_account")
    db[C_CODES].create_index([("code", 1)], unique=True, name="referral_codes_code")
    db[C_SHARES].create_index([("account_id", 1), ("share_id", 1)], unique=True, name="referral_shares_unique")
    db[C_OPENS].create_index([("code", 1), ("visitor", 1)], unique=True, name="referral_opens_unique")
    db[C_CLAIMS].create_index([("claim_id", 1)], unique=True, name="referral_claims_id")
    db[C_CLAIMS].create_index([("claim_key", 1)], unique=True, sparse=True, name="referral_claims_key")
    # One referrer per recipient: the recipient can be attributed ONCE, by account and by phone.
    db[C_REFERRALS].create_index([("recipient_account_id", 1)], unique=True, name="referrals_recipient_account")
    db[C_REFERRALS].create_index([("recipient_phone_hash", 1)], unique=True, name="referrals_recipient_phone")
    db[C_REFERRALS].create_index([("referrer_id", 1), ("status", 1)], name="referrals_referrer_status")
    ensure_claim_index()
    # Duplicate-credit guard at database level: at most one SHARE_AND_EARN transaction per referral.
    db["point_transactions"].create_index([("referral_id", 1)], unique=True, sparse=True, name="point_tx_referral")


CLAIM_INDEX_NAME = "referrals_claim"


def preflight_claim_index() -> dict:
    """READ-ONLY report on the referrals collection before the unique claim index is built. Never modifies or deletes anything.
      legacy_without_claim_id : referral documents with no usable claim id (they are simply outside the partial index);
      duplicate_claim_ids     : claim ids that already have MORE THAN ONE referral (these would make the unique index impossible)."""
    legacy = db[C_REFERRALS].count_documents({"claim_id": {"$not": {"$type": "string"}}})
    dups = []
    for row in db[C_REFERRALS].aggregate([
        {"$match": {"claim_id": {"$type": "string"}}},
        {"$group": {"_id": "$claim_id", "count": {"$sum": 1}, "referral_ids": {"$push": "$_id"}}},
        {"$match": {"count": {"$gt": 1}}},
        {"$sort": {"_id": 1}},
    ]):
        dups.append({"claim_id": row["_id"], "count": row["count"], "referral_ids": [str(x) for x in row["referral_ids"]]})
    return {"legacy_without_claim_id": legacy, "duplicate_claim_ids": dups}


def ensure_claim_index() -> dict:
    """One claim -> one referral, enforced by the database (the last line of defence behind the reservation lease).
    PARTIAL unique index: it covers only documents whose claim_id is a string, so older documents without one can never collide with each
    other, while every real claim id stays unique. If duplicate claim ids already exist the index is NOT built (and nothing is changed):
    the duplicates are reported for you to review; the lease logic keeps protecting new registrations meanwhile, and the index is
    retried at the next start-up once the data is reviewed."""
    report = preflight_claim_index()
    report["index"] = "created"
    if report["duplicate_claim_ids"]:
        report["index"] = "skipped_duplicates"
        msg = "; ".join(f"claim {d['claim_id']} has {d['count']} referrals ({', '.join(d['referral_ids'])})" for d in report["duplicate_claim_ids"][:20])
        log.error("share_earn: unique claim index NOT created, duplicate claim ids found: %s", msg)
        print(f"⚠️  Share & Earn: unique claim index skipped; duplicate claim ids in referrals: {msg}")
        return report
    try:
        db[C_REFERRALS].create_index([("claim_id", 1)], unique=True, name=CLAIM_INDEX_NAME,
                                     partialFilterExpression={"claim_id": {"$type": "string"}})
    except Exception as e:                                                   # e.g. an index of that name with other options already exists
        report["index"] = "failed:" + type(e).__name__
        log.error("share_earn: claim index not created (%s)", type(e).__name__)
        print(f"⚠️  Share & Earn: claim index not created ({type(e).__name__})")
    if report["legacy_without_claim_id"]:
        print(f"ℹ️  Share & Earn: {report['legacy_without_claim_id']} referral record(s) have no claim_id (left untouched, outside the index)")
    return report


def ensure_indexes_safe() -> bool:
    global _INDEXED
    try:
        ensure_indexes()
        _INDEXED = True
        return True
    except Exception as e:
        log.error("share_earn index creation skipped (%s)", type(e).__name__)
        return False


def _idx() -> None:
    if not _INDEXED:
        ensure_indexes_safe()


# ── small helpers ───────────────────────────────────────────────────────────────────────────────────────────────
def _now() -> datetime:
    return datetime.utcnow()


def _iso(dt) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ") if hasattr(dt, "strftime") else (str(dt) if dt else "")


def normalize_code(value) -> str:
    c = re.sub(r"[\s-]+", "", str(value or "")).upper()
    return c if _CODE_RE.match(c) else ""


def account_country(account: dict) -> str:
    try:
        return str(_countries.resolve_account_country(account or {}).get("iso") or "")
    except Exception:
        return ""


def _digits(v) -> str:
    return "".join(ch for ch in str(v or "") if ch.isdigit())


def phone_key(account: dict, iso: str = "") -> str:
    """Representation-independent key of an account's number: country + last 10 digits (legacy and E.164 forms agree)."""
    digits = _digits((account or {}).get("phone_e164") or (account or {}).get("phone"))
    return f"{(iso or account_country(account) or 'XX').upper()}|{digits[-10:]}"


def phone_hash(account: dict, iso: str = "") -> str:
    return hashlib.sha256(("offro-ref|" + phone_key(account, iso)).encode("utf-8")).hexdigest()


def mask_phone(account_or_phone) -> str:
    raw = account_or_phone.get("phone_e164") or account_or_phone.get("phone") if isinstance(account_or_phone, dict) else account_or_phone
    d = _digits(raw)
    if len(d) < 6:
        return "******"
    return ("+" if str(raw or "").strip().startswith("+") else "") + d[:2] + "*" * (len(d) - 4) + d[-2:]


def first_name(account: dict) -> str:
    n = str((account or {}).get("name") or "").strip().split(" ")[0]
    return n[:30]


def _oid(v) -> Optional[ObjectId]:
    try:
        return ObjectId(str(v))
    except Exception:
        return None


def _parse_time(v, now: datetime) -> Optional[datetime]:
    """An optional client-reported 'link opened at' hint (epoch seconds or ISO text). Never later than now; None when unusable."""
    if v in (None, ""):
        return None
    try:
        if isinstance(v, (int, float)) or re.fullmatch(r"\d{9,13}(\.\d+)?", str(v).strip()):
            n = float(v)
            n = n / 1000.0 if n > 1e11 else n
            dt = datetime.utcfromtimestamp(n)
        else:
            s = str(v).strip().replace("Z", "+00:00")
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is not None:
                dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    except Exception:
        return None
    return min(dt, now)


# ── campaign configuration (per country) ────────────────────────────────────────────────────────────────────────
def supported() -> list:
    return sorted(_countries.supported_iso_codes())


def _norm_iso(iso) -> str:
    c = str(iso or "").strip().upper()
    if c not in _countries.supported_iso_codes():
        raise ShareEarnError("unknown_country", 404, "Unknown country")
    return c


def _campaign_doc() -> dict:
    return db[C_CAMPAIGN].find_one({"_id": CAMPAIGN_ID}) or {}


def get_config(iso: str) -> dict:
    iso = _norm_iso(iso)
    raw = (_campaign_doc().get("countries") or {}).get(iso) or {}
    cfg = dict(DEFAULT_CONFIG)
    for k in DEFAULT_CONFIG:
        if k in raw:
            cfg[k] = raw[k]
    cfg["country"] = iso
    cfg["has_image"] = bool(db[C_IMAGES].find_one({"_id": iso}, {"_id": 1}))
    cfg["image_version"] = int(raw.get("image_version") or 0)
    cfg["effective"] = is_effective(cfg)
    cfg["updated_at"] = _iso(raw.get("updated_at"))
    cfg["updated_by"] = str(raw.get("updated_by") or "")
    return cfg


def is_effective(cfg: dict) -> bool:
    return bool(cfg.get("enabled")) and int(cfg.get("points") or 0) > 0 and int(cfg.get("max_referrals") or 0) > 0


def _clean_int(v, name: str, hi: int) -> int:
    if isinstance(v, bool) or not isinstance(v, (int, float, str)):
        raise ShareEarnError("invalid_" + name, 422, f"{name} must be a whole number")
    try:
        n = int(str(v).strip()) if isinstance(v, str) else (int(v) if float(v) == int(v) else None)
    except Exception:
        n = None
    if n is None or n < 0 or n > hi:
        raise ShareEarnError("invalid_" + name, 422, f"{name} must be a whole number from 0 to {hi}")
    return n


def clean_config_update(body: dict) -> dict:
    """Validate a partial country update. Unknown keys are ignored; the share image is handled separately."""
    out = {}
    body = body or {}
    if "enabled" in body:
        if not isinstance(body["enabled"], bool):
            raise ShareEarnError("invalid_enabled", 422, "enabled must be true or false")
        out["enabled"] = body["enabled"]
    if "points" in body:
        out["points"] = _clean_int(body["points"], "points", MAX_POINTS)
    if "max_referrals" in body:
        out["max_referrals"] = _clean_int(body["max_referrals"], "max_referrals", MAX_REFERRALS)
    for k, n in LIMITS.items():
        if k in body:
            if not isinstance(body[k], str):
                raise ShareEarnError("invalid_" + k, 422, f"{k} must be text")
            v = body[k].strip()
            if len(v) > n:
                raise ShareEarnError("invalid_" + k, 422, f"{k} is longer than {n} characters")
            out[k] = v
    merged_enabled = out.get("enabled")
    if merged_enabled:
        pts = out.get("points")
        mx = out.get("max_referrals")
        # an explicit enable together with explicit zero values is refused; values already stored are checked by the caller
        if (pts is not None and pts <= 0) or (mx is not None and mx <= 0):
            raise ShareEarnError("invalid_enable", 422, "Points and maximum referrals must be above zero to enable a country")
    return out


def save_config(iso: str, body: dict, admin_ref: str = "") -> dict:
    iso = _norm_iso(iso)
    changes = clean_config_update(body)
    current = get_config(iso)
    after = dict(current, **changes)
    if after.get("enabled") and not (int(after.get("points") or 0) > 0 and int(after.get("max_referrals") or 0) > 0):
        raise ShareEarnError("invalid_enable", 422, "Points and maximum referrals must be above zero to enable a country")
    image = body.get("share_image", None) if isinstance(body, dict) else None
    image_changed = False
    if image is not None:
        image_changed = True
        if image == "":
            db[C_IMAGES].delete_one({"_id": iso})
        else:
            _store_image(iso, image)
    sets = {f"countries.{iso}.{k}": v for k, v in changes.items()}
    sets[f"countries.{iso}.updated_at"] = _now()
    sets[f"countries.{iso}.updated_by"] = str(admin_ref)[:80]
    if image_changed:
        sets[f"countries.{iso}.image_version"] = int(current.get("image_version") or 0) + 1
    db[C_CAMPAIGN].update_one({"_id": CAMPAIGN_ID}, {"$set": sets}, upsert=True)
    result = get_config(iso)
    result["changed"] = sorted(list(changes.keys()) + (["share_image"] if image_changed else []))
    return result


def _store_image(iso: str, data_url: str) -> None:
    if not isinstance(data_url, str) or len(data_url) > IMAGE_MAX_CHARS:
        raise ShareEarnError("invalid_image", 422, "The image is too large (max about 1.5 MB)")
    m = _IMAGE_RE.match(data_url.strip())
    if not m:
        raise ShareEarnError("invalid_image", 422, "The image must be a PNG, JPEG or WebP")
    try:
        raw = base64.b64decode(m.group(2), validate=False)
    except Exception:
        raise ShareEarnError("invalid_image", 422, "The image could not be read")
    if len(raw) < 100:
        raise ShareEarnError("invalid_image", 422, "The image could not be read")
    db[C_IMAGES].update_one({"_id": iso}, {"$set": {"content_type": m.group(1), "data_url": data_url.strip(), "updated_at": _now()}}, upsert=True)


def get_image(iso: str):
    """(bytes, content_type) of the campaign image for a country, or None."""
    iso = _norm_iso(iso)
    doc = db[C_IMAGES].find_one({"_id": iso})
    if not doc:
        return None
    m = _IMAGE_RE.match(str(doc.get("data_url") or ""))
    if not m:
        return None
    return base64.b64decode(m.group(2)), m.group(1)


# ── referral codes, shares, opens ───────────────────────────────────────────────────────────────────────────────
def ensure_code(account: dict) -> str:
    _idx()
    aid = str(account["_id"])
    doc = db[C_CODES].find_one({"account_id": aid})
    if doc:
        return doc["code"]
    for _ in range(8):
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LEN))
        try:
            db[C_CODES].insert_one({"account_id": aid, "code": code, "country": account_country(account), "created_at": _now()})
            return code
        except DuplicateKeyError:
            again = db[C_CODES].find_one({"account_id": aid})
            if again:
                return again["code"]
    raise ShareEarnError("code_unavailable", 503, "Could not create a referral code")


def referrer_of_code(code: str) -> Optional[dict]:
    code = normalize_code(code)
    if not code:
        return None
    row = db[C_CODES].find_one({"code": code})
    if not row:
        return None
    oid = _oid(row["account_id"])
    acct = db.accounts.find_one({"_id": oid}) if oid else None
    return {"code": code, "account_id": row["account_id"], "account": acct, "country": row.get("country") or ""} if acct else None


def credited_count(referrer_id: str) -> int:
    return db[C_REFERRALS].count_documents({"referrer_id": str(referrer_id), "status": "credited"})


def limit_reached(account: dict, cfg: dict) -> bool:
    return is_effective(cfg) and credited_count(account["_id"]) >= int(cfg["max_referrals"])


def record_share(account: dict, share_id: str) -> dict:
    """One successful share action (reported by the app after the system share sheet completed). Idempotent per share_id.
    Counts only; it never awards or authorises points."""
    _idx()
    iso = account_country(account)
    cfg = get_config(iso) if iso else dict(DEFAULT_CONFIG, effective=False)
    if not cfg.get("effective"):
        raise ShareEarnError("campaign_disabled", 403, "Share & Earn is not available")
    if limit_reached(account, cfg):
        raise ShareEarnError("reward_limit_reached", 409, "Reward limit reached")
    sid = re.sub(r"[^A-Za-z0-9_-]", "", str(share_id or ""))[:64]
    if len(sid) < 8:
        raise ShareEarnError("invalid_share_id", 422, "share_id is required")
    code = ensure_code(account)
    recorded = True
    try:
        db[C_SHARES].insert_one({"account_id": str(account["_id"]), "share_id": sid, "code": code, "country": iso, "created_at": _now()})
    except DuplicateKeyError:
        recorded = False
    return {"recorded": recorded, "shared": db[C_SHARES].count_documents({"account_id": str(account["_id"])})}


def record_open(code: str, ip: str = "", ua: str = "") -> bool:
    """A referral-link open on the landing page: an admin-only metric (distinct visitors by hash; no address or agent is stored)."""
    try:
        code = normalize_code(code)
        if not code or not db[C_CODES].find_one({"code": code}, {"_id": 1}):
            return False
        _idx()
        visitor = hashlib.sha256(f"offro-open|{code}|{ip}|{ua}".encode("utf-8")).hexdigest()[:32]
        db[C_OPENS].update_one({"code": code, "visitor": visitor}, {"$setOnInsert": {"first_at": _now()}, "$inc": {"count": 1}}, upsert=True)
        return True
    except Exception as e:
        log.warning("referral open not recorded (%s)", type(e).__name__)
        return False


# ── attribution (claim) ─────────────────────────────────────────────────────────────────────────────────────────
def _locked_config(referrer_country: str) -> dict:
    cfg = get_config(referrer_country) if referrer_country else dict(DEFAULT_CONFIG)
    return {"country": referrer_country, "enabled": bool(cfg.get("effective")), "points": int(cfg.get("points") or 0),
            "max_referrals": int(cfg.get("max_referrals") or 0)}


def create_claim(code: str, install_id: str = "", opened_at=None, now: Optional[datetime] = None) -> Optional[dict]:
    """Attribute a presented code. The 30-day window starts at the recipient's FIRST open (the earlier time wins; a repeated call with the
    same install_id returns the first claim unchanged) and the applicable configuration is locked here. None for an unknown code."""
    _idx()
    now = now or _now()
    ref = referrer_of_code(code)
    if not ref:
        return None
    install = re.sub(r"[^A-Za-z0-9_-]", "", str(install_id or ""))[:64]
    key = f"{ref['code']}|{install}" if len(install) >= 8 else None
    if key:
        existing = db[C_CLAIMS].find_one({"claim_key": key})
        if existing:
            return existing
    opened = _parse_time(opened_at, now) or now
    doc = {"claim_id": uuid.uuid4().hex, "code": ref["code"], "referrer_id": str(ref["account_id"]), "referrer_country": ref["country"],
           "opened_at": opened, "expires_at": opened + timedelta(days=WINDOW_DAYS), "locked": _locked_config(ref["country"]),
           "created_at": now, "used_by": None}
    if key:
        doc["claim_key"] = key
    try:
        db[C_CLAIMS].insert_one(doc)
    except DuplicateKeyError:
        return db[C_CLAIMS].find_one({"claim_key": key}) if key else None
    return doc


def _resolve_claim(code: str, claim_id: str, now: datetime) -> Optional[dict]:
    """The claim a registration presents (any state: whether it is still free is decided atomically by `_reserve_claim`)."""
    code = normalize_code(code)
    cid = re.sub(r"[^a-f0-9]", "", str(claim_id or "").lower())[:64]
    if cid:
        c = db[C_CLAIMS].find_one({"claim_id": cid})
        if c and (not code or c["code"] == code):
            return c
        if c is None and not code:
            return None
    return create_claim(code, now=now) if code else None


def _referral_for_claim(claim_id: str) -> Optional[dict]:
    return db[C_REFERRALS].find_one({"claim_id": claim_id}, {"recipient_account_id": 1})


def _reserve_claim(claim_id: str, account_id: str, now: datetime) -> Optional[str]:
    """Take a claim for ONE recipient with a LEASE. A single conditional update that matches only while the claim is free, or while a
    previous reservation's lease has EXPIRED (that registration crashed or was abandoned). A live reservation (lease in the future) can
    never be taken. Returns this reservation's token, or None when the claim is not available.

    Crash recovery: when an expired reservation is taken over, a referral that the crashed process managed to insert before dying is
    honoured (the claim is committed to that recipient) and the takeover is refused, so one claim still means one referral."""
    token = uuid.uuid4().hex
    before = db[C_CLAIMS].find_one_and_update(
        {"claim_id": claim_id, "$or": [{"used_by": None}, {"state": "reserved", "lease_expires_at": {"$lt": now}}]},
        {"$set": {"used_by": account_id, "state": "reserved", "reservation_token": token, "reserved_at": now,
                  "lease_expires_at": now + timedelta(seconds=CLAIM_LEASE_SECONDS)}})
    if before is None:
        return None
    if before.get("used_by") is not None:                                   # took over an abandoned reservation
        done = _referral_for_claim(claim_id)
        if done:
            _commit_claim(claim_id, token, done["recipient_account_id"])
            return None
    return token


def _hold_claim(claim_id: str, token: str, now: datetime) -> bool:
    """Confirm (and extend) our lease right before the referral is written. False = the reservation was lost; do nothing further."""
    return db[C_CLAIMS].update_one({"claim_id": claim_id, "reservation_token": token, "state": "reserved"},
                                   {"$set": {"lease_expires_at": now + timedelta(seconds=CLAIM_LEASE_SECONDS)}}).matched_count == 1


def _commit_claim(claim_id: str, token: str, recipient_id: str) -> None:
    """The claim now has its referral: mark it permanently used (only by the holder of this reservation)."""
    db[C_CLAIMS].update_one({"claim_id": claim_id, "reservation_token": token},
                            {"$set": {"state": "committed", "used_by": recipient_id}, "$unset": {"lease_expires_at": "", "reservation_token": ""}})


def _release_claim(claim_id: str, token: str) -> None:
    """Give the claim back when this registration ended WITHOUT a referral record. Only the holder of the reservation can release it."""
    try:
        db[C_CLAIMS].update_one({"claim_id": claim_id, "reservation_token": token, "state": "reserved"},
                                {"$set": {"used_by": None, "state": "free"}, "$unset": {"lease_expires_at": "", "reservation_token": ""}})
    except Exception as e:
        log.error("share_earn claim release failed (%s)", type(e).__name__)


# ── registration hook ───────────────────────────────────────────────────────────────────────────────────────────
def eligible_referrer(account: Optional[dict]) -> tuple:
    """(ok, reason): an ACTIVE, OTP-verified customer account. Blocked, deleted, delete-requested and merchant-only accounts are refused."""
    if not account:
        return False, "referrer_missing"
    if account.get("status", "active") != "active":
        return False, "referrer_not_active"
    roles = account.get("roles") or ["user"]
    if "user" not in roles:
        return False, "referrer_not_customer"
    if not account.get("last_login"):
        return False, "referrer_not_verified"          # last_login is only written by an OTP-proven login
    return True, ""


def on_register(account: dict, *, code="", claim_id="", previously_registered: bool = False, now: Optional[datetime] = None) -> dict:
    """Called right after an account is created (or re-created). Records the attribution; pays nothing. Never raises to the caller's flow
    for an ineligible referral: the registration itself is unaffected. Returns {'applied': bool, 'status': str}."""
    _idx()
    now = now or _now()
    if not normalize_code(code) and not str(claim_id or "").strip():
        return {"applied": False, "status": "none"}
    aid = str(account["_id"])
    if db[C_REFERRALS].find_one({"recipient_account_id": aid}, {"_id": 1}):
        return {"applied": False, "status": "already_attributed"}           # a retry, or a second referrer: the first attribution stands
    claim = _resolve_claim(code, claim_id, now)
    if not claim:
        return {"applied": False, "status": "invalid_code"}
    token = _reserve_claim(claim["claim_id"], aid, now)
    if not token:
        return {"applied": False, "status": "claim_used"}                   # another registration holds or already used this claim
    try:
        recipient_iso = account_country(account)
        referrer = db.accounts.find_one({"_id": _oid(claim["referrer_id"])}) if _oid(claim["referrer_id"]) else None
        status, reason = "pending", ""
        if previously_registered:
            status, reason = "rejected", "previously_registered"
        elif aid == str(claim["referrer_id"]) or (referrer and phone_hash(referrer) == phone_hash(account, recipient_iso)):
            status, reason = "rejected", "self_referral"
        elif claim["expires_at"] <= now:
            status, reason = "rejected", "attribution_expired"
        elif not recipient_iso or recipient_iso != claim["referrer_country"]:
            status, reason = "rejected", "country_mismatch"
        elif not (claim.get("locked") or {}).get("enabled"):
            status, reason = "rejected", "campaign_disabled"
        locked = claim.get("locked") or {}
        doc = {"_id": ObjectId(), "code": claim["code"], "referrer_id": claim["referrer_id"], "referrer_country": claim["referrer_country"],
               "recipient_account_id": aid, "recipient_phone_hash": phone_hash(account, recipient_iso),
               "recipient_phone_masked": mask_phone(account), "recipient_country": recipient_iso, "claim_id": claim["claim_id"],
               "opened_at": claim["opened_at"], "attributed_at": now, "expires_at": claim["expires_at"], "locked": locked,
               "status": status, "reason": reason, "points": int(locked.get("points") or 0), "created_at": now, "credited_at": None}
        if not _hold_claim(claim["claim_id"], token, now):                  # lease lost (we were too slow): never write without it
            return {"applied": False, "status": "claim_used"}
        db[C_REFERRALS].insert_one(doc)
    except DuplicateKeyError:
        # Either this recipient is already attributed, or this claim already has its referral (unique indexes on both).
        if db[C_REFERRALS].find_one({"recipient_account_id": aid}, {"_id": 1}):
            _release_claim(claim["claim_id"], token)                        # no referral for THIS claim: give it back
            return {"applied": False, "status": "already_attributed"}       # one referrer per recipient: the first attribution stands
        done = _referral_for_claim(claim["claim_id"])
        if done:
            _commit_claim(claim["claim_id"], token, done["recipient_account_id"])
        else:
            _release_claim(claim["claim_id"], token)
        return {"applied": False, "status": "claim_used"}
    except Exception:
        _release_claim(claim["claim_id"], token)
        raise
    try:
        _commit_claim(claim["claim_id"], token, aid)
    except Exception as e:                                                  # the referral exists; a later takeover will commit it
        log.error("share_earn claim commit deferred (%s)", type(e).__name__)
    return {"applied": status == "pending", "status": status}


# ── the credit (separate from the QR credit) ────────────────────────────────────────────────────────────────────
def _credit_referrer(referrer: dict, points: int, referral_id: str) -> None:
    """Add Share & Earn points to the referrer's existing balance. ONE atomic write that adds the points AND records the referral id in
    `referral_credits`, and it only matches while that id is absent: repeating it credits once. Independent of `_credit_redemption`."""
    db.accounts.update_one({"_id": referrer["_id"], "referral_credits": {"$ne": referral_id}},
                           {"$inc": {"visit_points": points}, "$addToSet": {"referral_credits": referral_id}})
    # keep the legacy mirror in step, exactly like the QR credit does for accounts that still have a legacy row (no new row is created)
    phone = referrer.get("phone")
    if phone:
        db.users.update_one({"phone": phone, "referral_credits": {"$ne": referral_id}},
                            {"$inc": {"visit_points": points}, "$addToSet": {"referral_credits": referral_id}})
    db["point_transactions"].update_one(
        {"referral_id": referral_id},
        {"$setOnInsert": {"user_id": str(referrer["_id"]), "type": "credit", "points": points, "source": SOURCE,
                          "note": "Share & Earn referral reward", "referral_id": referral_id, "created_at": _now()}},
        upsert=True)


def _count_toward_limit(referrer_id: str, referral_id: str, max_referrals: int) -> bool:
    """Atomic, idempotent limit check: increments only while below the limit and while this referral is not already counted."""
    db[C_COUNTERS].update_one({"_id": referrer_id}, {"$setOnInsert": {"credited": 0, "ids": []}}, upsert=True)
    res = db[C_COUNTERS].update_one({"_id": referrer_id, "credited": {"$lt": int(max_referrals)}, "ids": {"$ne": referral_id}},
                                    {"$inc": {"credited": 1}, "$addToSet": {"ids": referral_id}})
    if res.modified_count or res.matched_count:
        return True
    return bool(db[C_COUNTERS].find_one({"_id": referrer_id, "ids": referral_id}))      # already counted by an earlier attempt


def _reject(ref_id, reason: str, now: datetime) -> None:
    db[C_REFERRALS].update_one({"_id": ref_id, "status": {"$in": ["pending", "crediting"]}}, {"$set": {"status": "rejected", "reason": reason, "decided_at": now}})


def on_verified_login(account: dict, proof_kind: str, now: Optional[datetime] = None) -> dict:
    """Called after the account's login was proven by OTP. Settles this account's pending referral and pays the referrer once."""
    if proof_kind not in ("otp", "staging_test"):
        return {"credited": False, "status": "not_otp"}            # a session restore proves nothing new: never settles
    _idx()
    now = now or _now()
    rid_filter = {"recipient_account_id": str(account["_id"]),
                  "$or": [{"status": "pending"}, {"status": "crediting", "crediting_at": {"$lt": now - timedelta(seconds=STALE_CREDIT_SECONDS)}}]}
    ref = db[C_REFERRALS].find_one_and_update(rid_filter, {"$set": {"status": "crediting", "crediting_at": now}}, return_document=ReturnDocument.AFTER)
    if not ref:
        done = db[C_REFERRALS].find_one({"recipient_account_id": str(account["_id"])})
        return {"credited": False, "status": (done or {}).get("status", "none")}
    ref_id, rid = ref["_id"], str(ref["_id"])
    if ref["expires_at"] <= now:
        _reject(ref_id, "attribution_expired", now)
        return {"credited": False, "status": "rejected"}
    locked = ref.get("locked") or {}
    if not locked.get("enabled") or int(locked.get("points") or 0) <= 0:
        _reject(ref_id, "campaign_disabled", now)
        return {"credited": False, "status": "rejected"}
    referrer = db.accounts.find_one({"_id": _oid(ref["referrer_id"])})
    ok, why = eligible_referrer(referrer)
    if not ok:
        _reject(ref_id, why, now)
        return {"credited": False, "status": "rejected"}
    if (account.get("status") or "active") != "active" or "user" not in (account.get("roles") or ["user"]):
        _reject(ref_id, "recipient_not_customer", now)
        return {"credited": False, "status": "rejected"}
    if not _count_toward_limit(ref["referrer_id"], rid, int(locked.get("max_referrals") or 0)):
        _reject(ref_id, "limit_reached", now)
        return {"credited": False, "status": "rejected"}
    _credit_referrer(referrer, int(locked["points"]), rid)
    db[C_REFERRALS].update_one({"_id": ref_id}, {"$set": {"status": "credited", "credited_at": now, "reason": ""}})
    return {"credited": True, "status": "credited", "points": int(locked["points"])}


# ── customer view ───────────────────────────────────────────────────────────────────────────────────────────────
def customer_view(account: dict, make_link) -> dict:
    """`make_link(code)` builds the shared URL (production /open, staging /share-earn/join)."""
    iso = account_country(account)
    if not iso:
        return {"enabled": False}
    cfg = get_config(iso)
    aid = str(account["_id"])
    recent = [{"points": int(t.get("points", 0)), "date": _iso(t.get("created_at")), "note": t.get("note", "")}
              for t in db["point_transactions"].find({"user_id": aid, "source": SOURCE}).sort("created_at", -1).limit(20)]
    if not cfg["effective"]:
        return {"enabled": False, "country": iso, "recent": recent}          # past credits stay visible in the activity list
    code = ensure_code(account)
    registered = credited_count(aid)
    reached = registered >= int(cfg["max_referrals"])
    link = make_link(code)
    msg = cfg["share_message"].replace("{name}", first_name(account) or "A friend")
    return {"enabled": True, "country": iso, "share_message": msg,
            "share_text": "\n".join(x for x in (msg, link) if x), "terms": cfg["terms"], "points": cfg["points"], "max_referrals": cfg["max_referrals"],
            "shared": db[C_SHARES].count_documents({"account_id": aid}), "registered": registered, "limit_reached": reached,
            "referral_code": code, "referral_link": link, "image_path": f"/share-earn/image/{iso}?v={cfg['image_version']}" if cfg["has_image"] else "",
            "recent": recent}


# ── admin report ────────────────────────────────────────────────────────────────────────────────────────────────
def report(country: str = "", limit: int = 200) -> dict:
    limit = max(1, min(int(limit or 200), 500))
    countries = [country.strip().upper()] if country else supported()
    perf = []
    for iso in countries:
        refs = list(db[C_REFERRALS].find({"referrer_country": iso}, {"status": 1, "points": 1, "referrer_id": 1}))
        credited = [r for r in refs if r["status"] == "credited"]
        codes = [c["code"] for c in db[C_CODES].find({"country": iso}, {"code": 1})]
        perf.append({"country": iso, "enabled": get_config(iso)["effective"], "referrers_with_code": len(codes),
                     "shared": db[C_SHARES].count_documents({"country": iso}),
                     "opened": db[C_OPENS].count_documents({"code": {"$in": codes}}) if codes else 0,
                     "attributed": len(refs), "registered": len(credited), "rejected": sum(1 for r in refs if r["status"] == "rejected"),
                     "pending": sum(1 for r in refs if r["status"] in ("pending", "crediting")),
                     "points_awarded": sum(int(r.get("points") or 0) for r in credited)})
    q = {"referrer_country": country.strip().upper()} if country else {}
    rows = []
    for r in db[C_REFERRALS].find(q).sort("created_at", -1).limit(limit):
        ref_acct = db.accounts.find_one({"_id": _oid(r["referrer_id"])}, {"name": 1, "phone": 1, "phone_e164": 1}) or {}
        rows.append({"referrer_name": ref_acct.get("name", ""), "referrer_phone": mask_phone(ref_acct) if ref_acct else "", "referrer_country": r.get("referrer_country", ""),
                     "referral_code": r.get("code", ""), "attribution_id": str(r["_id"]), "recipient_phone": r.get("recipient_phone_masked", ""),
                     "recipient_country": r.get("recipient_country", ""), "status": r.get("status", ""), "reason": r.get("reason", ""),
                     "points": int(r.get("points") or 0) if r.get("status") == "credited" else 0, "attributed_at": _iso(r.get("attributed_at")),
                     "opened_at": _iso(r.get("opened_at")), "credited_at": _iso(r.get("credited_at"))})
    return {"countries": perf, "referrals": rows}


def activity(account: dict) -> dict:
    """My Activity > Share & Earn: only this customer's own counts and Share & Earn credits (SOURCE rows), never QR or voucher activity."""
    aid = str(account["_id"])
    credits = [{"points": int(t.get("points", 0)), "date": _iso(t.get("created_at"))}
               for t in db["point_transactions"].find({"user_id": aid, "source": SOURCE}).sort("created_at", -1).limit(100)]
    iso = account_country(account)
    cfg = get_config(iso) if iso else dict(DEFAULT_CONFIG, effective=False)
    return {"enabled": bool(cfg.get("effective")), "shared": db[C_SHARES].count_documents({"account_id": aid}), "registered": credited_count(aid),
            "max_referrals": int(cfg.get("max_referrals") or 0), "limit_reached": limit_reached(account, cfg) if cfg.get("effective") else False,
            "points_earned": sum(c["points"] for c in credits), "credits": credits}


# ── terms migration (read-only) ─────────────────────────────────────────────────────────────────────────────────
# The Terms & Conditions text moved from the per-country admin setting into the app's translation keys (`shareEarnTermsText`).
# The stored per-country `terms` values are NOT touched or deleted; this report only shows whether what was configured is identical to
# the wording that now ships in the app, so nothing is lost silently.
BUNDLED_TERMS_EN = ("1. Rewards apply to eligible referrals only.\n2. Rewards are credited after successful registration and campaign "
                    "requirements are met.\n3. Self-referrals, duplicate or fraudulent accounts are not eligible.\n4. OffrO may modify or end "
                    "the programme at any time.")


def terms_migration_report() -> list:
    """One row per country that still has terms stored: {country, identical_to_app_text, text}. Read-only."""
    def norm(t):
        return "\n".join(x.strip() for x in str(t or "").replace("\r\n", "\n").strip().split("\n"))
    rows = []
    doc = db[C_CAMPAIGN].find_one({"_id": CAMPAIGN_ID}) or {}
    for iso, cfg in sorted((doc.get("countries") or {}).items()):
        t = (cfg or {}).get("terms") or ""
        if str(t).strip():
            rows.append({"country": iso, "identical_to_app_text": norm(t) == norm(BUNDLED_TERMS_EN), "text": t})
    return rows
