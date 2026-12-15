"""services/expiry_reminder_templates.py - English + Arabic wording of the consolidated merchant expiry reminder.

*** DRAFT WORDING: replace the strings in TEMPLATES / noun forms below with the approved copy. Nothing else needs to change. ***

Three kinds exist because exactly ONE push is sent per merchant per local day:
  first  - only first-stage (4-day) items are due
  final  - only final-stage (1-day) items are due
  mixed  - both are due the same day: the more urgent (1-day based) wording is used
Placeholders: {counts} category counts, {days} first-stage interval, {date}/{name} for a single item.
Arabic: proper number agreement (1 / 2 / 3-10 / 11+), Arabic comma, and Unicode isolates around names so Latin store names do not
reorder the surrounding RTL text.
"""
from datetime import date

LRI, FSI, PDI = "⁦", "⁨", "⁩"

TEMPLATES = {
    "en": {
        "first": {"title": "Renewals due in {days} days", "body": "Expiring in {days} days: {counts}. Renew now so nothing goes offline."},
        "final": {"title": "Expiring tomorrow", "body": "Expiring tomorrow: {counts}. Renew today to avoid interruption."},
        "mixed": {"title": "Renewal needed", "body": "Expiring within {days} days (some tomorrow): {counts}. Renew today to avoid interruption."},
        "single": "“{name}” ends on {date}.",
    },
    "ar": {
        "first": {"title": "تجديد مطلوب خلال {days_ar}", "body": "تنتهي خلال {days_ar}: {counts}. جدّد الآن لتبقى متاحة."},
        "final": {"title": "تنتهي غدًا", "body": "تنتهي غدًا: {counts}. جدّد اليوم لتجنب التوقف."},
        "mixed": {"title": "تجديد عاجل مطلوب", "body": "تنتهي خلال {days_ar} (بعضها غدًا): {counts}. جدّد اليوم لتجنب التوقف."},
        "single": "«{name}» تنتهي في {date}.",
    },
}

_EN = {"subscription": ("store subscription", "store subscriptions"), "product": ("product", "products"),
       "banner": ("banner", "banners"), "deal": ("deal", "deals")}
_AR = {  # (one, two, few 3-10, many 11+ : formatted with {n})
    "subscription": ("اشتراك متجر واحد", "اشتراكا متجر", "{n} اشتراكات متاجر", "{n} اشتراك متجر"),
    "product": ("منتج واحد", "منتجان", "{n} منتجات", "{n} منتجًا"),
    "banner": ("بانر واحد", "بانران", "{n} بانرات", "{n} بانرًا"),
    "deal": ("عرض واحد", "عرضان", "{n} عروض", "{n} عرضًا"),
}
_AR_MONTHS = ["يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو", "يوليو", "أغسطس", "سبتمبر", "أكتوبر", "نوفمبر", "ديسمبر"]
ORDER = ("subscription", "product", "banner", "deal")


def count_phrase(lang: str, kind: str, n: int) -> str:
    if lang == "ar":
        one, two, few, many = _AR[kind]
        if n == 1:
            return one
        if n == 2:
            return two
        return (few if 3 <= n <= 10 else many).format(n=n)
    s, p = _EN[kind]
    return f"{n} {s if n == 1 else p}"


def days_phrase(lang: str, n: int) -> str:
    if lang == "ar":
        return "يوم واحد" if n == 1 else "يومين" if n == 2 else f"{n} أيام" if 3 <= n <= 10 else f"{n} يومًا"
    return f"{n} day" if n == 1 else f"{n} days"


def fmt_date(lang: str, d: date) -> str:
    return f"{d.day} {_AR_MONTHS[d.month - 1]} {d.year}" if lang == "ar" else f"{d.day} {d.strftime('%b %Y')}"


def join_counts(lang: str, counts: dict) -> str:
    parts = [count_phrase(lang, k, counts[k]) for k in ORDER if counts.get(k)]
    if lang == "ar":
        return "، ".join(parts[:-1]) + (" و" if len(parts) > 1 else "") + parts[-1] if parts else ""
    return ", ".join(parts[:-1]) + (" and " if len(parts) > 1 else "") + parts[-1] if parts else ""


def render(lang: str, kind: str, counts: dict, first_days: int, single=None) -> dict:
    """-> {"title","body","lang"}. [single] = {"name","date"} when exactly one item is due. Unknown lang falls back to English."""
    lang = lang if lang in TEMPLATES else "en"
    t = TEMPLATES[lang][kind]
    vals = {"counts": join_counts(lang, counts), "days": first_days, "days_ar": days_phrase("ar", first_days)}
    title, body = t["title"].format(**vals), t["body"].format(**vals)
    if single:
        name = str(single.get("name") or "").strip()[:60]
        if name:
            body += " " + TEMPLATES[lang]["single"].format(name=(FSI + name + PDI) if lang == "ar" else name, date=fmt_date(lang, single["date"]))
    return {"title": title, "body": body, "lang": lang}
