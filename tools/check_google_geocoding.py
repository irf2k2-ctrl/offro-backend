"""READ-ONLY check of the Google Geocoding API with the key the backend uses. Writes nothing; never prints the key.

    python tools/check_google_geocoding.py                      # Jordan test point, English + Arabic
    python tools/check_google_geocoding.py 31.8985731 35.920963

Run it where the key lives so the SAME key and network are tested:  `railway run python tools/check_google_geocoding.py`
(or locally with GOOGLE_MAPS_API_KEY exported). Prints, per language: Google's status, the reason the backend maps it to, a REDACTED
excerpt of Google's own error message (IPs, URLs' query strings, key-shaped tokens removed) and, on success, the typed City / State / Area.
Exit code 0 = Google answered OK for every language, 1 = it did not, 2 = no key configured."""
import os
import sys

import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from services import geo_names as G   # noqa: E402


def check(lat, lng, lang):
    key = G._google_key()
    try:
        r = requests.get("https://maps.googleapis.com/maps/api/geocode/json",
                         params={"latlng": f"{lat},{lng}", "language": lang, "key": key}, timeout=10, headers={"User-Agent": "OffrO/2.0"})
        data = r.json()
    except Exception as exc:                      # class name only: the message can contain the URL (and key)
        print(f"[{lang}] REQUEST FAILED: {type(exc).__name__}")
        return False
    status = str(data.get("status") or "")
    print(f"[{lang}] http={r.status_code} status={status}")
    if status != "OK":
        if status == "REQUEST_DENIED":
            reason, hint = G.classify_google_denial(data.get("error_message"))
            print(f"[{lang}] reason={reason}\n[{lang}] hint={hint}")
        print(f"[{lang}] google_message=\"{G.redact(data.get('error_message'))}\"")
        return False
    f = {"state": "", "city": "", "area": "", "subs": []}
    for res in data.get("results") or []:
        got = G._components_to_fields(res.get("address_components"))
        for k in ("state", "city", "area"):
            f[k] = f[k] or got[k]
        f["subs"] += [x for x in got["subs"] if x not in f["subs"]]
    print(f"[{lang}] state={f['state']!r} city={f['city']!r} area={f['area']!r} neighbourhoods={f['subs']!r}")
    return True


def main(argv):
    if not G._google_key():
        print("No key: set GOOGLE_MAPS_API_KEY (or MAPS_API_KEY / GOOGLE_MAPS_PLATFORM_API_KEY).")
        return 2
    lat, lng = (float(argv[1]), float(argv[2])) if len(argv) >= 3 else (31.8985731, 35.920963)
    print(f"key configured: yes (length {len(G._google_key())}, never printed); point {lat},{lng}")
    ok = [check(lat, lng, lang) for lang in ("en", "ar")]
    return 0 if all(ok) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
