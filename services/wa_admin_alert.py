"""services/wa_admin_alert.py - an incoming WhatsApp message to the OffrO Business number -> ONE push notification (FCM) to the designated
administrator's own phone, through the existing FCM sender (services.fcm_push).

Strictly this and nothing else:
  * Push only. No WhatsApp message, template, reply or broadcast is ever sent by this module; no dashboard inbox; no notification history.
  * Hooks into the webhook through its own documented extension point (_MESSAGE_HANDLERS); routers/webhook.py, Live Chat, consent handling and the
    existing welcome reply are not modified and not affected.
  * Disabled until BOTH are set: WA_ADMIN_NOTIFY_PHONES (the admin's OffrO app login phone, comma-separated for more than one) and
    WA_ADMIN_NOTIFY_ENABLED=true. Nothing runs, and nothing is written, otherwise.
  * Once per WhatsApp message: the only thing stored is a SHA-256 fingerprint of the message id + a timestamp (unique index, auto-deleted after
    8 days via a TTL index - longer than Meta retries a webhook), written before the push, so Meta's retries cannot repeat a notification.
    It holds no message text, name, phone number or status.
  * Never raises into the webhook; logs carry only a message fingerprint and counts.
"""
import hashlib
import logging
import os
from datetime import datetime
from typing import List, Optional

from database import db

logger = logging.getLogger("offro.wa_admin_alert")

COLLECTION = "wa_admin_alerts"
PREVIEW_CHARS = 90
TTL_SECONDS = 8 * 24 * 3600
TITLE = "New WhatsApp Message"
_TYPE_LABEL = {"image": "[Photo]", "video": "[Video]", "audio": "[Voice message]", "document": "[Document]", "sticker": "[Sticker]",
               "location": "[Location]", "contacts": "[Contact]", "reaction": "[Reaction]", "button": "[Button reply]",
               "interactive": "[Reply]", "order": "[Order]"}


def recipient_phones() -> List[str]:
    return [p.strip() for p in os.environ.get("WA_ADMIN_NOTIFY_PHONES", "").split(",") if p.strip()]


def enabled() -> bool:
    return os.environ.get("WA_ADMIN_NOTIFY_ENABLED", "").strip().lower() == "true" and bool(recipient_phones())


def preview(msg_type: str, text: str) -> str:
    t = " ".join(str(text or "").split())
    if msg_type == "text" and t:
        return t if len(t) <= PREVIEW_CHARS else t[:PREVIEW_CHARS].rstrip() + "..."
    return _TYPE_LABEL.get(str(msg_type or ""), "[Message]")


def _who(name: str, sender: str) -> str:
    n = str(name or "").strip()
    if n and n.lower() != "unknown":
        return n
    s = "".join(ch for ch in str(sender or "") if ch.isdigit())
    return ("+" + s) if s else "a customer"


def _tokens() -> List[str]:
    """FCM tokens of the designated administrator accounts (deduplicated)."""
    from routers.users import _phone_variants
    out: List[str] = []
    for phone in recipient_phones():
        try:
            v = _phone_variants(phone)
            acct = (db.accounts.find_one({"phone": {"$in": v}, "fcm_token": {"$nin": [None, ""]}}, {"fcm_token": 1})
                    or db.users.find_one({"phone": {"$in": v}, "fcm_token": {"$nin": [None, ""]}}, {"fcm_token": 1}))
            tok = str((acct or {}).get("fcm_token") or "").strip()
            if tok and tok not in out:
                out.append(tok)
        except Exception as e:
            logger.warning("[WA-ADMIN-ALERT] recipient lookup failed (%s)", type(e).__name__)
    return out


def _fingerprint(msg_id: str) -> str:
    return hashlib.sha256(str(msg_id).encode("utf-8")).hexdigest()


def _claim(msg_id: str) -> bool:
    """True only for the first caller for this WhatsApp message id (fingerprint stored; TTL 8 days)."""
    try:
        db[COLLECTION].create_index("fp", unique=True, name="wa_admin_alert_fp")
        db[COLLECTION].create_index("created_at", expireAfterSeconds=TTL_SECONDS, name="wa_admin_alert_ttl")
    except Exception:
        pass
    try:
        db[COLLECTION].insert_one({"fp": _fingerprint(msg_id), "created_at": datetime.utcnow()})
        return True
    except Exception:           # duplicate key (already notified) - or the store is down: never risk a second notification
        return False


def register() -> bool:
    """Adds the handler to the webhook's extension point once. Safe to call repeatedly. Returns True if it was added now."""
    from routers import webhook
    if on_incoming_message in webhook._MESSAGE_HANDLERS:
        return False
    webhook._MESSAGE_HANDLERS.append(on_incoming_message)
    return True


def on_incoming_message(sender: str = "", name: str = "", msg_type: str = "", text: str = "", msg_id: str = "",
                        timestamp: str = "", phone_number_id: str = "", raw: Optional[dict] = None, **_ignored) -> Optional[str]:
    """Message handler registered with routers.webhook._MESSAGE_HANDLERS. Returns a short status string (for tests); never raises."""
    try:
        if not enabled() or not msg_id:
            return "disabled" if not enabled() else "no_message_id"
        from services import fcm_push
        from services.wa_webhook_diag import msg_ref
        if not _claim(msg_id):
            logger.info("[WA-ADMIN-ALERT] duplicate ignored ref=%s", msg_ref(msg_id))
            return "duplicate"
        if not fcm_push.configured():
            logger.warning("[WA-ADMIN-ALERT] FCM is not configured - no push sent ref=%s", msg_ref(msg_id))
            return "not_configured"
        tokens = _tokens()
        if not tokens:
            logger.warning("[WA-ADMIN-ALERT] no registered device for the designated admin - no push sent ref=%s", msg_ref(msg_id))
            return "no_device"
        body = "New message from %s\n%s" % (_who(name, sender), preview(msg_type, text))
        sent = failed = 0
        for tok in tokens:
            r = fcm_push.send_to_token(tok, TITLE, body, {"type": "wa_message", "screen": "notifications", "received_at": str(timestamp or "")},
                                       collapse_key="wa_" + msg_ref(msg_id))
            if r.get("ok"):
                sent += 1
            else:
                failed += 1
        logger.info("[WA-ADMIN-ALERT] ref=%s sent=%d failed=%d", msg_ref(msg_id), sent, failed)
        return "sent" if sent else "failed"
    except Exception as e:
        logger.error("[WA-ADMIN-ALERT] failed (%s)", type(e).__name__)
        return "error"
