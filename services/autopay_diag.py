"""AutoPay diagnostics (diagnostic-only: no payment business logic lives here).

Everything returned to the app or written to a log passes through sanitize(): keys, secrets, signatures, phone numbers, e-mails and full
Razorpay ids never leave the server. The Razorpay MODE is derived from the PREFIX of the configured key id (rzp_test_ / rzp_live_) - the key
itself is never exposed. Authorisation is server-side (env allow-list), so one APK serves Test and Live backends."""
import os
import re
import uuid
from typing import Optional

import requests

_CORR_RE = re.compile(r"^[A-Za-z0-9._-]{8,48}$")
_ID_RE = re.compile(r"\b(pay|sub|plan|inv|order|cust|acc|evt)_[A-Za-z0-9]{6,}\b")
_KEY_RE = re.compile(r"\brzp_(?:live|test)_[A-Za-z0-9]+\b|\bwhsec_[A-Za-z0-9]+\b")
_HEX_RE = re.compile(r"\b[a-fA-F0-9]{32,}\b")
_MAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_PHONE_RE = re.compile(r"(?<![\w])\+?\d[\d\s-]{7,}\d(?![\w])")
_BEARER_RE = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}")


_SECRETS: set = set()


def register_secrets(*values) -> None:
    """The exact configured key id / secret / webhook secret: removed from ANY text that is logged or returned, wherever it appears."""
    for v in values:
        if isinstance(v, str) and len(v) >= 6:
            _SECRETS.add(v)


def new_corr() -> str:
    return "ap-" + uuid.uuid4().hex[:16]


def clean_corr(v) -> str:
    """A client-supplied correlation id is accepted only if it is short and plain; otherwise a new one is made."""
    return v if isinstance(v, str) and _CORR_RE.match(v) else new_corr()


def mask_id(v) -> Optional[str]:
    """pay_ABCDEF123456 -> pay_...3456 (type prefix + last 4): enough to match logs, useless as a credential."""
    if not isinstance(v, str) or not v:
        return None
    m = re.match(r"^([a-z]+)_(.+)$", v)
    return f"{m.group(1)}_...{m.group(2)[-4:]}" if m else "..." + v[-4:]


def sanitize(text, limit: int = 200) -> str:
    s = "" if text is None else str(text)
    for sec in _SECRETS:
        s = s.replace(sec, "[secret]")
    s = _KEY_RE.sub("[key]", s)
    s = _BEARER_RE.sub("[auth]", s)
    s = _MAIL_RE.sub("[email]", s)
    s = _ID_RE.sub(lambda m: mask_id(m.group(0)), s)
    s = _HEX_RE.sub("[hex]", s)
    s = _PHONE_RE.sub("[number]", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:limit]


def mode(key_id) -> str:
    k = str(key_id or "")
    return "LIVE" if k.startswith("rzp_live_") else "TEST" if k.startswith("rzp_test_") else "UNKNOWN"


def environment() -> str:
    return sanitize(os.environ.get("RAILWAY_ENVIRONMENT_NAME") or os.environ.get("RAILWAY_ENVIRONMENT") or os.environ.get("APP_ENV") or "unknown", 40)


def _flag(name) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes")


def authorised(merchant: dict, merchant_id) -> bool:
    """Diagnostics are for named testing accounts only (AUTOPAY_DIAG_MERCHANT_IDS / AUTOPAY_DIAG_PHONES, comma separated) or, on a
    throw-away staging environment, AUTOPAY_DIAG_ALL=1. Nothing configured = nobody is authorised."""
    if _flag("AUTOPAY_DIAG_ALL"):
        return True
    ids = {x.strip() for x in os.environ.get("AUTOPAY_DIAG_MERCHANT_IDS", "").split(",") if x.strip()}
    phones = {re.sub(r"\D", "", x) for x in os.environ.get("AUTOPAY_DIAG_PHONES", "").split(",") if x.strip()}
    if str(merchant_id) in ids:
        return True
    ph = re.sub(r"\D", "", str((merchant or {}).get("phone") or ""))
    return bool(ph) and any(ph == p or (len(p) >= 10 and ph.endswith(p[-10:])) for p in phones)


def classify(e) -> dict:
    """Turns ANY exception from a Razorpay call into a safe, stable record. outcome: 'failed' (Razorpay certainly did not act),
    'unknown' (the request may have reached Razorpay - never assume either way)."""
    resp = getattr(e, "response", None)
    http = getattr(resp, "status_code", None)
    rcode = rdesc = None
    try:
        err = (resp.json() or {}).get("error") or {}
        rcode, rdesc = sanitize(err.get("code"), 40) or None, sanitize(err.get("description")) or None
    except Exception:
        pass
    low = (rdesc or "").lower()
    if isinstance(e, requests.exceptions.SSLError):
        code, outcome = "tls_certificate_error", "failed"
    elif isinstance(e, requests.exceptions.ConnectTimeout):
        code, outcome = "connect_timeout", "failed"
    elif isinstance(e, requests.exceptions.ReadTimeout) or isinstance(e, requests.exceptions.Timeout):
        code, outcome = "read_timeout", "unknown"
    elif isinstance(e, requests.exceptions.ConnectionError):
        code, outcome = "network_unreachable", "unknown"
    elif http is None:
        code, outcome = "unexpected_error", "unknown"
    elif http == 401:
        code, outcome = "razorpay_auth_failed", "failed"
    elif http == 403 or any(w in low for w in ("not enabled", "not activated", "not allowed", "permission", "feature", "not authori")):
        code, outcome = "razorpay_capability_denied", "failed"
    elif http in (400, 404) and any(w in low for w in ("does not exist", "not found", "invalid id", "id provided")):
        code, outcome = "razorpay_id_not_found", "failed"
    elif http == 429:
        code, outcome = "razorpay_rate_limited", "failed"
    elif http >= 500:
        code, outcome = "razorpay_server_error", "unknown"
    elif 400 <= http < 500:
        code, outcome = "razorpay_bad_request", "failed"
    else:
        code, outcome = "razorpay_error", "unknown"
    return {"code": code, "outcome": outcome, "razorpay_http": http, "razorpay_code": rcode, "razorpay_description": rdesc,
            "exception": type(e).__name__}


def build_diag(*, corr, stage, code, http, description="", key_id=None, outcome="failed", extra=None) -> dict:
    d = {"corr": corr, "stage": stage, "code": code, "http": http, "description": sanitize(description), "outcome": outcome, "mode": mode(key_id)}
    for k, v in (extra or {}).items():
        if v is not None:
            d[k] = sanitize(v, 240) if isinstance(v, str) else v
    return d


# ── per-attempt tracing of the Razorpay transport (diagnostic copy of routers.merchant_app._razorpay_request) ───────────
import time as _time


def traced_request(req_fn, host, ips, method, path, auth, json_data, trace, timeout=8):
    """BEHAVIOURALLY IDENTICAL to routers.merchant_app._razorpay_request (same three URLs in the same order, same arguments, same 'try the
    next one on ANY exception', same 'raise the last error' at the end) - the ONLY addition is that every attempt is recorded in [trace]:
    which target (dns / ip1 / ip2), whether Razorpay answered, its HTTP status and PUBLIC error code / description, the exception class
    and the duration. Nothing sensitive is recorded (no URL, header, body or credential)."""
    urls = [("dns", f"https://{host}{path}"), ("ip1", f"https://{ips[0]}{path}"), ("ip2", f"https://{ips[1]}{path}")]
    last_err = None
    for name, url in urls:
        t0 = _time.monotonic()
        try:
            if name != "dns":
                resp = req_fn(method, url, auth=auth, json=json_data, headers={"Host": host}, timeout=timeout, verify=False)
            else:
                resp = req_fn(method, url, auth=auth, json=json_data, timeout=timeout)
            resp.raise_for_status()
            trace.append({"target": name, "ok": True, "http": getattr(resp, "status_code", None), "ms": int((_time.monotonic() - t0) * 1000)})
            return resp
        except Exception as e:
            c = classify(e)
            trace.append({"target": name, "ok": False, "http": c["razorpay_http"], "code": c["code"], "outcome": c["outcome"],
                          "razorpay_code": c["razorpay_code"], "razorpay_description": c["razorpay_description"], "exception": c["exception"],
                          "answered_by_razorpay": c["razorpay_http"] is not None, "ms": int((_time.monotonic() - t0) * 1000)})
            last_err = e
            continue
    raise last_err


def first_razorpay_answer(trace):
    """The first attempt in which Razorpay itself ANSWERED with an HTTP error (the real reason), else None."""
    return next((a for a in trace or [] if not a.get("ok") and a.get("answered_by_razorpay")), None)
