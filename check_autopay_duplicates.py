"""READ-ONLY pre-flight for the AutoPay partial unique indexes. Run it against the STAGING database through the Railway CLI tunnel:

    railway connect offro-mongodb-staging --environment staging --tunnel-only --port 27018      (keep that window open)
    set "MONGO_URL=mongodb://USER:PASSWORD@127.0.0.1:27018/?authSource=admin"                   (other window, values from the tunnel)
    python check_autopay_duplicates.py

It only reads (aggregate / count). It never inserts, updates, deletes or creates an index, never reads database.py, and prints payment ids masked
(first 8 + last 4 characters). MONGO_URL must be set explicitly and must point at 127.0.0.1 / localhost (the tunnel): there is NO default and NO
fallback to a local database, and any other host is refused."""
import os
import sys

from pymongo import MongoClient
from pymongo.uri_parser import parse_uri

DB_NAME = "offro_db"          # the application's database name (same as database.py)
LOOPBACK = {"127.0.0.1", "localhost"}


def mask(p: str) -> str:
    return p if len(p) <= 12 else f"{p[:8]}...{p[-4:]}"


def validate_url(url):
    """-> (host, port). Raises SystemExit with a plain message unless [url] is an explicit mongodb:// URL whose every host is loopback."""
    if not url or not url.strip():
        raise SystemExit("MONGO_URL is not set. Open the Railway tunnel first and set MONGO_URL (see the instructions). Nothing was run.")
    if not url.startswith("mongodb://"):
        raise SystemExit("MONGO_URL must start with mongodb:// and point at the local Railway tunnel. Nothing was run.")
    try:
        nodes = parse_uri(url)["nodelist"]
    except Exception:
        raise SystemExit("MONGO_URL could not be read. If the password has special characters, percent-encode them. Nothing was run.")
    if not nodes or any(h.lower() not in LOOPBACK for h, _p in nodes):
        raise SystemExit("Refused: the host must be 127.0.0.1 or localhost (the Railway tunnel). Nothing was run.")
    return nodes[0]


def main():
    host, port = validate_url(os.environ.get("MONGO_URL"))
    print(f"Connecting read-only to {host}:{port}, database '{DB_NAME}' ...")
    client = MongoClient(os.environ["MONGO_URL"], directConnection=True, serverSelectionTimeoutMS=8000)
    try:
        client.admin.command("ping")
    except Exception as e:
        raise SystemExit(f"Could not reach the database through the tunnel ({type(e).__name__}). Is the tunnel window still open? Nothing was run.")
    from services.autopay import autopay_duplicate_payment_ids      # pure read-only aggregation (no database.py import)
    db = client[DB_NAME]
    bad = 0
    for col in ("subscriptions", "invoices"):
        total = db[col].count_documents({"pay_mode": "autopay"})
        dups = autopay_duplicate_payment_ids(db, col)
        print(f"{col}: {total} AutoPay row(s); duplicate AutoPay payment ids: {len(dups)}")
        for d in dups:
            print(f"   {mask(d['payment_id'])} x{d['count']}")
        bad += len(dups)
    print("OK - the unique indexes can be created without conflict." if not bad else
          "CONFLICTS FOUND - the app will skip the affected index and change nothing. Resolve them manually, then redeploy.")


if __name__ == "__main__":
    main()
