"""services/fcm_push.py - ONE small FCM v1 sender for server-initiated pushes to a single device token.

It reuses the existing service-account token code (services.autopay._fcm_access_token) and the same message shape the app already
understands (channel `offro_high_importance`, `data.title/body/type/screen`). Unlike autopay.push_to_merchant it reports a RESULT
(ok / error class / whether a retry makes sense) and it supports a collapse key, so a duplicate delivery of the same reminder is
collapsed by the device instead of shown twice. The FCM token and the service account are never logged or returned.
"""
import json
import logging
import os
import time
import urllib.error
import urllib.request as ureq
from typing import Optional

logger = logging.getLogger("offro.fcm_push")

_TOKEN = {"value": None, "project": None, "exp": 0.0}

# FCM error statuses that will never succeed for this token: retrying is pointless.
PERMANENT = {"UNREGISTERED", "INVALID_ARGUMENT", "SENDER_ID_MISMATCH", "NOT_FOUND"}


def configured() -> bool:
    return bool(os.environ.get("FIREBASE_SERVICE_ACCOUNT_JSON", "").strip())


def _access():
    from services.autopay import _fcm_access_token
    now = time.time()
    if _TOKEN["value"] and _TOKEN["exp"] > now + 120:
        return _TOKEN["value"], _TOKEN["project"]
    tok, project = _fcm_access_token(os.environ["FIREBASE_SERVICE_ACCOUNT_JSON"].strip(), os.environ.get("FIREBASE_PROJECT_ID", "").strip())
    _TOKEN.update(value=tok, project=project, exp=now + 3000)
    return tok, project


def build_message(token: str, title: str, body: str, data: dict, collapse_key: Optional[str] = None) -> dict:
    android = {"priority": "high", "notification": {"channel_id": "offro_high_importance", "sound": "default"}}
    apns = {"payload": {"aps": {"alert": {"title": title, "body": body}, "sound": "default"}}}
    if collapse_key:
        android["collapse_key"] = collapse_key
        apns["headers"] = {"apns-collapse-id": collapse_key[:60]}
    payload = {"title": title, "body": body, **{str(k): str(v) for k, v in (data or {}).items()}}
    return {"message": {"token": token, "notification": {"title": title, "body": body}, "android": android, "apns": apns, "data": payload}}


def send_to_token(token: str, title: str, body: str, data: Optional[dict] = None, collapse_key: Optional[str] = None) -> dict:
    """-> {"ok": bool, "error_class": str, "permanent": bool}. Never raises."""
    try:
        if not configured():
            return {"ok": False, "error_class": "NOT_CONFIGURED", "permanent": False}
        access, project = _access()
        msg = build_message(token, title, body, data or {}, collapse_key)
        req = ureq.Request(f"https://fcm.googleapis.com/v1/projects/{project}/messages:send", data=json.dumps(msg).encode(),
                           headers={"Authorization": f"Bearer {access}", "Content-Type": "application/json"})
        with ureq.urlopen(req, timeout=12):
            pass
        return {"ok": True, "error_class": "", "permanent": False}
    except urllib.error.HTTPError as e:
        status = ""
        try:
            status = str((json.loads(e.read().decode("utf-8", "replace")).get("error") or {}).get("status") or "")
        except Exception:
            pass
        status = status or f"HTTP_{e.code}"
        return {"ok": False, "error_class": status[:40], "permanent": status in PERMANENT}
    except Exception as e:                                   # network, auth, parse: class name only, never the message (may hold secrets)
        logger.warning("fcm send failed (%s)", type(e).__name__)
        return {"ok": False, "error_class": type(e).__name__[:40], "permanent": False}
