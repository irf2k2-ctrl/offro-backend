"""routers/translation_transfer.py - TEMPORARY admin API for the one-time Staging -> Production transfer of the published Arabic text.

Prefix /admin/translations/transfer (mounted in server.py). Every endpoint requires the system Super Admin (role "Super Admin" AND
is_system_role true), checked on the server on every call; the environment of THIS server decides what is possible:
    POST /export  staging only      read-only; returns the package + a summary (the dashboard saves it as transfer.json)
    POST /check   production only   DRY RUN: validates an uploaded package and returns the report; writes no translation data
    POST /apply   production only   inserts what is missing (never overwrites), makes the Arabic country mapping exactly Jordan + Saudi
                                    Arabia, THEN activates Arabic; needs a recorded dry run of the same package, the typed phrase,
                                    and no conflicts
    GET  /status  any               which of the above this server offers
All three operations are audited (a strict "started" entry first, an outcome entry after; no translation text, no secrets).
Logic: services/translation_transfer_panel.py, which only adapts tools/transfer_translations.py. REMOVE AFTER USE (docs/TRANSLATIONS_TRANSFER_PANEL.md).
"""
from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import JSONResponse

from routers.translations_admin import _http, _ip, _run_sensitive, require_super_admin  # noqa: F401  (same permission + audit machinery)
from services import translation_audit as audit
from services import translation_transfer_panel as P

router = APIRouter(prefix="/translations/transfer", tags=["Translation transfer (temporary)"])
_NO_STORE = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}


async def _read_upload(file: UploadFile) -> tuple:
    raw = await file.read(P.MAX_PACKAGE_BYTES + 1)           # never more than the limit + 1 byte in memory; nothing is written to disk
    return raw, (file.filename or "")[:120]


@router.get("/status")
async def transfer_status(user: dict = Depends(require_super_admin("transfer_status"))):
    return JSONResponse(P.status(), headers=_NO_STORE)


@router.post("/export")
async def transfer_export(data: dict, request: Request, user: dict = Depends(require_super_admin("transfer_export"))):
    """Staging only. Read-only. The package is returned to the browser and is not stored on the server."""
    lang = str((data or {}).get("lang", "ar"))[:20]
    out = _run_sensitive(request, user, "transfer_export", lambda: _export(lang), lang=lang)
    return JSONResponse(out, headers=_NO_STORE)


def _export(lang: str) -> dict:
    r = P.export_package(lang)
    s = r["summary"]
    return {"package": r["package"], "summary": s, "hash": s["package_sha256"],
            "audit_details": {"package_sha256": s["package_sha256"], "keys": s["keys"], "values": s["values"], "version": s["version"]}}


@router.post("/check")
async def transfer_check(request: Request, file: UploadFile = File(...), user: dict = Depends(require_super_admin("transfer_check"))):
    """Production only. A dry run: nothing is inserted, updated, deleted or published."""
    raw, name = await _read_upload(file)
    out = _run_sensitive(request, user, "transfer_dry_run", lambda: P.check_package(raw, name), lang="ar", track="app", details={"bytes": len(raw)})
    return JSONResponse(out, headers=_NO_STORE)


@router.post("/apply")
async def transfer_apply(request: Request, file: UploadFile = File(...), confirm: str = Form(""), package_sha256: str = Form(""),
                         user: dict = Depends(require_super_admin("transfer_apply"))):
    """Production only. Needs the typed phrase, the SHA-256 shown by the dry run, and a recorded conflict-free dry run of this package."""
    raw, name = await _read_upload(file)
    admin = audit.admin_ref(user)
    out = _run_sensitive(request, user, "transfer_apply", lambda: P.apply_package(raw, name, confirm, package_sha256, admin),
                         lang="ar", track="app", details={"bytes": len(raw), "package_sha256": str(package_sha256)[:64]})
    return JSONResponse(out, headers=_NO_STORE)
