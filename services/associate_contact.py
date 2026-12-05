"""services/associate_contact.py - the OffrO Associate a customer can chat with on WhatsApp (Profile > Contact OffrO).

The associate is a User Management record (collection `dashboard_users`) that is
  * active,
  * assigned to the customer's COUNTRY (`country`) and to the customer's CITY (an explicit name in `assigned_cities`; the '*' = "all
    cities" marker never counts: it is not an assignment to that city),
  * and has a valid `whatsapp_number` (E.164, as saved by the user form).
No match -> nothing: there is NO country-only match and NO fallback to the global WhatsApp number or to another city's / country's
associate. When several users qualify the earliest-created one is used (stable, no random pick).
Only the digits of the number are returned (what wa.me needs): never the name, role, mobile, e-mail or cities of the associate."""
import re
from typing import Optional

from database import db
from utils import countries as _countries


def _norm(v) -> str:
    return " ".join(str(v or "").split()).lower()


def _digits(v) -> str:
    d = re.sub(r"\D", "", str(v or ""))
    return d if 7 <= len(d) <= 15 else ""


def whatsapp_for(country, city) -> str:
    """The associate's WhatsApp number as digits with the country code ('' when there is no valid associate for this city + country)."""
    iso = str(country or "").strip().upper()
    want = _norm(city)
    if not iso or not want or iso not in _countries.supported_iso_codes():
        return ""
    cur = db.dashboard_users.find(
        {"country": iso, "status": "active", "whatsapp_number": {"$nin": ["", None]}},
        {"assigned_cities": 1, "whatsapp_number": 1, "created_at": 1}).sort("created_at", 1)
    for u in cur:
        cities = u.get("assigned_cities") or []
        if not isinstance(cities, list):
            continue
        if any(isinstance(c, str) and c.strip() != "*" and _norm(c) == want for c in cities):
            d = _digits(u.get("whatsapp_number"))
            if d:
                return d
    return ""
