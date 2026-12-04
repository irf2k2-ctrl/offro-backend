"""Place search for the Add / Edit Store location picker (Google Places API (New), called from the SERVER).

Why server-side: the Places key never ships in the app (it would be extractable from the APK/IPA), requests are limited per account,
and the existing country rule stays in one place. The app only ever sees the cleaned result.

  GET /places/autocomplete?q=<text>&session=<token>&lang=en|ar&country=<ISO>&lat=&lng=   -> {"predictions": [...]}
  GET /places/details?place_id=<id>&session=<token>&lang=en|ar                             -> lat/lng + state/city/area/address/country/postal_code

Both need a logged-in account (same auth as the rest of the merchant app). The key is the existing server key (GOOGLE_MAPS_API_KEY, or
MAPS_API_KEY / GOOGLE_MAPS_PLATFORM_API_KEY) - nothing new to configure on the server. Google's reason for a refusal is never returned
to the app (it can name the key / project); the app gets a short code only."""
import re
import time
from collections import OrderedDict, deque

import requests
from fastapi import APIRouter, Depends, HTTPException

from routers.merchant_app import get_merchant
from services import geo_names

router = APIRouter(tags=["Places"])

_AUTOCOMPLETE_URL = "https://places.googleapis.com/v1/places:autocomplete"
_DETAILS_URL = "https://places.googleapis.com/v1/places/"
_TIMEOUT = 8
_MAX_QUERY = 120
_MIN_QUERY = 2
_LIMIT_PER_MINUTE = 40                      # per account: a typing merchant needs ~10; this stops scripted use
_PLACE_ID = re.compile(r"^[A-Za-z0-9_\-]{10,300}$")
_SESSION = re.compile(r"^[A-Za-z0-9_\-]{8,64}$")
_hits = {}                                   # account id -> deque of timestamps
_cache = OrderedDict()                       # (kind, key) -> (expires, value); small, short-lived
_CACHE_MAX, _CACHE_TTL = 300, 600


def _key():
    return geo_names._google_key()


def _limit(account) -> None:
    ident = str((account or {}).get("_id") or "")
    now = time.time()
    q = _hits.setdefault(ident, deque())
    while q and now - q[0] > 60:
        q.popleft()
    if len(q) >= _LIMIT_PER_MINUTE:
        raise HTTPException(429, "Too many searches. Please wait a moment.")
    q.append(now)
    if len(_hits) > 5000:                    # never grows without bound
        for k in [k for k, v in _hits.items() if not v or now - v[-1] > 60]:
            _hits.pop(k, None)


def _cache_get(k):
    v = _cache.get(k)
    if v and v[0] > time.time():
        return v[1]
    _cache.pop(k, None)
    return None


def _cache_put(k, value):
    _cache[k] = (time.time() + _CACHE_TTL, value)
    while len(_cache) > _CACHE_MAX:
        _cache.popitem(last=False)


def _lang(lang: str) -> str:
    return "ar" if str(lang or "").strip().lower().startswith("ar") else "en"


def _fail(code: str, status: int = 502):
    raise HTTPException(status, {"code": code})


def _google(method: str, url: str, **kw):
    key = _key()
    if not key:
        _fail("places_not_configured", 503)
    headers = {"X-Goog-Api-Key": key, **kw.pop("headers", {})}
    try:
        r = requests.request(method, url, headers=headers, timeout=_TIMEOUT, **kw)
    except requests.RequestException:
        _fail("places_unreachable")
    if r.status_code == 429:
        _fail("places_quota", 503)
    if r.status_code in (400, 404):
        return None                          # bad / unknown input: "no result", not a server fault
    if r.status_code != 200:
        _fail("places_denied" if r.status_code in (401, 403) else "places_error")
    try:
        return r.json()
    except ValueError:
        _fail("places_error")


def parse_predictions(data) -> list:
    out = []
    for s in (data or {}).get("suggestions") or []:
        p = s.get("placePrediction") or {}
        pid = p.get("placeId")
        if not pid:
            continue
        sf = p.get("structuredFormat") or {}
        text = (p.get("text") or {}).get("text") or ""
        out.append({"place_id": pid, "text": text[:250],
                    "main": ((sf.get("mainText") or {}).get("text") or text)[:150],
                    "secondary": ((sf.get("secondaryText") or {}).get("text") or "")[:200]})
    return out[:8]


def parse_details(data) -> dict:
    """Places (New) place resource -> the flat shape the app fills the Add Store form with. {} when it has no usable location."""
    loc = (data or {}).get("location") or {}
    try:
        lat, lng = float(loc["latitude"]), float(loc["longitude"])
    except (KeyError, TypeError, ValueError):
        return {}
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return {}
    comps = [{"long_name": c.get("longText", ""), "short_name": c.get("shortText", ""), "types": c.get("types") or []}
             for c in (data.get("addressComponents") or [])]
    f = geo_names._components_to_fields(comps)
    country = next((c["short_name"] for c in comps if "country" in c["types"]), "")
    postal = next((c["long_name"] for c in comps if "postal_code" in c["types"]), "")
    return {"lat": lat, "lng": lng, "state": f.get("state", ""), "city": f.get("city", ""), "area": f.get("area", ""),
            "address": str(data.get("formattedAddress") or "")[:250], "country": str(country).upper(), "postal_code": postal,
            "place_name": str((data.get("displayName") or {}).get("text") or "")[:150]}


@router.get("/places/autocomplete")
def places_autocomplete(q: str = "", session: str = "", lang: str = "en", country: str = "", lat: float = None, lng: float = None,
                        a=Depends(get_merchant)):
    q = " ".join(str(q or "").split())[:_MAX_QUERY]
    if len(q) < _MIN_QUERY:
        return {"predictions": []}
    _limit(a)
    body = {"input": q, "languageCode": _lang(lang)}
    if _SESSION.match(session or ""):
        body["sessionToken"] = session
    iso = str(country or "").strip().upper()
    if re.fullmatch(r"[A-Z]{2}", iso):
        body["includedRegionCodes"] = [iso.lower()]
    if lat is not None and lng is not None and -90 <= lat <= 90 and -180 <= lng <= 180:
        body["locationBias"] = {"circle": {"center": {"latitude": lat, "longitude": lng}, "radius": 50000.0}}
    ck = ("ac", q.lower(), body["languageCode"], iso, round(lat or 0, 1), round(lng or 0, 1))
    hit = _cache_get(ck)
    if hit is not None:
        return {"predictions": hit}
    preds = parse_predictions(_google("POST", _AUTOCOMPLETE_URL, json=body))
    _cache_put(ck, preds)
    return {"predictions": preds}


@router.get("/places/details")
def places_details(place_id: str = "", session: str = "", lang: str = "en", a=Depends(get_merchant)):
    if not _PLACE_ID.match(place_id or ""):
        raise HTTPException(422, {"code": "invalid_place_id"})
    _limit(a)
    params = {"languageCode": _lang(lang)}
    if _SESSION.match(session or ""):
        params["sessionToken"] = session
    data = _google("GET", _DETAILS_URL + place_id, params=params,
                   headers={"X-Goog-FieldMask": "id,displayName,formattedAddress,location,addressComponents"})
    res = parse_details(data)
    if not res:
        raise HTTPException(404, {"code": "place_not_found"})
    return res
