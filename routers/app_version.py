"""routers/app_version.py - mandatory app-update policy.

  GET  /app-version/policy?platform=android|ios        PUBLIC, read-only: what the app needs (no admin data). Never cached.
  GET  /admin/app-version                              Settings: view   - both platforms (+ who/when last changed)
  PUT  /admin/app-version/{platform}                   Settings: edit   - save one platform (audited; android and ios independent)
  GET  /admin/app-version/audit?platform=              Settings: view   - change history

There is no optional-update mode anywhere: a policy either enforces a minimum or does nothing.
"""
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse

from routers.admin import _check_perm, get_current_admin
from services import app_version_policy as AV

public_router = APIRouter(tags=["App version (public)"])
router = APIRouter(prefix="/app-version", tags=["App version (admin)"])


def _ref(a: dict) -> dict:
    return {"id": str(a.get("_id", "")),
            "name": str(a.get("full_name") or a.get("name") or a.get("email") or a.get("mobile") or "admin")[:80],
            "role": str(a.get("role_name") or "")[:40]}


@public_router.get("/app-version/policy")
def public_policy(platform: str = Query(...)):
    p = (platform or "").strip().lower()
    if p not in AV.PLATFORMS:
        raise HTTPException(400, "platform must be android or ios")
    try:
        body = AV.public_view(p)
    except Exception:
        # the app treats any failure as "no policy" (fails open); say so plainly instead of guessing
        raise HTTPException(503, "Policy temporarily unavailable")
    return JSONResponse(body, headers={"Cache-Control": "no-store"})


@router.get("")
def get_all(a=Depends(get_current_admin)):
    _check_perm(a, "Settings", "view")
    out = AV.read_all()
    for v in out.values():
        if v.get("updated_at"):
            v["updated_at"] = v["updated_at"].isoformat() + "Z"
    return out


@router.put("/{platform}")
def save(platform: str, data: dict, a=Depends(get_current_admin)):
    _check_perm(a, "Settings", "edit")
    platform = (platform or "").lower()
    try:
        policy, changed = AV.save(platform, data, _ref(a))
    except AV.PolicyError as e:
        raise HTTPException(e.status, {"code": e.code, "message": e.message})
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503, "The setting could not be saved. Nothing was changed.")
    if policy.get("updated_at"):
        policy["updated_at"] = policy["updated_at"].isoformat() + "Z"
    return {"ok": True, "changed": changed, "policy": policy}


@router.get("/audit")
def audit(platform: str = "", limit: int = Query(50, ge=1, le=200), a=Depends(get_current_admin)):
    _check_perm(a, "Settings", "view")
    return {"items": AV.history(platform.lower() or None, limit)}
