"""routers/admin_youtube.py - YouTube videos inside the existing Default Merchant Banner section (Settings permission, like Default Images).

  POST /admin/default-images/merchant-banner/youtube/validate     preview only (thumbnail, title, verified channel, duration); writes nothing
  POST /admin/default-images/merchant-banner/youtube              validate + add (live immediately); body {url, countries[], approved_for_production}
  POST /admin/default-images/merchant-banner/youtube/{id}/recheck re-read the video from YouTube and update its availability
  GET  /admin/default-images/merchant-banner/youtube/config       limits + environment (for the dashboard)

Countries, the Explore City flag, ordering (added order) and Remove are the EXISTING Default Images endpoints: a YouTube entry is a URL in
the same merchant_banner list. Errors are {"code","message"} with friendly text; technical detail only goes to the server log.
"""
from fastapi import APIRouter, Depends, HTTPException

from routers.admin import _check_perm, _di_error, get_current_admin
from services import default_images as _di
from services import youtube_videos as YT

router = APIRouter(prefix="/default-images/merchant-banner/youtube", tags=["Default Merchant Banner - YouTube (admin)"])


def _err(e: YT.YtError):
    return HTTPException(status_code=e.status, detail={"code": e.code, "message": e.message})


@router.get("/config")
def youtube_config(a=Depends(get_current_admin)):
    _check_perm(a, "Settings", "view")
    return {**YT.limits(), "environment": YT.environment(), "staging_prefix": YT.STAGING_PREFIX,
            "verified_by": "id" if (YT.api_key() and YT.channel_id()) else "name"}


@router.post("/validate")
def youtube_validate(body: dict, a=Depends(get_current_admin)):
    _check_perm(a, "Settings", "edit")
    try:
        pv = YT.verify((body or {}).get("url"))
        dup = YT.is_duplicate(pv["video_id"])
        env, problem = YT.environment(), ""
        try:
            YT.check_environment_rules(pv["title"], True)
        except YT.YtError as e:
            problem = e.message
        return {**pv, "duplicate": dup, "environment": env, "environment_problem": problem,
                "approval_required": env == "production"}
    except YT.YtError as e:
        raise _err(e)


@router.post("")
def youtube_add(body: dict, a=Depends(get_current_admin)):
    _check_perm(a, "Settings", "edit")
    body = body or {}
    try:
        countries = _di.clean_countries(body.get("countries"))            # validated before anything is stored; [] = All countries
    except _di.DefaultImageError as e:
        raise _di_error(e)
    try:
        return {"ok": True, **YT.add_video(body.get("url"), countries, str(a.get("_id", "")), approved=body.get("approved_for_production") is True)}
    except YT.YtError as e:
        raise _err(e)


@router.post("/{video_id}/recheck")
def youtube_recheck(video_id: str, a=Depends(get_current_admin)):
    _check_perm(a, "Settings", "edit")
    try:
        return {"ok": True, **YT.recheck(video_id)}
    except YT.YtError as e:
        raise _err(e)
