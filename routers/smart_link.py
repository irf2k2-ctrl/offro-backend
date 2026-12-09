"""
OffrO Smart Link — https://theoffro.com/open

One generic link that only opens the OffrO app (no product / store routing):

  GET /open
      Landing page. Who sees what:
        * app installed        → the OS opens the app before this page loads
                                 (Android App Links / iOS Universal Links)
        * Android, no app      → intent:// link; Chrome falls back to Google Play
        * iPhone/iPad, no app  → redirected to the App Store listing
        * desktop / other      → this page, with Google Play + App Store buttons

  GET /.well-known/assetlinks.json
  GET /.well-known/apple-app-site-association      (also /apple-app-site-association)
      Domain-verification files for Android App Links and iOS Universal Links.
      They need values only the app owner has, supplied as environment
      variables:
          ANDROID_SHA256_FINGERPRINTS  comma-separated SHA-256 signing-cert
                                       fingerprints (Play App Signing key, plus
                                       the upload key for sideloaded builds)
          APPLE_TEAM_ID                10-character Apple Team ID
      When a value is not configured the matching file answers 404 — it is never
      served with placeholder values, because a wrong file silently breaks
      verification.

No database access for the plain link. The optional Share & Earn `?ref=CODE` (a valid-format code only) additionally counts the open
and carries the code to Google Play's `referrer`; without a code the page is exactly what it always was.
"""
import html as _html
import json as _json
import os
import re
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

router = APIRouter(tags=["Smart Link"])

ANDROID_PACKAGE = "com.offro.app"
IOS_BUNDLE_ID = "com.mibtech.offro"
PLAY_STORE_URL = "https://play.google.com/store/apps/details?id=com.offro.app"
APP_STORE_URL = "https://apps.apple.com/il/app/offro/id6798829235"
LINK_HOST = "theoffro.com"
OPEN_PATH = "/open"
SHORT_PREFIX = "/r"        # short referral link: https://theoffro.com/r/CODE (the long /open?ref=CODE and /share-earn/join links keep working)

_HEX64 = re.compile(r"^[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){31}$")
_TEAM_ID = re.compile(r"^[A-Z0-9]{10}$")


# ── domain verification files ─────────────────────────────────────────────
def _android_fingerprints():
    raw = os.environ.get("ANDROID_SHA256_FINGERPRINTS", "")
    prints = [x.strip().upper() for x in raw.split(",") if x.strip()]
    return [x for x in prints if _HEX64.match(x)]


def build_assetlinks(prints):
    return [{
        "relation": ["delegate_permission/common.handle_all_urls"],
        "target": {
            "namespace": "android_app",
            "package_name": ANDROID_PACKAGE,
            "sha256_cert_fingerprints": prints,
        },
    }]


def build_aasa(team_id):
    return {
        "applinks": {
            "details": [{
                "appIDs": [f"{team_id}.{IOS_BUNDLE_ID}"],
                "components": [{"/": OPEN_PATH, "comment": "OffrO Smart Link"},
                               {"/": SHORT_PREFIX + "/*", "comment": "OffrO referral short link"}],
            }],
        },
    }


@router.get("/.well-known/assetlinks.json", include_in_schema=False)
def assetlinks():
    prints = _android_fingerprints()
    if not prints:
        return JSONResponse(status_code=404, content={
            "detail": "ANDROID_SHA256_FINGERPRINTS is not configured"})
    return JSONResponse(content=build_assetlinks(prints))


@router.get("/.well-known/apple-app-site-association", include_in_schema=False)
@router.get("/apple-app-site-association", include_in_schema=False)
def apple_app_site_association():
    team = os.environ.get("APPLE_TEAM_ID", "").strip().upper()
    if not _TEAM_ID.match(team):
        return JSONResponse(status_code=404, content={
            "detail": "APPLE_TEAM_ID is not configured"})
    # Apple requires application/json (also served without a redirect).
    return Response(content=_json.dumps(build_aasa(team)), media_type="application/json")


# ── landing page ──────────────────────────────────────────────────────────
_REF_RE = re.compile(r"^[A-Z0-9]{6,12}$")


def clean_ref(value) -> str:
    """A Share & Earn referral code from the link's ?ref=, or '' (anything else is ignored; the page then behaves exactly as before)."""
    c = re.sub(r"[\s-]+", "", str(value or "")).upper()
    return c if _REF_RE.match(c) else ""


def _play_url(ref: str = "", ts: int = 0) -> str:
    # Google Play hands the `referrer` value to the installed app (Play Install Referrer), so the code (and the server time of this
    # open, which starts the 30-day window) survives the install.
    if not ref:
        return PLAY_STORE_URL
    return PLAY_STORE_URL + "&referrer=" + quote(f"ref={ref}" + (f"&t={ts}" if ts else ""), safe="")


def _android_intent_url(ref: str = "", ts: int = 0):
    fallback = quote(_play_url(ref, ts), safe="")
    q = f"?ref={ref}" + (f"&t={ts}" if ts else "") if ref else ""
    return (f"intent://{LINK_HOST}{OPEN_PATH}{q}"
            f"#Intent;scheme=https;package={ANDROID_PACKAGE};"
            f"S.browser_fallback_url={fallback};end")


APP_SCHEME = "offro"
JOIN_PATH = "/share-earn/join"


def _scheme_url(ref: str, ts: int = 0) -> str:
    """Custom-scheme link the installed app handles (used on the join page, whose host is not a verified App Link domain)."""
    return f"{APP_SCHEME}://share-earn/join?ref={ref}" + (f"&t={ts}" if ts else "")


def _android_scheme_intent_url(ref: str, ts: int = 0, stay_url: str = ""):
    """`stay_url`: when the app cannot open the link, Chrome returns to this page (with ?na=1, which disables the auto-open) instead of
    jumping to a Google Play listing that may not exist for this build. Without it the old Play fallback is used."""
    fallback = quote(stay_url or _play_url(ref, ts), safe="")
    q = f"?ref={ref}" + (f"&t={ts}" if ts else "")
    return f"intent://share-earn/join{q}#Intent;scheme={APP_SCHEME};package={ANDROID_PACKAGE};S.browser_fallback_url={fallback};end"


_STYLE = """<style>
body{margin:0;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:#fdfbf6;color:#1a2e27}
.card{max-width:420px;margin:32px auto;background:#fff;border-radius:22px;overflow:hidden;box-shadow:0 5px 16px rgba(0,0,0,.09)}
.body{padding:28px 20px 24px;text-align:center}
h1{font-size:26px;margin:0 0 6px}
p{margin:0 0 16px;color:#5f6f68}
a.btn{display:block;text-align:center;padding:13px;border-radius:12px;margin-top:10px;font-weight:700;text-decoration:none}
.primary{background:#3e5f55;color:#fff}
.secondary{border:1px solid #3e5f55;color:#3e5f55}
.note{font-size:13px;color:#7b8a83;margin-top:14px}
</style>"""

REFERRAL_TEXT = {
    "valid": ("You\u2019re invited to OffrO",
              "A friend invited you to OffrO. Install or open the app and register with your mobile number \u2014 your invitation is saved automatically."),
    "invalid": ("This invitation link isn\u2019t valid",
                "The link may have been copied incorrectly. You can still download OffrO and discover offers near you."),
    "unavailable": ("This invitation isn\u2019t active right now",
                    "The offer attached to this link is not available at the moment. You can still download OffrO and discover offers near you."),
}


def render_referral(ref: str, state: str, ts: int = 0, join: bool = False, stay_url: str = "", no_auto: bool = False):
    """Friendly landing page for a Share & Earn link. `join` = the /share-earn/join page (staging-safe: custom-scheme open button,
    no automatic App Store redirect because the installed app is not opened by this host's URL). Otherwise the /open page."""
    ref = clean_ref(ref)
    state = state if state in REFERRAL_TEXT else "invalid"
    e = _html.escape
    ref_for_links = ref if state == "valid" else ""
    title, text = REFERRAL_TEXT[state]
    if join and ref_for_links:
        android = _android_scheme_intent_url(ref_for_links, ts, stay_url)
        open_href = _scheme_url(ref_for_links, ts)
    else:
        android = _android_intent_url(ref_for_links, ts)
        open_href = android
    page_url = f"https://{LINK_HOST}{OPEN_PATH}"
    auto = ""
    if state == "valid" and not no_auto:
        ios = "" if join else f'else if (/iPhone|iPad|iPod/i.test(ua)) {{ window.location.replace({_json.dumps(APP_STORE_URL)}); }}'
        auto = f"""<script>
(function(){{
  var ua = navigator.userAgent || "";
  if (/Android/i.test(ua)) {{ window.location.replace({_json.dumps(android)}); }}
  {ios}
  else {{ var o = document.getElementById("open"); if (o && !/iPhone|iPad|iPod/i.test(ua)) o.style.display = "none"; }}
}})();
</script>"""
    dl_class = "secondary" if state == "valid" else "primary"
    download_btn = (f'<a class="btn {dl_class}" id="download" href="{e(_play_url(ref_for_links, ts), quote=True)}">Download OffrO</a>'
                    f'<script>(function(){{var d=document.getElementById("download");if(d&&/iPhone|iPad|iPod/i.test(navigator.userAgent||""))'
                    f'd.href={_json.dumps(APP_STORE_URL)};}})();</script>')
    open_btn = f'<a class="btn primary" id="open" href="{e(open_href, quote=True)}">Open in OffrO</a>' if state == "valid" else ""
    return f"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>OffrO</title>
<meta name="robots" content="noindex">
<meta property="og:title" content="{e(title, quote=True)}">
<meta property="og:description" content="{e(text, quote=True)}">
<meta property="og:url" content="{e(page_url, quote=True)}">
<meta property="og:type" content="website">
{_STYLE}</head>
<body><div class="card"><div class="body">
<h1>{e(title)}</h1>
<p>{e(text)}</p>
{open_btn}
{download_btn}
<a class="btn secondary" href="{e(_play_url(ref_for_links, ts), quote=True)}">Get it on Google Play</a>
<a class="btn secondary" href="{e(APP_STORE_URL, quote=True)}">Download on the App Store</a>
<div class="note">Your invitation applies to new OffrO customers who register and verify their mobile number.</div>
</div></div>
{auto}</body></html>"""


def render_landing(ref: str = ""):
    """The plain smart-link page (no referral): unchanged."""
    e = _html.escape
    intent = e(_android_intent_url(), quote=True)
    page_url = f"https://{LINK_HOST}{OPEN_PATH}"
    return f"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>OffrO</title>
<meta property="og:title" content="OffrO">
<meta property="og:description" content="Discover offers near you on OffrO">
<meta property="og:url" content="{e(page_url, quote=True)}">
<meta property="og:type" content="website">
{_STYLE}</head>
<body><div class="card"><div class="body">
<h1>OffrO</h1>
<p>Discover offers near you</p>
<a class="btn primary" id="open" href="{intent}">Open in OffrO</a>
<a class="btn secondary" href="{e(_play_url(), quote=True)}">Get it on Google Play</a>
<a class="btn secondary" href="{e(APP_STORE_URL, quote=True)}">Download on the App Store</a>
</div></div>
<script>
(function(){{
  var ua = navigator.userAgent || "";
  if (/Android/i.test(ua)) {{ window.location.replace({_json.dumps(_android_intent_url())}); }}
  else if (/iPhone|iPad|iPod/i.test(ua)) {{ window.location.replace({_json.dumps(APP_STORE_URL)}); }}
  else {{ var o = document.getElementById("open"); if (o) o.style.display = "none"; }}
}})();
</script>
</body></html>"""


def _client_ip(request: Request) -> str:
    fwd = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    return fwd or (request.client.host if request.client else "")


def _referral_page(request: Request, ref: str, join: bool, no_auto: bool = False, short: bool = False):
    """Shared by /open?ref= (production link) and /share-earn/join?ref= (staging-safe link)."""
    import time
    code = clean_ref(ref)
    if not code:
        return HTMLResponse(content=render_referral("", "invalid", join=join), headers={"Cache-Control": "no-store"})
    state = "invalid"
    try:
        from services import share_earn as _se
        r = _se.referrer_of_code(code)
        if r:
            state = "valid" if _se.get_config(r["country"] or "IN")["effective"] and _se.eligible_referrer(r["account"])[0] else "unavailable"
            _se.record_open(code, _client_ip(request), request.headers.get("user-agent", ""))
    except Exception:
        state = "invalid"
    stay = ""
    if join:
        host = (request.headers.get("host") or "").strip().lower()
        if re.match(r"^[a-z0-9.-]+$", host):
            stay = f"https://{host}{SHORT_PREFIX}/{code}?na=1" if short else f"https://{host}{JOIN_PATH}?ref={code}&na=1"
    return HTMLResponse(content=render_referral(code, state, int(time.time()), join=join, stay_url=stay, no_auto=no_auto),
                        headers={"Cache-Control": "no-store"})


@router.get(OPEN_PATH, response_class=HTMLResponse, include_in_schema=False)
def open_offro(request: Request, ref: str = ""):
    if not clean_ref(ref) and not str(ref or "").strip():
        # No referral code: exactly the page and caching it always had; no database access.
        return HTMLResponse(content=render_landing(), headers={"Cache-Control": "public, max-age=300"})
    return _referral_page(request, ref, join=False)


@router.get(SHORT_PREFIX + "/{code}", response_class=HTMLResponse, include_in_schema=False)
def short_referral(code: str, request: Request, na: str = ""):
    """The short, branded Share & Earn link (https://theoffro.com/r/CODE). Same behaviour and the same first-open tracking as /open?ref=;
    on a staging host (where /open is closed and the host is not a verified App Link domain) it behaves like the join page."""
    from services.security import is_staging_host
    join = is_staging_host(request.headers.get("host") or "")
    return _referral_page(request, code, join=join, no_auto=(na == "1"), short=True)


@router.get(JOIN_PATH, response_class=HTMLResponse, include_in_schema=False)
def join_offro(request: Request, ref: str = "", na: str = ""):
    """Share & Earn link for hosts where /open is deliberately closed (staging). Same behaviour, never an App Store auto-redirect."""
    return _referral_page(request, ref, join=True, no_auto=(na == "1"))
