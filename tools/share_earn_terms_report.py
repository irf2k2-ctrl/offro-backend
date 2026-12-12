"""Read-only: shows, per country, the Share & Earn terms stored in this environment's database and whether they are identical to the wording
that now ships in the app's translation key `shareEarnTermsText`. Changes nothing.

  python tools/share_earn_terms_report.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services import share_earn as SE  # noqa: E402


def main():
    rows = SE.terms_migration_report()
    if not rows:
        print("No per-country Share & Earn terms are stored. Nothing to migrate.")
        return 0
    for r in rows:
        print(f"{r['country']}: " + ("identical to the app text" if r["identical_to_app_text"] else "DIFFERENT from the app text - review it:"))
        if not r["identical_to_app_text"]:
            print("    " + str(r["text"]).replace("\n", "\n    "))
    return 0


if __name__ == "__main__":
    sys.exit(main())
