"""Language-consistent place names for the location flow (Maps-link resolve, GPS reverse geocode).

Why this exists: a provider asked for English (Nominatim accept-language=en, Places languageCode=en) still answers in the LOCAL language for
any place that has no English name in its data, so one lookup can return state "Amman" (English) next to city "خريبة السوق" (Arabic). The
language request alone does not guarantee one language, so after the providers have answered every field is checked against the app
language and, when it is in the wrong script, looked up again through the remaining providers in the same language.

Rules: never translate or invent a name; never pick a "similar" place; keep the provider's own name when no provider has one in the
requested language (graceful fallback); never touch coordinates or the country. Works for every country (no country-specific code)."""
import os
import re
import time
import unicodedata

import requests

FIELDS = ("state", "city", "area")
_ARABIC_SCRIPT_HINT = "ARABIC"


def _letters(text):
    return [ch for ch in str(text or "") if unicodedata.category(ch).startswith("L")]


def _is_arabic_script(ch):
    try:
        return _ARABIC_SCRIPT_HINT in unicodedata.name(ch)
    except ValueError:
        return False


def in_language(text, lang):
    """Is `text` written in the app language's script? English ('en') = Latin letters only (digits/punctuation ignored);
    Arabic ('ar') = at least one Arabic letter. Empty text is acceptable (nothing to fix)."""
    letters = _letters(text)
    if not letters:
        return True
    if lang == "ar":
        return any(_is_arabic_script(ch) for ch in letters)
    return all("LATIN" in unicodedata.name(ch, "") for ch in letters)


def _google_key():
    return (os.getenv("GOOGLE_MAPS_API_KEY") or os.getenv("MAPS_API_KEY") or os.getenv("GOOGLE_MAPS_PLATFORM_API_KEY"))


def _components_to_fields(components):
    """Google's TYPED address components -> state / city / area. Google classifies every component, so the hierarchy is read by type
    (never "first available"): city = locality (or postal_town), state = administrative_area_level_1, area = sublocality / neighbourhood.
    `subs` collects every sub-locality / neighbourhood name seen (used to recognise a neighbourhood that another provider called a city)."""
    out = {"state": "", "city": "", "area": "", "subs": []}
    for comp in components or []:
        name = (comp.get("long_name") or comp.get("short_name") or "").strip()
        types = set(comp.get("types") or [])
        if not name:
            continue
        if not out["state"] and "administrative_area_level_1" in types:
            out["state"] = name
        if not out["city"] and types & {"locality", "postal_town"}:
            out["city"] = name
        if types & {"sublocality_level_1", "sublocality", "neighborhood"}:
            out["subs"].append(name)
            if not out["area"]:
                out["area"] = name
    return out


# ── Google Geocoding: why it can answer REQUEST_DENIED, and a safe way to say so ──────────────────────────────────────────────
# Google's `error_message` is the only place the precise reason is given. It is matched against the messages Google documents/uses
# (most specific first); whatever it says, a REDACTED excerpt is logged as well, so an unlisted message can still be read and mapped.
_DENIED_REASONS = (
    ("billing", "billing_not_enabled", "Billing is not enabled on the Google Cloud project that owns this key."),
    ("referer restrictions", "referrer_restricted", "The key has an HTTP-referrer restriction; server calls need application restriction None or IP addresses."),
    ("ip, site or mobile application", "ip_or_app_restricted", "The key's application restriction (IP / Android / iOS) does not allow this server."),
    ("are blocked", "api_blocked_by_key_restrictions", "The key's API restrictions block this API: add Geocoding API to the key's allowed APIs."),
    ("not authorized to use this service or api", "api_blocked_by_key_restrictions", "The key's API restrictions do not allow Geocoding API."),
    ("api_key_service_blocked", "api_blocked_by_key_restrictions", "The key's API restrictions do not allow Geocoding API."),
    ("legacy api", "legacy_api_not_enabled", "Google treats this as a legacy API that is not enabled for the project."),
    ("not authorized to use this api", "api_not_enabled_on_project", "Geocoding API is not enabled on the key's Google Cloud project."),
    ("is not activated", "api_not_enabled_on_project", "Geocoding API is not enabled on the key's Google Cloud project."),
    ("not been used in project", "api_not_enabled_on_project", "Geocoding API is not enabled on the key's Google Cloud project."),
    ("has not been enabled", "api_not_enabled_on_project", "Geocoding API is not enabled on the key's Google Cloud project."),
    ("expired", "key_expired", "Google reports the key as expired."),
    ("api key is invalid", "invalid_key", "Google reports the key as invalid (wrong, deleted or truncated)."),
    ("api key not valid", "invalid_key", "Google reports the key as invalid (wrong, deleted or truncated)."),
    ("missing a valid api key", "key_missing", "The request carried no usable key."),
)


def classify_google_denial(message):
    """Google's error_message -> (reason_code, hint) using fixed vocabulary only. Unknown text -> ("unrecognised", ...)."""
    low = str(message or "").lower()
    for needle, code, hint in _DENIED_REASONS:
        if needle in low:
            return code, hint
    return "unrecognised", "REQUEST_DENIED with a message that is not in the known list; read message_excerpt, then check the Geocoding API, billing and the key's restrictions in Google Cloud."


_SECRET_PATTERNS = (
    (re.compile(r"AIza[0-9A-Za-z_\-]{10,}"), "<key>"),                                  # Google API key shape
    (re.compile(r"(?i)\b(key|token|secret|signature)=\S+"), r"\1=<redacted>"),          # key=... parameters
    (re.compile(r"https?://[^\s\"'<>]+"), lambda m: re.sub(r"[?#].*$", "", m.group(0)) + ("?<q>" if re.search(r"[?#]", m.group(0)) else "")),   # URLs: query/fragment dropped
    (re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b"), "<ip>"),                                # IPv4
    (re.compile(r"(?<![\w:])(?:[0-9A-Fa-f]{0,4}:){2,7}[0-9A-Fa-f]{0,4}(?![\w:])"), "<ip>"),             # IPv6
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "<email>"),
    (re.compile(r"\b[A-Za-z0-9_\-]{32,}\b"), "<token>"),                                  # any other long opaque token
    (re.compile(r"\b\d{9,}\b"), "<number>"),                                              # project numbers and the like
)


def redact(text, limit=200):
    """A log-safe excerpt of text coming from a provider: the configured key itself, key-shaped tokens, key= parameters, URL queries,
    IP addresses, e-mails, long opaque tokens and long numbers are removed; the rest is cut to `limit` characters."""
    t = " ".join(str(text or "").split())
    k = _google_key()
    if k:
        t = t.replace(k, "<key>")
    for pat, rep in _SECRET_PATTERNS:
        t = pat.sub(rep, t)
    return t[:limit]


_LOGGED = {}


def _log_throttled(msg, every=60):
    now = time.time()
    if now - _LOGGED.get(msg, 0) >= every:
        _LOGGED[msg] = now
        print(msg)


_CACHE = {}


def _cache_get(k):
    hit = _CACHE.get(k)
    if hit and hit[0] > time.time():
        return hit[1]
    _CACHE.pop(k, None)
    return None


def _cache_put(k, v, ttl):
    if len(_CACHE) > 500:
        _CACHE.clear()
    _CACHE[k] = (time.time() + ttl, v)


def google_reverse(lat, lng, lang, timeout=8):
    """Google Geocoding API (legacy web service) reverse lookup in `lang` ->
    {"state","city","area","address","subs"} (empty dict when unavailable). Best effort: a missing key, a disabled API or any network
    error just means "no answer". Endpoint https://maps.googleapis.com/maps/api/geocode/json with latlng, language and key as query
    parameters - the key is only ever sent to Google. Answers are cached briefly (10 min; a failure 60 s so a mis-configured key is not
    retried on every request)."""
    key = _google_key()
    if not key:
        return {}
    ck = (round(float(lat), 4), round(float(lng), 4), lang)
    cached = _cache_get(ck)
    if cached is not None:
        return cached
    try:
        r = requests.get("https://maps.googleapis.com/maps/api/geocode/json",
                         params={"latlng": f"{lat},{lng}", "language": lang, "key": key}, timeout=timeout,
                         headers={"User-Agent": "OffrO/2.0"})
        data = r.json()
        status = str(data.get("status") or "")[:40]
        if status != "OK":
            if status == "REQUEST_DENIED":
                reason, hint = classify_google_denial(data.get("error_message"))
                _log_throttled(f"[GEO] Google Geocoding gave no answer: REQUEST_DENIED reason={reason} http={getattr(r, 'status_code', '?')} "
                               f"message_present={bool(data.get('error_message'))} message_excerpt=\"{redact(data.get('error_message'))}\" hint={hint}")
            else:
                _log_throttled(f"[GEO] Google Geocoding gave no answer: {status or 'no status'} http={getattr(r, 'status_code', '?')}")
            _cache_put(ck, {}, 60)
            return {}
        merged = {"state": "", "city": "", "area": "", "address": "", "subs": []}
        for res in data.get("results") or []:
            got = _components_to_fields(res.get("address_components"))
            for f in FIELDS:
                merged[f] = merged[f] or got[f]
            merged["subs"].extend(x for x in got["subs"] if x not in merged["subs"])
            merged["address"] = merged["address"] or (res.get("formatted_address") or "")
        _cache_put(ck, merged, 600)
        return merged
    except Exception as exc:
        _log_throttled(f"[GEO] Google Geocoding request failed: {type(exc).__name__}")      # class name only: the message can contain the URL
        return {}


def _norm(text):
    """Comparison key for a place name: case, diacritics (incl. Arabic tashkeel), punctuation and spacing ignored."""
    t = unicodedata.normalize("NFKD", str(text or "")).casefold()
    return "".join(ch for ch in t if unicodedata.category(ch).startswith(("L", "N")))


def _master_knows_city(name, iso):
    """Does the City Master already list `name` for country `iso`? (read-only). On any error answer True: never override when unsure."""
    try:
        from services import city_master as CM
        return any(str(d.get("country") or "").upper() == str(iso or "").upper() for d in CM._same_name_docs(name))
    except Exception:
        return True


def fix_city_level(fields, lat, lng, lang, iso, city_key, provider=None):
    """OSM's address has no notion of "city level": the City field is the first of city / town / county / village that exists, so a
    town-, district- or village-level name (often a neighbourhood) can land in City. Google types its components, so when the name came
    from one of those weaker keys, Google (same language) is asked and, ONLY if Google itself lists that very name as a sub-locality /
    neighbourhood and has a real locality, the city is corrected to Google's locality; the demoted name is kept as Area when Area is empty.
    Never overrides a city the City Master lists for the country, never changes coordinates/country, never guesses: with no Google
    answer (no key, denied, quota, no locality, no match) the provider's value is returned unchanged."""
    out = dict(fields or {})
    city = out.get("city") or ""
    if not city or city_key not in ("town", "county", "village") or _master_knows_city(city, iso):
        return out
    try:
        alt = (provider or google_reverse)(lat, lng, lang) or {}
    except Exception:
        alt = {}
    loc = (alt.get("city") or "").strip()
    subs = {_norm(x) for x in alt.get("subs") or []}
    if loc and _norm(city) in subs and _norm(loc) != _norm(city) and in_language(loc, lang):
        if not out.get("area"):
            out["area"] = city
        out["city"] = loc
    return out


def complete_names(fields, lat, lng, lang, providers=None):
    """Return `fields` (state/city/area/address) with every field that is not in the app language replaced by the same-language answer
    of the fallback providers. A field no provider can give in the language keeps its original value (never blanked, never guessed).
    Only fields of the same place are replaced - the lookup is by the verified coordinates, not by name."""
    out = dict(fields or {})
    lang = lang if lang in ("en", "ar") else "en"
    # the free-text address is only re-checked for English: an Arabic address legitimately carries Latin street/building text
    checked = (*FIELDS, "address") if lang == "en" else FIELDS
    wrong = [f for f in checked if out.get(f) and not in_language(out[f], lang)]
    if lang == "ar" and not any(out.get(f) and in_language(out[f], "ar") and _letters(out[f]) for f in FIELDS):
        # Arabic was asked for but the place has no Arabic names at all (e.g. a city in India or the Philippines): that is a place whose
        # names are Latin everywhere, not a mixed answer. Nothing is "translated" - the names stay exactly as the provider gave them.
        return out
    if not wrong:
        return out
    for provider in (providers if providers is not None else (google_reverse,)):
        try:
            alt = provider(lat, lng, lang) or {}
        except Exception:
            alt = {}
        for f in list(wrong):
            cand = (alt.get(f) or "").strip()
            if cand and in_language(cand, lang):
                out[f] = cand
                wrong.remove(f)
        if not wrong:
            break
    return out
