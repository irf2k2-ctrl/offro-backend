"""services/app_version_policy.py - mandatory app-update policy (Android and iOS are separate).

There is NO optional-update mode: a policy either enforces a minimum version (the app shows a blocking "Update Required" screen) or it
does nothing. The mobile app reads the public policy and decides locally; if the policy cannot be read it fails OPEN.

Storage: collection `app_version_policy`, one document per platform (`_id` = "android" | "ios"); history in
`app_version_policy_audit`. Versions compare NUMERICALLY (1.1.10 > 1.1.9), never as text.
"""
import re
from datetime import datetime

from database import db

POLICY = "app_version_policy"
AUDIT = "app_version_policy_audit"
PLATFORMS = ("android", "ios")
_VER = re.compile(r"^\d{1,4}(\.\d{1,4}){1,3}$")
MAX_BUILD = 9_999_999
MAX_MESSAGE = 300
DEFAULT_MESSAGE = "A newer version of OffrO is required. Please update to continue."
_HOSTS = {"android": ("play.google.com",), "ios": ("apps.apple.com", "itunes.apple.com")}


class PolicyError(Exception):
    def __init__(self, code, message, status=400):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


def version_tuple(v):
    """'1.1.10' -> (1, 1, 10, 0); None when it is not a plain dotted number. Missing parts count as 0 (1.1 == 1.1.0)."""
    if not isinstance(v, str) or not _VER.match(v.strip()):
        return None
    parts = [int(x) for x in v.strip().split(".")]
    return tuple(parts + [0] * (4 - len(parts)))


def is_blocked(policy, version, build):
    """Pure decision used by tests and mirrored by the app: True when enforcement is on and (version, build) is below the minimum."""
    if not policy or policy.get("enforce") is not True:
        return False
    cur, mn = version_tuple(version), version_tuple(policy.get("min_version"))
    if cur is None or mn is None:
        return False                                   # an unreadable version never locks anyone out
    if cur != mn:
        return cur < mn
    return int(build or 0) < int(policy.get("min_build") or 0)


def _blank(platform):
    return {"platform": platform, "latest_version": "", "latest_build": 0, "min_version": "", "min_build": 0,
            "store_url": "", "message": DEFAULT_MESSAGE, "enforce": False, "updated_at": None, "updated_by": None}


def _clean(doc, platform):
    out = _blank(platform)
    if doc:
        for k in ("latest_version", "latest_build", "min_version", "min_build", "store_url", "message", "enforce"):
            if k in doc:
                out[k] = doc[k]
        out["updated_at"] = doc.get("updated_at")
        out["updated_by"] = doc.get("updated_by")
    return out


def read(platform):
    return _clean(db[POLICY].find_one({"_id": platform}), platform)


def read_all():
    return {p: read(p) for p in PLATFORMS}


def public_view(platform):
    """Only what the app needs. No admin names, no latest-version bookkeeping, no history."""
    p = read(platform)
    return {"platform": platform, "enforce": bool(p["enforce"]), "min_version": p["min_version"], "min_build": p["min_build"],
            "store_url": p["store_url"], "message": p["message"] or DEFAULT_MESSAGE}


def _int(v, field):
    if isinstance(v, bool) or v in (None, ""):
        return 0
    try:
        n = int(str(v).strip())
    except Exception:
        raise PolicyError("invalid_" + field, "%s must be a whole number." % field.replace("_", " ").capitalize())
    if n < 0 or n > MAX_BUILD:
        raise PolicyError("invalid_" + field, "%s must be between 0 and %d." % (field.replace("_", " ").capitalize(), MAX_BUILD))
    return n


def _ver(v, field, required=False):
    s = (v or "").strip() if isinstance(v, str) or v is None else None
    if s is None:
        raise PolicyError("invalid_" + field, "Enter the version like 1.1.7.")
    if not s:
        if required:
            raise PolicyError("invalid_" + field, "%s is required." % field.replace("_", " ").capitalize())
        return ""
    if version_tuple(s) is None:
        raise PolicyError("invalid_" + field, "%s must look like 1.1.7 (numbers separated by dots)." % field.replace("_", " ").capitalize())
    return s


def validate(platform, data, current):
    """Returns the full new policy (without audit fields). Raises PolicyError. `current` is the stored policy."""
    if platform not in PLATFORMS:
        raise PolicyError("invalid_platform", "Platform must be android or ios.")
    if not isinstance(data, dict):
        raise PolicyError("invalid_body", "Invalid request.")
    allowed = {"latest_version", "latest_build", "min_version", "min_build", "store_url", "message", "enforce", "store_confirmed"}
    if set(data) - allowed:
        raise PolicyError("invalid_body", "Unknown field: %s" % sorted(set(data) - allowed)[0])
    enforce = data.get("enforce")
    if not isinstance(enforce, bool):
        raise PolicyError("invalid_enforce", "Enforcement must be on or off.")
    new = {
        "platform": platform,
        "latest_version": _ver(data.get("latest_version"), "latest_version"),
        "latest_build": _int(data.get("latest_build"), "latest_build"),
        "min_version": _ver(data.get("min_version"), "min_version", required=enforce),
        "min_build": _int(data.get("min_build"), "min_build"),
        "enforce": enforce,
    }
    url = (data.get("store_url") or "").strip() if isinstance(data.get("store_url") or "", str) else None
    if url is None:
        raise PolicyError("invalid_store_url", "Enter the store link.")
    if url:
        m = re.match(r"^https://([^/\s?#]+)(/[^\s]*)?$", url)
        if not m or m.group(1).lower() not in _HOSTS[platform]:
            raise PolicyError("invalid_store_url", "The store link must be an https link on %s." % " or ".join(_HOSTS[platform]))
        if len(url) > 500:
            raise PolicyError("invalid_store_url", "The store link is too long.")
    elif enforce:
        raise PolicyError("store_url_required", "Enter the store link before turning mandatory updates on.")
    new["store_url"] = url
    msg = data.get("message")
    msg = DEFAULT_MESSAGE if msg is None else msg
    if not isinstance(msg, str):
        raise PolicyError("invalid_message", "The message must be text.")
    msg = re.sub(r"\s+", " ", msg).strip() or DEFAULT_MESSAGE
    if len(msg) > MAX_MESSAGE or any(ord(c) < 32 for c in msg):
        raise PolicyError("invalid_message", "The message can have at most %d characters." % MAX_MESSAGE)
    new["message"] = msg
    # Safeguard: never require a version that is not published yet. The minimum cannot be above the latest published version.
    if enforce:
        if not new["latest_version"]:
            raise PolicyError("latest_required", "Enter the latest published version before turning mandatory updates on.")
        mn, lt = version_tuple(new["min_version"]), version_tuple(new["latest_version"])
        if mn > lt or (mn == lt and new["min_build"] > new["latest_build"]):
            raise PolicyError("min_above_latest", "The minimum version/build cannot be higher than the latest published version/build. "
                                                  "Publish it in the store first.")
        raised = (version_tuple(current.get("min_version")) or (0,)) < mn or \
                 (version_tuple(current.get("min_version")) == mn and int(current.get("min_build") or 0) < new["min_build"]) or not current.get("enforce")
        if raised and data.get("store_confirmed") is not True:
            raise PolicyError("store_not_confirmed", "Confirm that this version is live in the store before enforcing it.")
    return new


_TRACK = ("latest_version", "latest_build", "min_version", "min_build", "store_url", "message", "enforce")


def save(platform, data, admin):
    """Validate, write the audit entry FIRST (the change is refused if it cannot be recorded), then apply. Returns (policy, changed)."""
    current = read(platform)
    new = validate(platform, data, current)
    before = {k: current[k] for k in _TRACK}
    after = {k: new[k] for k in _TRACK}
    if before == after:
        return current, False
    now = datetime.utcnow()
    entry = {"platform": platform, "at": now, "admin": admin, "before": before, "after": after,
             "changed": sorted(k for k in _TRACK if before[k] != after[k])}
    aid = db[AUDIT].insert_one(entry).inserted_id
    try:
        db[POLICY].update_one({"_id": platform}, {"$set": {**after, "platform": platform, "updated_at": now, "updated_by": admin}}, upsert=True)
    except Exception:
        db[AUDIT].delete_one({"_id": aid})
        raise
    return read(platform), True


def history(platform=None, limit=50):
    q = {"platform": platform} if platform in PLATFORMS else {}
    out = []
    for e in db[AUDIT].find(q).sort("at", -1).limit(max(1, min(int(limit), 200))):
        e["id"] = str(e.pop("_id"))
        e["at"] = e["at"].isoformat() + "Z" if isinstance(e.get("at"), datetime) else e.get("at")
        out.append(e)
    return out
