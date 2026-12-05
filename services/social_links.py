"""services/social_links.py - country-wise social media links, one GLOBAL WhatsApp number.

Storage (collection `settings`, no schema change, no migration)
  {key: "social_links"}                 the EXISTING document. `whatsapp` is the ONE global WhatsApp number (never per country).
                                        Its facebook / instagram / youtube are the links that were configured before countries existed
                                        (those were India's): they remain India's fallback when India has no country document.
  {_id: "social_links_country:SA", key: "social_links_country", country: "SA", instagram, facebook, youtube, tiktok, website}
                                        one document per country; the fixed _id makes the first save of a country atomic (no duplicates) and
                                        a save of one country can never touch another.

Public answer (GET /social)
  no `country`  exactly the existing answer (whatsapp, facebook, instagram, youtube) - older apps are unchanged.
  `country`     the same keys + tiktok + website + country. India without its own document -> the existing links; any other country without a document
                -> no links (empty strings), never another country's.
"""
import re
from datetime import datetime
from typing import Optional
from urllib.parse import urlparse

from database import db
from utils import countries as _countries

KEY_GLOBAL = "social_links"
KEY_COUNTRY = "social_links_country"
PLATFORMS = ("instagram", "facebook", "youtube", "tiktok", "website")
URL_MAX = 300
_HOST = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$", re.I)
_OTHER_SCHEME = re.compile(r"^[a-z][a-z0-9+.\-]*:(?!\d)", re.I)          # javascript:, mailto:, data: ... (not host:port)
LABELS = {"instagram": "Instagram", "facebook": "Facebook", "youtube": "YouTube", "tiktok": "TikTok", "website": "Website"}


class SocialError(Exception):
    def __init__(self, code: str, message: str, status: int = 422, field: str = ""):
        super().__init__(message)
        self.code, self.message, self.status, self.field = code, message, status, field


def clean_url(value, platform: str) -> str:
    """'' (no link) or a clean https URL. A missing scheme is added; http is upgraded; any other scheme, spaces or a bad host are refused."""
    v = str(value or "").strip()
    if not v:
        return ""
    label = LABELS.get(platform, "Link")
    if len(v) > URL_MAX or re.search(r"\s", v):
        raise SocialError("invalid_url", "%s link is not a valid web address." % label, field=platform)
    if "://" not in v:
        if _OTHER_SCHEME.match(v):
            raise SocialError("invalid_url", "%s link must be a web address (https://...)." % label, field=platform)
        v = "https://" + v
    u = urlparse(v)
    if u.scheme.lower() not in ("http", "https") or not u.hostname or not _HOST.match(u.hostname):
        raise SocialError("invalid_url", "%s link is not a valid web address." % label, field=platform)
    return "https://" + v.split("://", 1)[1]


def clean_whatsapp(value) -> str:
    """'' or digits only, with the country code (the format the app already uses, e.g. 919876543210)."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    if not re.fullmatch(r"\+?[0-9 \-()]+", raw):
        raise SocialError("invalid_whatsapp", "WhatsApp number may contain digits only.", field="whatsapp")
    digits = re.sub(r"\D", "", raw)
    if not 7 <= len(digits) <= 15:
        raise SocialError("invalid_whatsapp", "Enter the WhatsApp number with its country code (7 to 15 digits).", field="whatsapp")
    return digits


def normalize_country(value) -> str:
    """The supported ISO code, '' for a missing value; SocialError for anything else."""
    v = str(value or "").strip().upper()
    if not v:
        return ""
    if v not in _countries.supported_iso_codes():
        raise SocialError("invalid_country", "%r is not a supported country." % v[:20], field="country")
    return v


def _global_doc() -> dict:
    return db.settings.find_one({"key": KEY_GLOBAL}) or {}


def _country_doc(iso: str) -> Optional[dict]:
    return db.settings.find_one({"_id": KEY_COUNTRY + ":" + iso})


def _s(d: dict, k: str) -> str:
    v = d.get(k, "")
    return v.strip() if isinstance(v, str) else ""


def whatsapp() -> str:
    return _global_doc().get("whatsapp", "") or ""


def country_links(iso: str) -> dict:
    """{instagram, facebook, youtube, tiktok, website, source}. source: 'country' (its own document), 'legacy_india' (India without a document: the
    links configured before countries existed) or 'none'."""
    doc = _country_doc(iso)
    if doc:
        return {**{p: _s(doc, p) for p in PLATFORMS}, "source": "country"}
    if iso == "IN":
        g = _global_doc()
        return {"instagram": _s(g, "instagram"), "facebook": _s(g, "facebook"), "youtube": _s(g, "youtube"), "tiktok": "", "website": "", "source": "legacy_india"}
    return {**{p: "" for p in PLATFORMS}, "source": "none"}


def public_links(country) -> dict:
    """The answer of GET /social. Without a country it is byte-for-byte the pre-country answer."""
    g = _global_doc()
    base = {"whatsapp": g.get("whatsapp", ""), "facebook": g.get("facebook", ""), "instagram": g.get("instagram", ""), "youtube": g.get("youtube", "")}
    if country is None or not str(country).strip():
        return base
    try:
        iso = normalize_country(country)
    except SocialError:
        iso = ""
    links = country_links(iso) if iso else {**{p: "" for p in PLATFORMS}}
    return {"whatsapp": base["whatsapp"], **{p: links[p] for p in ("facebook", "instagram", "youtube", "tiktok", "website")}, "country": iso}


def save_country(iso: str, body: dict, actor_id: str) -> dict:
    iso = normalize_country(iso)
    if not iso:
        raise SocialError("invalid_country", "Select a country.", field="country")
    body = body if isinstance(body, dict) else {}
    links = {p: clean_url(body.get(p), p) for p in PLATFORMS}
    db.settings.update_one({"_id": KEY_COUNTRY + ":" + iso},
                           {"$set": {"key": KEY_COUNTRY, "country": iso, **links, "updated_by": actor_id, "updated_at": datetime.utcnow()}},
                           upsert=True)
    return country_links(iso)


def save_whatsapp(value, actor_id: str) -> str:
    wa = clean_whatsapp(value)
    db.settings.update_one({"key": KEY_GLOBAL}, {"$set": {"key": KEY_GLOBAL, "whatsapp": wa, "updated_by": actor_id, "updated_at": datetime.utcnow()}}, upsert=True)
    return wa


def selectable_countries(scope: str = "") -> list:
    """The country master (flag + name) with whether the country has its own links; restricted to `scope` when given."""
    out = []
    configured = {d.get("country") for d in db.settings.find({"key": KEY_COUNTRY}, {"country": 1})}
    for c in _countries.supported_countries():
        if scope and c["iso"] != scope:
            continue
        out.append({**c, "configured": c["iso"] in configured})
    return out
