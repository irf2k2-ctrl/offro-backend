"""services/youtube_videos.py - YouTube videos for the Default Merchant Banner (Home hero). MANUAL upload phase.

Admin uploads the video in YouTube Studio on the official OffrO channel and pastes the URL / ID into the dashboard. Nothing is uploaded
by OffrO, no OAuth and no channel credential exists here. The ONLY optional secret is a read-only API KEY (YOUTUBE_API_KEY) used to
READ a video's details (videos.list, 1 quota unit).

Integration with the existing Default Images model (nothing there changes):
  * a YouTube entry is stored as ONE canonical URL string (https://www.youtube.com/watch?v=<ID>) inside the existing
    settings.default_images.merchant_banner array -> country targeting, the single Explore City flag, added-order and Remove all work
    on it exactly as for a Cloudinary URL;
  * its details (title, thumbnail, channel, duration, availability, environment, approval) live in the `admin_videos` collection,
    one document per video id, per environment database.

Environment (YOUTUBE_CHANNEL_ID, YOUTUBE_API_KEY, YOUTUBE_CHANNEL_NAME, YOUTUBE_CHANNEL_HANDLE, ADMIN_VIDEO_MAX_SECONDS, ADMIN_VIDEO_MAX_MB):
see the constants below. Staging and production share one YouTube channel but have separate databases; this module additionally stamps every
record with the environment (services.app_environment) and applies the production approval rule. Titles are always stored/served without environment labels.
"""
import logging
import os
import re
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlparse

from database import db

logger = logging.getLogger("offro.youtube_videos")

COLLECTION = "admin_videos"
CATEGORY = "merchant_banner"
# Environment labels must never be part of a customer-facing title. Older records (and videos whose YouTube title was named with one, because
# earlier versions required "[STAGING]" there) are cleaned here, at the source, for every consumer: dashboard, public API, apps.
_ENV_LABEL = re.compile(r"^\s*(?:[\[\(]\s*(?:staging|production|prod)\s*[\]\)]\s*[:\-\u2013\u2014]?\s*)+", re.I)


def clean_title(title) -> str:
    t = _ENV_LABEL.sub("", str(title or "")).strip()
    return t
DEFAULT_MAX_SECONDS = 180
DEFAULT_MAX_MB = 200
ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
YT_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be", "www.youtu.be",
            "youtube-nocookie.com", "www.youtube-nocookie.com"}
TIMEOUT = 8
AVAILABILITY = ("ok", "unavailable", "private", "embed_disabled", "processing", "wrong_channel", "unchecked")
RECHECK_AFTER_HOURS = 24


class YtError(Exception):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


# ── configuration (read at call time; never logged) ────────────────────────────────────────────────
def channel_id() -> str:
    return (os.getenv("YOUTUBE_CHANNEL_ID", "") or "").strip()


def api_key() -> str:
    return (os.getenv("YOUTUBE_API_KEY", "") or "").strip()


def channel_name() -> str:
    return (os.getenv("YOUTUBE_CHANNEL_NAME", "OffrO") or "OffrO").strip()


def channel_handle() -> str:
    return (os.getenv("YOUTUBE_CHANNEL_HANDLE", "@OFFRO_APP") or "").strip().lower()


def _int_env(name: str, default: int) -> int:
    try:
        v = int((os.getenv(name, "") or "").strip())
        return v if v > 0 else default
    except Exception:
        return default


def max_seconds() -> int:
    return _int_env("ADMIN_VIDEO_MAX_SECONDS", DEFAULT_MAX_SECONDS)


def max_mb() -> int:
    return _int_env("ADMIN_VIDEO_MAX_MB", DEFAULT_MAX_MB)


def limits() -> dict:
    return {"max_seconds": max_seconds(), "max_mb": max_mb(), "mb_enforced": False}   # size cannot be checked for manual uploads


# ── URL / ID parsing ────────────────────────────────────────────────────────────────────────────
def canonical_url(video_id: str) -> str:
    return "https://www.youtube.com/watch?v=" + video_id


def parse_video_id(raw) -> str:
    """The 11-character video id from a watch / youtu.be / embed / shorts / live URL or a bare id; '' for anything else
    (playlists, channels, other hosts, malformed values)."""
    s = str(raw or "").strip()
    if not s or len(s) > 300 or any(c.isspace() for c in s):
        return ""
    if ID_RE.match(s):
        return s
    if "://" not in s:
        s = "https://" + s
    try:
        u = urlparse(s)
    except Exception:
        return ""
    if u.scheme not in ("http", "https") or (u.hostname or "").lower() not in YT_HOSTS or u.username or u.password:
        return ""
    host, parts = (u.hostname or "").lower(), [p for p in u.path.split("/") if p]
    cand = ""
    if host.endswith("youtu.be"):
        cand = parts[0] if parts else ""
    elif parts and parts[0] == "watch":
        cand = (parse_qs(u.query).get("v") or [""])[0]
    elif len(parts) >= 2 and parts[0] in ("embed", "shorts", "live", "v"):
        cand = parts[1]
    return cand if ID_RE.match(cand) else ""


def is_youtube_url(value) -> bool:
    """True for a stored/pasted value that is a YouTube link (NOT a bare id). Used to keep such values out of the Cloudinary paths."""
    s = str(value or "").strip()
    if ID_RE.match(s) or "://" not in s and "." not in s:
        return False
    return bool(parse_video_id(s))


# ── reading a video from YouTube (hooks for tests) ──────────────────────────────────────────────────
_DUR_RE = re.compile(r"^P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$")


def parse_duration(iso: str):
    m = _DUR_RE.match(str(iso or ""))
    if not m or not any(m.groups()):
        return None
    d, h, mi, s = (int(x or 0) for x in m.groups())
    return d * 86400 + h * 3600 + mi * 60 + s


def _thumb(video_id: str) -> str:
    return "https://i.ytimg.com/vi/%s/hqdefault.jpg" % video_id


def fetch_api(video_id: str) -> dict:
    """videos.list with the read-only key. Returns {found, channel_id, channel_name, title, description, duration_seconds, embeddable,
    privacy, upload_status}. Never raises the key: any transport problem becomes YtError('lookup_failed')."""
    import requests
    try:
        r = requests.get("https://www.googleapis.com/youtube/v3/videos",
                         params={"part": "snippet,contentDetails,status", "id": video_id, "key": api_key()}, timeout=TIMEOUT)
    except Exception:
        logger.warning("youtube lookup failed (transport)")
        raise YtError("lookup_failed", "Could not reach YouTube to check this video. Please try again.", 502)
    if r.status_code != 200:
        logger.warning("youtube lookup failed (status %s)", r.status_code)
        raise YtError("lookup_failed", "YouTube could not check this video right now. Please try again.", 502)
    items = (r.json() or {}).get("items") or []
    if not items:
        return {"found": False}
    it = items[0]
    sn, cd, st = it.get("snippet") or {}, it.get("contentDetails") or {}, it.get("status") or {}
    return {"found": True, "channel_id": sn.get("channelId", ""), "channel_name": sn.get("channelTitle", ""),
            "title": sn.get("title", ""), "description": sn.get("description", ""),
            "duration_seconds": parse_duration(cd.get("duration")), "embeddable": bool(st.get("embeddable", True)),
            "privacy": st.get("privacyStatus", ""), "upload_status": st.get("uploadStatus", "")}


def fetch_oembed(video_id: str) -> dict:
    """No-key fallback: the public oEmbed endpoint (title, channel NAME and handle URL only; no duration, no channel id)."""
    import requests
    try:
        r = requests.get("https://www.youtube.com/oembed", params={"url": canonical_url(video_id), "format": "json"}, timeout=TIMEOUT)
    except Exception:
        logger.warning("youtube oembed failed (transport)")
        raise YtError("lookup_failed", "Could not reach YouTube to check this video. Please try again.", 502)
    if r.status_code in (404, 403):
        return {"found": False}
    if r.status_code == 401:
        return {"found": True, "embeddable": False, "title": "", "channel_name": "", "author_url": "", "oembed": True}
    if r.status_code != 200:
        logger.warning("youtube oembed failed (status %s)", r.status_code)
        raise YtError("lookup_failed", "YouTube could not check this video right now. Please try again.", 502)
    j = r.json() or {}
    return {"found": True, "embeddable": True, "title": j.get("title", ""), "channel_name": j.get("author_name", ""),
            "author_url": j.get("author_url", ""), "thumbnail_url": j.get("thumbnail_url", ""), "oembed": True,
            "privacy": "", "upload_status": "processed", "duration_seconds": None}


def lookup(video_id: str) -> dict:
    return fetch_api(video_id) if api_key() else fetch_oembed(video_id)


# ── verification ────────────────────────────────────────────────────────────────────────────────
def _classify(info: dict) -> tuple:
    """(availability, verified_by) for a lookup result. availability 'ok' only for a playable video of the official channel."""
    if not info.get("found"):
        return "unavailable", ""
    if info.get("privacy") == "private":
        return "private", ""
    if not info.get("embeddable", True):
        return "embed_disabled", ""
    if info.get("upload_status") and info.get("upload_status") not in ("processed",):
        return "processing", ""
    if info.get("oembed"):                                     # no key: name (+ handle when exposed) only
        if str(info.get("channel_name", "")).strip().lower() != channel_name().lower():
            return "wrong_channel", "name"
        url = str(info.get("author_url", "")).lower()
        if channel_handle() and "@" in url and channel_handle() not in url:
            return "wrong_channel", "name"
        return "ok", "name"
    cid = channel_id()
    if not cid or info.get("channel_id") != cid:
        return "wrong_channel", "id"
    return "ok", "id"


_MESSAGES = {
    "unavailable": ("not_found", "This video was not found. It may be deleted or the link is wrong.", 404),
    "private": ("private", "This video is private. Set it to Unlisted in YouTube Studio so the app can play it.", 400),
    "embed_disabled": ("embed_disabled", "Embedding is disabled for this video. Allow embedding in YouTube Studio.", 400),
    "processing": ("processing", "YouTube is still processing this video. Try again in a few minutes.", 400),
    "wrong_channel": ("wrong_channel", "This video does not belong to the official OffrO YouTube channel.", 400),
}


def verify(raw) -> dict:
    """Parse + read + classify. Raises YtError for anything not playable/official; returns the preview dict otherwise."""
    vid = parse_video_id(raw)
    if not vid:
        raise YtError("invalid_url", "Please paste a YouTube video link (watch, youtu.be, embed or shorts) or the 11-character video ID.")
    if api_key() and not channel_id():
        raise YtError("not_configured", "YouTube verification is not configured on this server (YOUTUBE_CHANNEL_ID).", 503)
    info = lookup(vid)
    avail, by = _classify(info)
    if avail != "ok":
        code, msg, status = _MESSAGES[avail]
        raise YtError(code, msg, status)
    dur = info.get("duration_seconds")
    if dur is not None and dur > max_seconds():
        raise YtError("too_long", "This video is %d seconds long. The maximum is %d seconds." % (dur, max_seconds()))
    out = {"video_id": vid, "url": canonical_url(vid), "title": clean_title(info.get("title", ""))[:200],
           "description": str(info.get("description", ""))[:1000],
           "thumbnail_url": _thumb(vid), "channel_id": info.get("channel_id", "") or "",
           "channel_name": str(info.get("channel_name", ""))[:100], "channel_verified_by": by,
           "duration_seconds": dur, "availability": "ok"}
    out["warnings"] = [] if dur is not None else ["Duration could not be verified (no YouTube API key configured)."]
    if by == "name":
        out["warnings"].append("Channel verified by name only (no YouTube API key configured).")
    return out


# ── environment rules ───────────────────────────────────────────────────────────────────────────
def environment() -> str:
    from services import app_environment as _env
    return _env.classification()


def check_environment_rules(title: str, approved: bool) -> str:
    """Returns the environment stamp, or raises YtError. The environment decides which database/backend the app talks to; it never changes the
    title. production: the admin must confirm 'approved for production'. unknown environment: refused (fail closed)."""
    env = environment()
    if env == "production":
        if not approved:
            raise YtError("approval_required", "Please confirm this video is approved for production.")
    elif env not in ("staging", "development", "test"):
        raise YtError("unknown_environment", "The server environment is not set (OFFRO_ENVIRONMENT), so videos cannot be added.", 503)
    return env


# ── storage ─────────────────────────────────────────────────────────────────────────────────────
def ensure_indexes_safe() -> bool:
    try:
        db[COLLECTION].create_index("video_id", unique=True, name="admin_video_unique_id")
        return True
    except Exception as e:                      # never block startup
        logger.warning("admin_videos index not created: %s", type(e).__name__)
        return False


def _as_list(v) -> list:
    if isinstance(v, list):
        return [x for x in v if isinstance(x, str)]
    return [v] if isinstance(v, str) and v else []


def banner_urls() -> list:
    doc = db.settings.find_one({"_type": "default_images"}, {CATEGORY: 1}) or {}
    return _as_list(doc.get(CATEGORY))


def in_banner_list(video_id: str) -> bool:
    return any(parse_video_id(u) == video_id and is_youtube_url(u) for u in banner_urls())


def is_duplicate(video_id: str) -> bool:
    """Already in the Merchant Banner list (any stored link form of the same video id)."""
    return in_banner_list(video_id)


def _append_url(url: str) -> None:
    doc = db.settings.find_one({"_type": "default_images"}, {CATEGORY: 1}) or {}
    cur = doc.get(CATEGORY, [])
    if isinstance(cur, str):                    # legacy single string -> array, same as the existing add path
        db.settings.update_one({"_type": "default_images"}, {"$set": {CATEGORY: [cur, url] if cur else [url]}}, upsert=True)
    else:
        db.settings.update_one({"_type": "default_images"}, {"$addToSet": {CATEGORY: url}}, upsert=True)


def view(d: dict) -> dict:
    """Dashboard-safe view of one record (no internal ids / actor ids)."""
    def iso(x):
        return x.isoformat() + "Z" if hasattr(x, "isoformat") else x
    return {"video_id": d.get("video_id"), "url": d.get("url"), "title": clean_title(d.get("title", "")), "thumbnail_url": d.get("thumbnail_url", ""),
            "channel_name": d.get("channel_name", ""), "channel_verified_by": d.get("channel_verified_by", ""),
            "duration_seconds": d.get("duration_seconds"), "availability": d.get("availability", "unchecked"),
            "environment": d.get("environment", ""), "approved_for_production": bool(d.get("approved_for_production")),
            "last_checked_at": iso(d.get("last_checked_at")), "created_at": iso(d.get("created_at")),
            "needs_recheck": _stale(d)}


def _stale(d: dict) -> bool:
    t = d.get("last_checked_at")
    return not isinstance(t, datetime) or (datetime.utcnow() - t).total_seconds() > RECHECK_AFTER_HOURS * 3600


def add_video(raw, countries: list, actor_id: str = "", approved: bool = False) -> dict:
    """Validate, record and append to the Default Merchant Banner list (live immediately, like every other entry there). Duplicate-proof:
    the unique video_id index plus a check of the existing Merchant Banner records."""
    ensure_indexes_safe()
    pv = verify(raw)
    vid = pv["video_id"]
    if is_duplicate(vid):
        raise YtError("duplicate", "This YouTube video is already in the Merchant Banner list.", 409)
    # an ORPHAN record (entry no longer in the list) must not block re-adding; a record younger than a minute may belong to a concurrent add
    db[COLLECTION].delete_one({"video_id": vid, "created_at": {"$lt": datetime.utcnow() - timedelta(seconds=60)}})
    env = check_environment_rules(pv["title"], approved)
    now = datetime.utcnow()
    doc = {"video_id": vid, "url": pv["url"], "provider": "youtube", "placement": "home_hero", "source": "manual",
           "title": pv["title"], "description": pv["description"], "thumbnail_url": pv["thumbnail_url"],
           "channel_id": pv["channel_id"], "channel_name": pv["channel_name"], "channel_verified_by": pv["channel_verified_by"],
           "duration_seconds": pv["duration_seconds"], "availability": "ok", "environment": env,
           "approved_for_production": bool(approved) if env == "production" else False,
           "approved_by": actor_id if (env == "production" and approved) else "",
           "approved_at": now if (env == "production" and approved) else None,
           "created_by": actor_id, "created_at": now, "updated_at": now, "last_checked_at": now}
    try:
        db[COLLECTION].insert_one(doc)
    except Exception as e:
        if type(e).__name__ == "DuplicateKeyError":
            raise YtError("duplicate", "This YouTube video is already in the Merchant Banner list.", 409)
        raise
    try:
        _append_url(pv["url"])
        if countries:
            from services import default_images as _di
            _di.set_mapping(CATEGORY, pv["url"], countries, actor_id)
    except Exception:
        db[COLLECTION].delete_one({"video_id": vid})      # never leave a half-added video
        raise
    return {**view(doc), "warnings": pv["warnings"], "countries": list(countries or [])}


def remove_record(url: str) -> None:
    """Called when the entry is removed from the list: drops the details record. Never touches YouTube."""
    vid = parse_video_id(url)
    if vid and is_youtube_url(url):
        db[COLLECTION].delete_one({"video_id": vid})


def recheck(video_id: str) -> dict:
    d = db[COLLECTION].find_one({"video_id": video_id})
    if not d:
        raise YtError("not_found", "That YouTube video is not in the list.", 404)
    info = lookup(video_id)                                    # YtError('lookup_failed') leaves the stored state unchanged
    avail, by = _classify(info)
    upd = {"availability": avail, "last_checked_at": datetime.utcnow(), "updated_at": datetime.utcnow()}
    if info.get("found"):
        for k_src, k_dst in (("title", "title"), ("channel_name", "channel_name"), ("duration_seconds", "duration_seconds")):
            if info.get(k_src) not in (None, ""):
                upd[k_dst] = clean_title(info[k_src]) if k_dst == "title" else info[k_src]
        if by:
            upd["channel_verified_by"] = by
    dur = upd.get("duration_seconds")
    if avail == "ok" and dur is not None and dur > max_seconds():
        upd["availability"] = "unavailable"            # now longer than the limit: hide until fixed
    db[COLLECTION].update_one({"video_id": video_id}, {"$set": upd})
    return view(db[COLLECTION].find_one({"video_id": video_id}))


def meta_by_url(urls: list) -> dict:
    """url -> dashboard view for the YouTube entries among `urls`."""
    out = {}
    for u in urls:
        if is_youtube_url(u):
            d = db[COLLECTION].find_one({"video_id": parse_video_id(u)})
            out[u] = view(d) if d else {"video_id": parse_video_id(u), "url": u, "title": "", "thumbnail_url": _thumb(parse_video_id(u)),
                                        "availability": "unchecked", "environment": "", "needs_recheck": True}
    return out


# ── customer API ────────────────────────────────────────────────────────────────────────────────
def has_youtube(urls) -> bool:
    return any(is_youtube_url(u) for u in _as_list(urls))


def public_split(urls) -> tuple:
    """(legacy list WITHOUT any YouTube link  -> old apps keep working,
        ordered media list WITH playable YouTube entries -> new apps)."""
    legacy, media = [], []
    for u in _as_list(urls):
        if is_youtube_url(u):
            d = db[COLLECTION].find_one({"video_id": parse_video_id(u)})
            if d and d.get("availability") == "ok":
                media.append({"type": "youtube", "url": u, "video_id": d["video_id"], "title": clean_title(d.get("title", "")),
                              "thumbnail_url": d.get("thumbnail_url") or _thumb(d["video_id"]),
                              "duration_seconds": d.get("duration_seconds")})
        else:
            legacy.append(u)
            media.append({"type": "media", "url": u})
    return legacy, media
