"""Sync the translation KEY REGISTRY from the app's English ARB file (Phase G).

Keys come from the app, never from the dashboard. This tool reads app_en.arb and upserts `translation_keys`.
  * DRY RUN is the default: it parses and validates the file and prints what it found. It never connects to a database.
  * --apply writes ONLY the translation_keys collection (upsert). Keys no longer in the file are marked deprecated, never deleted.
    Nothing here touches values, versions, languages, the kill switch or any other collection.
  * It is never run automatically (not at startup, not on deploy). The real registry stays empty until the localization phase
    creates app_en.arb. A fixture file (test_data/app_en_fixture.arb) exists only for the tests.

ARB conventions understood (standard Flutter ARB plus three optional metadata fields on "@key"):
    "x-group": "legal"       -> the key belongs to the separate, review-gated legal track (default "app")
    "x-screen": "login"      -> screen group shown to translators
    "x-max-length": 40       -> longest allowed translation (default 500)
    "placeholders": {...}    -> placeholder names; otherwise they are read from {name} in the text
A value containing an ICU plural/select expression is stored as is_plural=true: bundled-only and read-only in the first release.

Usage:  python tools/sync_translation_keys.py path/to/app_en.arb            # dry run
        python tools/sync_translation_keys.py path/to/app_en.arb --apply    # write translation_keys

Registering only NEW keys (recommended when the app gained keys; nothing existing is updated, deprecated or deleted), and giving them
their bundled Arabic as working values so they are not "Missing" in the dashboard (values stay Modified until you use Publish Changes):

        python tools/sync_translation_keys.py path/to/app_en.arb --report                       # read-only: what is not registered yet
        python tools/sync_translation_keys.py path/to/app_en.arb --add-only --seed-arabic path/to/app_ar.arb \\
               --prefix shareEarn --prefix walletVouchersEmpty --prefix walletVoucherAllocated --prefix walletVoucherCode                                          # dry run (no database)
        python tools/sync_translation_keys.py path/to/app_en.arb --add-only --seed-arabic path/to/app_ar.arb \\
               --prefix shareEarn --prefix walletVouchersEmpty --prefix walletVoucherAllocated --prefix walletVoucherCode --apply                                  # write
  --seed-arabic only stores a value where the language has none yet (never overwrites), only for keys that start with a --prefix, and every
  text goes through the same validation as a manual edit. The database used is the one your MONGO_URL points to: use the STAGING one.
"""
import argparse
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_ICU_RE = re.compile(r"\{\s*\w+\s*,\s*(plural|select|selectordinal)\s*,")
_KEY_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,99}$")
_PLACEHOLDER_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


def parse_arb(path: str) -> list:
    """Return registry entries (a list of dicts). Raises ValueError with a clear message on a malformed file."""
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError("ARB root must be a JSON object")
    entries, seen = [], set()
    for k, v in data.items():
        if k.startswith("@"):
            continue
        if not _KEY_RE.match(k):
            raise ValueError(f"invalid key name: {k[:60]!r}")
        if not isinstance(v, str):
            raise ValueError(f"value of {k!r} must be text")
        if k in seen:
            raise ValueError(f"duplicate key: {k}")
        seen.add(k)
        meta = data.get("@" + k) or {}
        if not isinstance(meta, dict):
            raise ValueError(f"metadata of {k!r} must be an object")
        group = str(meta.get("x-group", "app"))
        if group not in ("app", "legal"):
            raise ValueError(f"{k}: x-group must be app or legal")
        is_plural = bool(_ICU_RE.search(v))
        if isinstance(meta.get("placeholders"), dict):
            placeholders = sorted(meta["placeholders"])
        else:
            placeholders = sorted(set(_PLACEHOLDER_RE.findall(v)))
        entries.append({"key": k, "english": v, "placeholders": [] if is_plural else placeholders, "is_plural": is_plural,
                        "group": group, "screen_group": str(meta.get("x-screen", "")),
                        "description": str(meta.get("description", "")),
                        "max_length": int(meta.get("x-max-length") or 500)})
    return entries


def _texts(path: str) -> dict:
    return {e["key"]: e["english"] for e in parse_arb(path)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Sync translation_keys from an English ARB file (dry run by default).")
    ap.add_argument("arb")
    ap.add_argument("--apply", action="store_true", help="write (otherwise dry run, no database connection)")
    ap.add_argument("--add-only", action="store_true",
                    help="register only keys that are not in the registry yet; never update, deprecate or delete an existing key")
    ap.add_argument("--seed-arabic", metavar="APP_AR_ARB",
                    help="also store this ARB's text as the working value where the language has none yet (needs --prefix)")
    ap.add_argument("--lang", default="ar", help="language code the --seed-arabic values are stored for (default ar; must exist)")
    ap.add_argument("--prefix", action="append", default=[], help="only keys starting with this are seeded (repeatable)")
    ap.add_argument("--report", action="store_true", help="READ-ONLY database report of unregistered keys and keys without a value")
    a = ap.parse_args(argv)
    try:
        entries = parse_arb(a.arb)
        texts = _texts(a.seed_arabic) if a.seed_arabic else None
    except (OSError, ValueError, json.JSONDecodeError) as e:
        print("ARB file rejected:", e)
        return 2
    legal = sum(1 for e in entries if e["group"] == "legal")
    plural = sum(1 for e in entries if e["is_plural"])
    print(f"{len(entries)} keys parsed: {len(entries) - legal} app, {legal} legal, {plural} plural (read-only).")
    if a.seed_arabic and not a.prefix:
        print("--seed-arabic needs at least one --prefix (it never seeds every key).")
        return 2
    if a.report:
        from services import translations as T
        r = T.registration_report(entries, a.lang if texts is not None else "", texts, a.prefix)
        print(f"environment: {T.environment()}  |  registered {r['registered']} of {r['app_keys']} app keys")
        print(f"not registered ({len(r['unregistered'])}):", ", ".join(r["unregistered"]) or "none")
        if "without_value" in r:
            print(f"registered but without a {a.lang} value ({len(r['without_value'])}):", ", ".join(r["without_value"]) or "none")
        print("Read-only: nothing was written.")
        return 0
    if not a.apply:
        print("Dry run: nothing was written. Re-run with --apply to update translation_keys"
              + (" (add-only)" if a.add_only else "") + (f" and seed {a.lang} values" if texts is not None else "") + ".")
        return 0
    from services import translation_audit as audit
    from services import translations as T
    print("environment:", T.environment())
    res = T.register_missing_keys(entries) if a.add_only else T.sync_keys(entries)
    print("translation_keys updated:", {k: v for k, v in res.items() if k != "added_keys"})
    details = {"add_only": a.add_only, **{k: v for k, v in res.items() if k != "added_keys"}}
    if texts is not None:
        sv = T.seed_missing_values(a.lang, texts, a.prefix)
        print(f"{a.lang} values stored as working values (Modified, not published): {sv['seeded']}; already had a value: "
              f"{sv['already_had_value']}; invalid: {sv['invalid'] or 'none'}; not registered: {sv['not_registered'] or 'none'}")
        details.update(seeded=sv["seeded"], invalid=len(sv["invalid"]))
        if sv["invalid"]:
            print("Some texts were rejected by the module's validation; they were NOT stored. Fix them and re-run (safe to repeat).")
    audit.record("sync_keys_tool", {"id": "tool", "name": "sync_translation_keys tool", "role": "command line", "system_super_admin": False},
                 "ok", environment=T.environment(), lang=a.lang if texts is not None else "", details=details)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
