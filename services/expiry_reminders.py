"""services/expiry_reminders.py - merchant expiry reminders (store subscription, product, banner, deal).

ONE consolidated push per merchant per LOCAL calendar day (10:00 local by default). Item-level rows are kept in `expiry_reminder_log`
(duplicate prevention + audit); the day's single notification is `expiry_reminder_digests`.

Guarantees
  * item rows are unique on (merchant_id, item_type, item_id, expiry_date, stage): a renewed item has a NEW expiry date -> a new key, and
    the old date's reminders are never produced again (stale unsent rows are marked `superseded`);
  * the digest row is unique on (merchant_id, local_date): whichever backend instance inserts it first owns the send; a failed send is
    retried through an atomic lease, with the same collapse key so a rare double delivery collapses on the device;
  * the existing expiry rules are reused unchanged (store_status / products / banner parser / deal rule) - nothing here redefines expiry;
  * admin-created promo sliders are never considered; a store with an active AutoPay mandate gets no subscription reminder.
"""
import logging
import os
import threading
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Optional

from bson import ObjectId
from pymongo.errors import DuplicateKeyError

from database import db
from services import expiry_reminder_templates as T

logger = logging.getLogger("offro.expiry_reminders")

SETTINGS, LOG, DIGESTS = "expiry_reminder_settings", "expiry_reminder_log", "expiry_reminder_digests"
TYPES = ("subscription", "product", "banner", "deal")
SUPPORTED_LANGS = ("en", "ar")
COUNTRY_DEFAULT_LANG = {"SA": "ar", "JO": "ar", "IN": "en", "NP": "en", "PH": "en"}
COUNTRY_TZ = {"IN": ("Asia/Kolkata", 330), "JO": ("Asia/Amman", 180), "NP": ("Asia/Kathmandu", 345), "PH": ("Asia/Manila", 480), "SA": ("Asia/Riyadh", 180)}
WINDOW_END_HOUR = 22          # a missed 10:00 run can still send until 22:00 local; never later
MAX_ATTEMPTS = 4
RETRY_MINUTES = (15, 60, 180)  # wait before attempt 2, 3, 4
LEASE_MINUTES = 5
AUTOPAY_ACTIVE = ("authenticated", "active")

DEFAULT_SETTINGS = {"enabled": True, "types": {t: True for t in TYPES}, "first_days": 4, "final_days": 1, "send_hour": 10}


# ── settings ────────────────────────────────────────────────────────────────────────────────────────────────────────
def get_settings() -> dict:
    row = db[SETTINGS].find_one({"_id": "global"}) or {}
    s = {**DEFAULT_SETTINGS, **{k: row[k] for k in ("enabled", "first_days", "final_days", "send_hour") if k in row}}
    s["types"] = {**DEFAULT_SETTINGS["types"], **(row.get("types") or {})}
    s["updated_at"], s["updated_by"] = row.get("updated_at"), row.get("updated_by")
    return s


def validate_settings(data: dict) -> dict:
    """-> cleaned partial settings. Raises ValueError(message) for anything invalid."""
    out = {}
    unknown = set(data) - {"enabled", "types", "first_days", "final_days", "send_hour"}
    if unknown:
        raise ValueError("Unknown setting: " + ", ".join(sorted(unknown)))
    if "enabled" in data:
        if not isinstance(data["enabled"], bool):
            raise ValueError("enabled must be true or false")
        out["enabled"] = data["enabled"]
    if "types" in data:
        t = data["types"]
        if not isinstance(t, dict) or set(t) - set(TYPES) or any(not isinstance(v, bool) for v in t.values()):
            raise ValueError("types must map subscription/product/banner/deal to true or false")
        out["types"] = t
    for k, lo, hi in (("first_days", 1, 30), ("final_days", 1, 30), ("send_hour", 0, WINDOW_END_HOUR - 1)):
        if k in data:
            v = data[k]
            if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
                raise ValueError(f"{k} must be a whole number from {lo} to {hi}")
            out[k] = v
    return out


def save_settings(data: dict, admin: Optional[dict] = None) -> dict:
    clean = validate_settings(data)
    cur = get_settings()
    merged_types = {**cur["types"], **clean.get("types", {})}
    first, final = clean.get("first_days", cur["first_days"]), clean.get("final_days", cur["final_days"])
    if first <= final:
        raise ValueError("The first reminder must be earlier (more days before expiry) than the final reminder")
    set_doc = {**{k: v for k, v in clean.items() if k != "types"}, "types": merged_types, "updated_at": datetime.utcnow(),
               "updated_by": {k: str(admin.get(k, "")) for k in ("name", "email", "role") if admin and admin.get(k)} if admin else {}}
    db[SETTINGS].update_one({"_id": "global"}, {"$set": set_doc}, upsert=True)
    return get_settings()


# ── country / language / time ───────────────────────────────────────────────────────────────────────────────────────
def merchant_account(merchant_id: str) -> Optional[dict]:
    q = [{"merchant_id": str(merchant_id)}]
    try:
        q.append({"_id": ObjectId(str(merchant_id))})
    except Exception:
        pass
    return db.accounts.find_one({"$or": q}, {"fcm_token": 1, "app_language": 1, "phone": 1, "phone_country": 1, "merchant_id": 1})


def account_iso(acct: dict) -> str:
    try:
        from utils.countries import account_country
        c = account_country(acct)
        if c and c.get("iso") in COUNTRY_TZ:
            return c["iso"]
    except Exception:
        pass
    return "IN"                                   # legacy accounts are Indian (same rule the rest of the platform uses)


def tz_for(iso: str):
    name, minutes = COUNTRY_TZ.get(iso, COUNTRY_TZ["IN"])
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:
        return timezone(timedelta(minutes=minutes))


def local_now(iso: str, now_utc: datetime) -> datetime:
    return now_utc.replace(tzinfo=timezone.utc).astimezone(tz_for(iso)).replace(tzinfo=None)


def normalise_lang(raw) -> str:
    s = str(raw or "").strip().lower().replace("_", "-")
    return s.split("-")[0][:8] if s and all(c.isalpha() or c == "-" for c in s) else ""


def pick_language(pref, iso: str) -> str:
    """1) the merchant's saved app language (if it has a template; otherwise English), 2) the country default, 3) English."""
    p = normalise_lang(pref)
    if p:
        return p if p in SUPPORTED_LANGS else "en"
    return COUNTRY_DEFAULT_LANG.get(iso, "en")


# ── candidate items (each type keeps ITS OWN expiry rule) ───────────────────────────────────────────────────────────
def _d(dt) -> Optional[date]:
    return dt.date() if isinstance(dt, datetime) else None


def _cand(t, mid, item_id, name, exp: date, store_id="", store_name=""):
    return {"type": t, "merchant_id": str(mid), "item_id": str(item_id), "name": (name or "")[:80], "expiry": exp,
            "store_id": str(store_id or ""), "store_name": (store_name or "")[:80]}


def collect_candidates(types: dict, now_utc: datetime, max_days: int, skip=lambda mid: False) -> list:
    """Items that are eligible AND expire within the reminder horizon (utc_today-1 .. utc_today+max_days+1 as a loose pre-filter)."""
    utc_today = now_utc.date()
    lo, hi = utc_today - timedelta(days=1), utc_today + timedelta(days=max_days + 1)
    out = []
    from services import store_status as SS
    ist_now = now_utc + timedelta(hours=5, minutes=30)          # the same IST clock the existing rules use, injectable for tests
    ist_midnight = ist_now.replace(hour=0, minute=0, second=0, microsecond=0)

    if types.get("subscription"):
        for s in db.stores.find({"status": "active"}, {"store_name": 1, "merchant_id": 1, "subscription_end": 1}):
            mid = s.get("merchant_id")
            if not mid or skip(str(mid)):
                continue
            end = SS.store_effective_end(db, s)
            if end is None or SS.is_expired(end, ist_now) or not lo <= end.date() <= hi:
                continue
            sid = s["_id"]
            if db.autopay_mandates.find_one({"store_id": {"$in": [str(sid), sid]}, "status": {"$in": list(AUTOPAY_ACTIVE)}}, {"_id": 1}):
                continue                                   # AutoPay renews it by itself
            out.append(_cand("subscription", mid, sid, s.get("store_name"), end.date(), sid, s.get("store_name")))

    if types.get("product"):
        from services import products as P
        q = {"status": "approved", "is_active": {"$ne": False}, "merchant_id": {"$nin": [None, ""]}}
        for p in db[P.PRODUCTS].find(q, {"title": 1, "merchant_id": 1, "end_date": 1, "store_id": 1, "store_name": 1}):
            if skip(str(p["merchant_id"])):
                continue
            end = P.parse_date(p.get("end_date"))
            if end is None or end < ist_midnight or not lo <= end.date() <= hi:
                continue
            out.append(_cand("product", p["merchant_id"], p["_id"], p.get("title"), end.date(), p.get("store_id"), p.get("store_name")))

    if types.get("banner"):
        from routers.merchant_app import _banner_parse_any_date
        now = now_utc
        q = {"status": {"$nin": ["deleted", "removed"]}, "is_active": {"$ne": False}, "deleted_by_admin": {"$ne": True},
             "merchant_id": {"$nin": [None, ""]}}
        for b in db.merchant_banners.find(q, {"title": 1, "merchant_id": 1, "end_date": 1, "store_id": 1, "store_name": 1, "status": 1, "approval_status": 1}):
            if skip(str(b["merchant_id"])):
                continue
            if "approved" not in (str(b.get("approval_status") or ""), str(b.get("status") or "")):
                continue                                   # only banners that are live for customers
            end = _banner_parse_any_date(b.get("end_date"))
            if not isinstance(end, datetime) or end < now or not lo <= end.date() <= hi:   # the banner's own (unchanged) expiry rule
                continue
            out.append(_cand("banner", b["merchant_id"], b["_id"], b.get("title"), end.date(), b.get("store_id"), b.get("store_name")))

    if types.get("deal"):
        from routers.public import _is_deal_expired
        for d in db.deals.find({"status": "active", "merchant_id": {"$nin": [None, ""]}}):
            if skip(str(d["merchant_id"])):
                continue
            end = None
            for k in ("end_date", "valid_until", "expiry"):
                end = SS.parse_dt(d.get(k))
                if end is not None:
                    break
            if end is None or _is_deal_expired(d, ist_now) or not lo <= end.date() <= hi:
                continue
            out.append(_cand("deal", d["merchant_id"], d["_id"], d.get("title"), end.date(), d.get("store_id")))
    return out


# ── core run ────────────────────────────────────────────────────────────────────────────────────────────────────────
def _key(c: dict, stage: str) -> dict:
    return {"merchant_id": c["merchant_id"], "item_type": c["type"], "item_id": c["item_id"], "expiry_date": c["expiry"].isoformat(), "stage": stage}


def _deliver(token, title, body, data, collapse):
    from services import fcm_push
    return fcm_push.send_to_token(token, title, body, data, collapse)


def _route(counts_by_type: dict, due: list):
    """The screen a tap opens: the single item's area, else the first category in a fixed priority order."""
    for t in T.ORDER:
        if counts_by_type.get(t):
            item = next((c for c in due if c["type"] == t), None)
            return t, (item["item_id"] if len(due) == 1 else ""), (item["store_id"] if item else "")
    return "", "", ""


def _current_expiry(item_type: str, item_id: str) -> Optional[date]:
    """The item's CURRENT expiry date if it is still an eligible item, else None (deleted / inactive / not found / no date)."""
    try:
        oid = ObjectId(str(item_id))
    except Exception:
        return None
    from services import store_status as SS
    if item_type == "subscription":
        s = db.stores.find_one({"_id": oid, "status": "active"})
        e = SS.store_effective_end(db, s) if s else None
        return e.date() if e else None
    if item_type == "product":
        from services import products as P
        p = db[P.PRODUCTS].find_one({"_id": oid, "status": "approved", "is_active": {"$ne": False}})
        e = P.parse_date(p.get("end_date")) if p else None
        return e.date() if e else None
    if item_type == "banner":
        from routers.merchant_app import _banner_parse_any_date
        b = db.merchant_banners.find_one({"_id": oid, "status": {"$nin": ["deleted", "removed"]}, "is_active": {"$ne": False}, "deleted_by_admin": {"$ne": True}})
        e = _banner_parse_any_date(b.get("end_date")) if b else None
        return e.date() if isinstance(e, datetime) else None
    if item_type == "deal":
        d = db.deals.find_one({"_id": oid, "status": "active"})
        for k in ("end_date", "valid_until", "expiry"):
            e = SS.parse_dt(d.get(k)) if d else None
            if e is not None:
                return e.date()
    return None


def supersede_stale() -> int:
    """Renewal / date change / deletion: an UNSENT (failed / in-flight) reminder row whose item no longer expires on the row's date is
    marked `superseded`, so it is never retried. Sent rows are history and are left alone."""
    n = 0
    for r in list(db[LOG].find({"status": {"$in": ["failed", "sending", "pending"]}})):
        cur = _current_expiry(r["item_type"], r["item_id"])
        if cur is None or cur.isoformat() != r["expiry_date"]:
            db[LOG].update_one({"_id": r["_id"], "status": r["status"]}, {"$set": {"status": "superseded", "updated_at": datetime.utcnow()}})
            n += 1
    return n


def run_once(now_utc: Optional[datetime] = None, *, send: Optional[Callable] = None, dry_run: bool = False,
             ignore_window: bool = False, instance: str = "") -> dict:
    """One pass. Safe to run on several instances at once and to repeat. Returns counters (no personal data)."""
    now_utc = now_utc or datetime.utcnow()
    st = get_settings()
    res = {"enabled": st["enabled"], "merchants": 0, "digests_sent": 0, "digests_failed": 0, "skipped_no_token": 0, "retried": 0,
           "items_logged": 0, "would_send": 0, "outside_window": 0, "already_done": 0}
    if not st["enabled"] or not any(st["types"].values()):
        return res
    sender = send or _deliver
    if not dry_run:
        supersede_stale()
    stages = (("first", st["first_days"]), ("final", st["final_days"]))
    horizon = max(d for _, d in stages)
    dates = {(now_utc + timedelta(hours=h)).date().isoformat() for h in (-14, 0, 14)}
    done = {(r["merchant_id"], r["local_date"]) for r in db[DIGESTS].find(
        {"local_date": {"$in": list(dates)}, "status": {"$in": ["sent", "no_token", "failed_final"]}}, {"merchant_id": 1, "local_date": 1})}
    _acct = {}

    def _account(m):
        if m not in _acct:
            _acct[m] = merchant_account(m)
        return _acct[m]

    def _done_today(m):                                   # cheap pre-skip: this merchant already has today's (local) digest
        a = _account(m)
        return bool(a) and (m, local_now(account_iso(a), now_utc).date().isoformat()) in done

    cands = collect_candidates(st["types"], now_utc, horizon, _done_today)
    by_merchant = {}
    for c in cands:
        by_merchant.setdefault(c["merchant_id"], []).append(c)

    for mid, items in by_merchant.items():
        acct = _account(mid)
        if not acct:
            continue
        res["merchants"] += 1
        iso = account_iso(acct)
        lnow = local_now(iso, now_utc)
        if not ignore_window and not (st["send_hour"] <= lnow.hour < WINDOW_END_HOUR):
            res["outside_window"] += 1
            continue
        ldate = lnow.date()
        due = []                                         # (candidate, stage, days)
        for c in items:
            days = (c["expiry"] - ldate).days
            for stage, n in stages:
                if days == n:
                    due.append((c, stage, days))
        if not due:
            continue
        existing = {(r["item_type"], r["item_id"], r["expiry_date"], r["stage"]) for r in db[LOG].find(
            {"merchant_id": mid, "item_type": {"$in": list({c["type"] for c, _, _ in due})}, "status": {"$in": ["sent", "merged"]}})}
        due = [(c, s, d) for c, s, d in due if (c["type"], c["item_id"], c["expiry"].isoformat(), s) not in existing]
        if not due:
            res["already_done"] += 1
            continue

        counts = {t: len({c["item_id"] for c, _, _ in due if c["type"] == t}) for t in TYPES}
        counts = {t: n for t, n in counts.items() if n}
        stages_due = {s for _, s, _ in due}
        kind = "mixed" if len(stages_due) == 2 else ("final" if stages_due == {"final"} else "first")
        total = sum(counts.values())
        single = {"name": due[0][0]["name"], "date": due[0][0]["expiry"]} if total == 1 else None
        lang = pick_language(acct.get("app_language"), iso)
        msg = T.render(lang, kind, counts, st["first_days"], single)
        target, item_id, store_id = _route(counts, [c for c, _, _ in due])
        local_date = ldate.isoformat()
        data = {"type": "expiry_reminder", "screen": f"merchant_expiry:{target}:{item_id}:{store_id}", "target": target,
                "item_id": item_id, "store_id": store_id, "local_date": local_date}
        if dry_run:
            res["would_send"] += 1
            continue

        # ── claim the day's single notification (unique on merchant + local date; the lease protects retries) ──
        now = datetime.utcnow()
        digest = {"merchant_id": mid, "local_date": local_date, "country": iso, "language": lang, "kind": kind, "counts": counts,
                  "status": "sending", "attempts": 1, "created_at": now, "lease_until": now + timedelta(minutes=LEASE_MINUTES),
                  "claimed_by": instance or str(os.getpid()), "title": msg["title"], "body": msg["body"], "target": target}
        retry = False
        try:
            digest_id = db[DIGESTS].insert_one(digest).inserted_id
        except DuplicateKeyError:
            row = db[DIGESTS].find_one_and_update(
                {"merchant_id": mid, "local_date": local_date, "attempts": {"$lt": MAX_ATTEMPTS}, "lease_until": {"$lte": now},
                 "$or": [{"status": "failed", "next_retry_at": {"$lte": now}}, {"status": "sending"}]},
                {"$set": {"status": "sending", "lease_until": now + timedelta(minutes=LEASE_MINUTES), "claimed_by": digest["claimed_by"],
                          "counts": counts, "kind": kind, "language": lang, "title": msg["title"], "body": msg["body"], "target": target},
                 "$inc": {"attempts": 1}})
            if not row:
                res["already_done"] += 1
                continue
            digest_id, retry = row["_id"], True
            digest["attempts"] = row.get("attempts", 1) + 1
            res["retried"] += 1

        for c, s, d in due:
            k = _key(c, s)
            db[LOG].update_one(k, {"$setOnInsert": {"store_id": c["store_id"], "item_name": c["name"], "created_at": now},
                                   "$set": {"status": "sending", "digest_id": digest_id, "days_remaining": d, "language": lang, "country": iso,
                                            "updated_at": now}}, upsert=True)
            res["items_logged"] += 1

        token = str((acct.get("fcm_token") or "")).strip()
        if not token:
            _finish(digest_id, mid, due, "no_token", "NO_TOKEN", digest["attempts"], terminal=True)
            res["skipped_no_token"] += 1
            continue
        collapse = f"expiry-{mid}-{local_date}"[:60]
        try:
            r = sender(token, msg["title"], msg["body"], data, collapse)
        except Exception as e:                             # a sender bug must never leave the lease dangling
            r = {"ok": False, "error_class": type(e).__name__[:40], "permanent": False}
        if r.get("ok"):
            _finish(digest_id, mid, due, "sent", "", digest["attempts"], terminal=True)
            res["digests_sent"] += 1
        else:
            terminal = bool(r.get("permanent")) or digest["attempts"] >= MAX_ATTEMPTS
            _finish(digest_id, mid, due, "failed_final" if terminal else "failed", r.get("error_class") or "UNKNOWN", digest["attempts"], terminal)
            res["digests_failed"] += 1
    return res


def _finish(digest_id, mid, due, status, error_class, attempts, terminal):
    now = datetime.utcnow()
    upd = {"status": status, "error_class": error_class, "updated_at": now, "lease_until": now}
    if status == "sent":
        upd["sent_at"] = now
    elif status == "failed":
        upd["next_retry_at"] = now + timedelta(minutes=RETRY_MINUTES[min(attempts - 1, len(RETRY_MINUTES) - 1)])
    db[DIGESTS].update_one({"_id": digest_id}, {"$set": upd})
    item_status = {"sent": "sent", "no_token": "skipped_no_token", "failed": "failed", "failed_final": "failed"}[status]
    for c, s, _ in due:
        db[LOG].update_one(_key(c, s), {"$set": {"status": item_status, "error_class": error_class, "updated_at": now,
                                                  **({"sent_at": now} if status == "sent" else {})}, "$inc": {"attempts": 1}})


# ── indexes + background thread ─────────────────────────────────────────────────────────────────────────────────────
def ensure_indexes_safe() -> bool:
    try:
        db[LOG].create_index([("merchant_id", 1), ("item_type", 1), ("item_id", 1), ("expiry_date", 1), ("stage", 1)],
                             unique=True, name="expiry_log_unique_item_stage")
        db[LOG].create_index([("status", 1), ("updated_at", -1)], name="expiry_log_status")
        db[LOG].create_index([("digest_id", 1)], name="expiry_log_digest")
        db[DIGESTS].create_index([("merchant_id", 1), ("local_date", 1)], unique=True, name="expiry_digest_unique_day")
        db[DIGESTS].create_index([("status", 1), ("next_retry_at", 1)], name="expiry_digest_retry")
        db[DIGESTS].create_index([("created_at", -1)], name="expiry_digest_created")
        return True
    except Exception as e:
        logger.error("expiry reminder index creation skipped (%s)", type(e).__name__)
        return False


_STATE = {"thread": None, "stop": threading.Event()}
_LOCK = threading.Lock()


def enabled_by_env() -> bool:
    return os.environ.get("EXPIRY_REMINDERS_ENABLED", "0").strip().lower() in ("1", "true", "yes")


def _loop(stop: threading.Event):
    interval = max(1, int(os.environ.get("EXPIRY_REMINDERS_INTERVAL_MINUTES", "15") or 15)) * 60
    if stop.wait(60):
        return
    while not stop.is_set():
        try:
            run_once(instance=f"{os.environ.get('RAILWAY_REPLICA_ID', '')}-{os.getpid()}")
        except Exception as e:                                # never let the job die
            logger.error("expiry reminder run failed (%s)", type(e).__name__)
        if stop.wait(interval):
            return


def start_if_enabled() -> bool:
    if not enabled_by_env():
        logger.info("expiry reminders thread disabled (EXPIRY_REMINDERS_ENABLED)")
        return False
    with _LOCK:
        if _STATE["thread"] and _STATE["thread"].is_alive():
            return True
        _STATE["stop"] = threading.Event()
        t = threading.Thread(target=_loop, args=(_STATE["stop"],), name="expiry-reminders", daemon=True)
        _STATE["thread"] = t
        t.start()
    return True
