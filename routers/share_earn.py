"""routers/share_earn.py - OffrO Share & Earn (Phase 1) HTTP API. Logic lives in services/share_earn.py.

  Customer (signed in)   GET  /user/share-earn            campaign for the customer's country + own counters + referral link
                         POST /user/share-earn/share      record one successful share action (idempotent per share_id)
  Public                 POST /share-earn/claim           present a referral code / first link open (no account yet); locks the config
                         GET  /share-earn/image/{ISO}     the campaign promotional image for a country
  Admin (Super Admin)    GET  /admin/share-earn/config            all five countries
                         PUT  /admin/share-earn/config/{ISO}      change one country (audited)
                         GET  /admin/share-earn/report            country performance + referral rows (recipient phones masked)

The app is never trusted: it can report a share and present a code, nothing else. Points, eligibility and counts are decided here.
"""
import os

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from routers.dashboard_auth import get_current_dashboard_user
from routers.users import get_current_user
from services import app_environment as _env
from services import security_audit as _audit
from services import share_earn as SE

user_router = APIRouter(prefix="/user/share-earn", tags=["Share & Earn"])
public_router = APIRouter(prefix="/share-earn", tags=["Share & Earn"])
admin_router = APIRouter(prefix="/share-earn", tags=["Share & Earn (admin)"])        # included with prefix /admin

PRODUCTION_LINK_BASE = "https://theoffro.com"
MODULE = "Rewards"


def referral_link(code: str) -> str:
    """The shared URL. Production: https://theoffro.com/open?ref=CODE (verified App Link / Universal Link). Staging: the staging host's
    /share-earn/join?ref=CODE, because the security middleware deliberately keeps /open closed on staging hosts."""
    base = link_base()
    return f"{base}/open?ref={code}" if base == PRODUCTION_LINK_BASE else f"{base}/share-earn/join?ref={code}"


def staging_branded_base() -> str:
    """Optional branded host for STAGING links (env SHARE_EARN_STAGING_LINK_BASE, e.g. https://staging.theoffro.com), so testers do not see the
    Railway URL. Accepted only when it is https, has no path/credentials/port, and its first label contains "staging" (the security middleware
    then treats it as a staging host); the production host can never be used here. Anything else is ignored."""
    raw = (os.getenv("SHARE_EARN_STAGING_LINK_BASE", "") or "").strip().rstrip("/")
    if not raw:
        return ""
    try:
        from urllib.parse import urlsplit
        u = urlsplit(raw)
        host = (u.hostname or "").lower()
        if (u.scheme != "https" or u.username or u.password or u.port or u.path or u.query or u.fragment or not host
                or "staging" not in host.split(".")[0] or host == "theoffro.com"):
            return ""
        return "https://" + host
    except Exception:
        return ""


def link_base() -> str:
    """The host in the shared link. Production keeps the verified universal-link domain; the Staging service shares its own public
    domain so a staging test never sends anyone to a production page. Decided by the same fail-closed environment check the translation
    module uses, never by the request."""
    try:
        if _env.status().get("classification") == "staging":
            branded = staging_branded_base()
            if branded:
                return branded
            domain = (os.getenv("RAILWAY_PUBLIC_DOMAIN", "") or "").strip().strip("/")
            if domain and "theoffro.com" not in domain.lower():
                return "https://" + domain
    except Exception:
        pass
    return PRODUCTION_LINK_BASE


def _fail(e: SE.ShareEarnError):
    raise HTTPException(status_code=e.status, detail={"code": e.code, "message": e.message})


# ── customer ────────────────────────────────────────────────────────────────────────────────────────────────────
@user_router.get("")
def my_share_earn(user=Depends(get_current_user)):
    try:
        return SE.customer_view(user, referral_link)
    except SE.ShareEarnError as e:
        _fail(e)


@user_router.get("/activity")
def my_activity(user=Depends(get_current_user)):
    """The customer's OWN Share & Earn counts and reward credits (no recipient details; separate from QR scans and vouchers)."""
    return SE.activity(user)


@user_router.post("/share")
def my_share(data: dict, user=Depends(get_current_user)):
    try:
        res = SE.record_share(user, (data or {}).get("share_id"))
    except SE.ShareEarnError as e:
        _fail(e)
    view = SE.customer_view(user, referral_link)
    return {"recorded": res["recorded"], "shared": res["shared"], "registered": view.get("registered", 0),
            "limit_reached": view.get("limit_reached", False)}


# ── public ──────────────────────────────────────────────────────────────────────────────────────────────────────
@public_router.post("/claim")
def claim(data: dict):
    data = data or {}
    c = SE.create_claim(data.get("code"), install_id=data.get("install_id"), opened_at=data.get("opened_at"))
    if not c:
        return {"valid": False}
    return {"valid": True, "claim_id": c["claim_id"], "expires_at": SE._iso(c["expires_at"])}       # nothing about the referrer is revealed


@public_router.get("/image/{iso}")
def campaign_image(iso: str):
    try:
        img = SE.get_image(iso)
    except SE.ShareEarnError as e:
        _fail(e)
    if not img:
        raise HTTPException(status_code=404, detail="No image")
    return Response(content=img[0], media_type=img[1], headers={"Cache-Control": "public, max-age=300"})


# ── admin ───────────────────────────────────────────────────────────────────────────────────────────────────────
def is_system_super_admin(user: dict) -> bool:
    role = user.get("role") if isinstance(user.get("role"), dict) else {}
    return role.get("role_name") == "Super Admin" and role.get("is_system_role") is True


def super_admin_only(request: Request, user: dict = Depends(get_current_dashboard_user)) -> dict:
    if not is_system_super_admin(user):
        _audit.record(f"denied:share_earn:{request.url.path[-40:]}", _audit.admin_ref(user), "denied", module=MODULE)
        raise HTTPException(status_code=403, detail={"code": "forbidden", "message": "Super Admin only"})
    return user


def _ip(request: Request) -> str:
    try:
        from routers.dashboard_auth import _client_ip
        return _client_ip(request)
    except Exception:
        return "unknown"


@admin_router.get("/config")
def admin_config(user=Depends(super_admin_only)):
    return {"countries": [SE.get_config(iso) for iso in SE.supported()], "link_base": link_base(), "window_days": SE.WINDOW_DAYS}


@admin_router.put("/config/{iso}")
def admin_save_config(iso: str, data: dict, request: Request, user=Depends(super_admin_only)):
    ref = _audit.admin_ref(user)
    try:
        code = SE._norm_iso(iso)
        SE.clean_config_update(data)                      # validate BEFORE anything is audited or written
        # The change is refused unless its audit record can be stored (strict): settings never change unaudited.
        _audit.record("share_earn_config_update", ref, "started", module=MODULE, target={"type": "country", "id": code},
                      details={"fields": sorted(k for k in (data or {}) if k != "share_image")}, ip=_ip(request), strict=True)
        res = SE.save_config(code, data, admin_ref=ref.get("name") or ref.get("id"))
    except SE.ShareEarnError as e:
        _fail(e)
    except _audit.AuditWriteError:
        raise HTTPException(status_code=503, detail={"code": "audit_unavailable", "message": "The change was not made because it could not be audited"})
    _audit.record("share_earn_config_update", ref, "ok", module=MODULE, target={"type": "country", "id": code},
                  details={"changed": res.get("changed")}, ip=_ip(request))
    return res


@admin_router.get("/report")
def admin_report(country: str = "", limit: int = 200, user=Depends(super_admin_only)):
    if country:
        try:
            SE._norm_iso(country)
        except SE.ShareEarnError as e:
            _fail(e)
    return SE.report(country, limit)
