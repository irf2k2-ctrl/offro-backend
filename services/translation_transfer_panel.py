"""services/translation_transfer_panel.py - TEMPORARY one-time Staging -> Production transfer of the published Arabic app translations,
driven from the admin dashboard instead of the command line.

THIS IS A THIN ADAPTER. All transfer logic (package format, validation, SHA-256 checks, the no-overwrite comparison, the write order and
its audit entry) is `tools/transfer_translations.py`, unchanged. This module only
  * decides whether THIS server may export (staging) or import (production), from the server's own environment (never from the request);
  * restricts the package to the app text of Arabic (language `ar`, track `app`, app-group keys only);
  * refuses to run at all unless it can prove the source and the target are different databases (fail-closed fingerprints);
  * turns the tool's plan into a report an administrator can read, and refuses to apply without a recorded dry run of the same package;
  * after the tool's insert, performs ONE controlled activation: country mapping first, Arabic active second (see "Activation order");
  * keeps concurrent operations apart (process lock + database lock with a verified token).

Separation of environments: nothing here reads or writes another environment. Staging exports ITS OWN published data; a person carries the
package file to Production and uploads it there; Production compares it with ITS OWN database. No connection string is read, stored or
returned (the fingerprints are one-way hashes of host names + database name, without credentials).

Activation order (apply, Production only) - the language is never active while its country mapping is wrong:
  1. the tool inserts the language AS A DRAFT (an existing Production draft is adopted in place, never deleted or replaced), the keys,
     the values and the published version. A draft language is not served, so nothing is visible yet;
  2. the country mapping is made exactly {JO, SA}: an existing correct mapping is preserved untouched, a missing/empty one is set (audited);
     a different non-empty mapping is a CONFLICT found by the dry run, so apply never gets this far;
  3. the mapping row is FROZEN with one atomic conditional write that only matches while the mapping is exactly {JO, SA}; from then on the
     dashboard's own mapping update (services.translations.set_language_countries, one conditional write) is refused for that row;
  4. immediately before the switch the freeze is re-confirmed by another atomic write that again requires {JO, SA} and our token;
  5. only then the language is switched draft -> active (compare-and-set on status=draft), the mapping still frozen;
  6. the public manifest is read back (a safety net that should never trigger); the freeze is released in every case.
  An ACTIVE Production Arabic is never touched: if anything (keys, values, versions) would have to be inserted it is a conflict; if everything
  is identical the apply is a no-op that writes nothing.
Safety summary
  export  : staging only, read-only (the tool's export_package only calls find()).
  check   : production only, a DRY RUN - writes no translation data (only the audit entry that records the dry run).
  apply   : production only; needs a successful dry run of the SAME package (same SHA-256) recorded in the audit trail within
            DRY_RUN_VALID_MINUTES, the exact typed phrase, and no conflicts. The tool's part is insert-only; the only other writes are the
            audited mapping set (when empty) and the audited draft -> active switch of the one language `ar`.
REMOVE AFTER THE TRANSFER: see docs/TRANSLATIONS_TRANSFER_PANEL.md.
"""
import copy
import json
import os
import re
import uuid
import threading
from datetime import datetime, timedelta

from services import translation_audit as audit
from services import translations as T
from services.translations import TranslationError
from tools import transfer_translations as X

ALLOWED_LANGS = ("ar",)                      # this temporary feature moves Arabic only
LANG = ALLOWED_LANGS[0]
TRACKS = ("app",)                            # the app text track only (legal documents are per environment and never transferred)
KEY_GROUPS = ("app",)                        # the key registry part of the package: app keys only
REQUIRED_COUNTRIES = ("JO", "SA")            # Arabic is offered in Jordan and Saudi Arabia only
COUNTRY_NAMES = {"JO": "Jordan", "SA": "Saudi Arabia"}
MAX_PACKAGE_BYTES = 8 * 1024 * 1024
DRY_RUN_VALID_MINUTES = 60
LOCK_MINUTES = 30
FREEZE_MINUTES = 5                           # how long the Arabic country mapping is frozen around the activation (refreshed, then released)
CONFIRM_PHRASE = "TRANSFER ARABIC TO PRODUCTION"
LOCK_COLLECTION = "translation_transfer_lock"
_LANG_FIELDS = X._LANG_FIELDS
_FP_RE = re.compile(r"^[0-9a-f]{64}$")

_local = threading.Lock()                    # one transfer operation at a time inside this process
_STEP_HOOK = None                            # tests only: called with a step name at each phase boundary


def _hook(name: str) -> None:
    if _STEP_HOOK is not None:
        _STEP_HOOK(name)


# ── environment ───────────────────────────────────────────────────────────────────────────────────────────────────────
def environment() -> str:
    return T.environment()


def status() -> dict:
    env = environment()
    return {"environment": env, "language": LANG, "can_export": env == "staging", "can_import": env == "production",
            "confirm_phrase": CONFIRM_PHRASE, "max_package_bytes": MAX_PACKAGE_BYTES, "dry_run_valid_minutes": DRY_RUN_VALID_MINUTES,
            "required_countries": list(REQUIRED_COUNTRIES)}


def _require(env_wanted: str, code: str) -> None:
    env = environment()
    if env != env_wanted:
        raise TranslationError(code, 409, f"This operation is only available on the {env_wanted} server; this server is {env}.")


# ── fingerprints (fail closed) ──────────────────────────────────────────────────────────────────────────────────────────
def _valid_fp(v) -> bool:
    return isinstance(v, str) and bool(_FP_RE.match(v))


def _client_nodes() -> list:
    """host:port of the servers the connected MongoDB client knows (no credentials). [] when it cannot say."""
    try:
        nodes = T.db.client.nodes
    except Exception:
        return []
    if not isinstance(nodes, (set, frozenset, list, tuple)):
        return []
    out = []
    for n in nodes:
        if isinstance(n, (tuple, list)) and len(n) == 2 and isinstance(n[0], str) and n[0]:
            out.append(f"{n[0]}:{n[1]}")
    return sorted(out)


def _client_identity() -> str:
    db_name = getattr(T.db, "name", "")
    nodes = _client_nodes()
    if not nodes or not isinstance(db_name, str) or not db_name:
        return ""
    return X.sha256_hex(X.canonical_json({"nodes": [n.lower() for n in nodes], "db": db_name}))      # same recipe as X.fingerprint


def _uri_identity() -> str:
    uri = os.getenv("MONGO_URL", "")
    db_name = getattr(T.db, "name", "")
    if not uri or not isinstance(db_name, str) or not db_name:
        return ""
    try:
        return X.fingerprint(uri, db_name)
    except Exception:
        return ""


def _uuid_hex(u) -> str:
    """Hex of a collection UUID as the driver returns it (uuid.UUID, or 16-byte BSON binary). '' for anything else / the nil UUID."""
    if isinstance(u, uuid.UUID):
        raw = u.bytes
    elif isinstance(u, (bytes, bytearray)) and len(u) == 16:
        raw = bytes(u)
    else:
        return ""
    return "" if raw == bytes(16) else raw.hex()


def _collection_uuid() -> str:
    """The UUID MongoDB assigned to the existing `translation_languages` collection of THIS database ('' when it cannot be read).
    Read-only: listCollections with a name filter. It never creates a collection and never writes."""
    try:
        rows = list(T.db.list_collections(filter={"name": T.LANGS}))
    except Exception:
        return ""
    if len(rows) != 1 or not isinstance(rows[0], dict):
        return ""
    info = rows[0].get("info")
    return _uuid_hex(info.get("uuid")) if isinstance(info, dict) else ""


def _db_identity() -> str:
    """One-way identity of the database ITSELF (not of how this server reaches it): hash of the collection UUID. Two different MongoDB
    deployments never share it, even behind the same host:port; the same database always returns the same value. '' when unavailable."""
    u = _collection_uuid()
    return X.sha256_hex(X.canonical_json({"collection": T.LANGS, "uuid": u})) if u else ""


def identity_set() -> dict:
    """{"db": database identity or "", "hosts": [valid host-based identities]} of THIS server. At least one valid identity is required,
    otherwise the operation is REFUSED (the same-database protection is never skipped)."""
    hosts = []
    for fp in (_client_identity(), _uri_identity()):
        if _valid_fp(fp) and fp not in hosts:
            hosts.append(fp)
    db_id = _db_identity()
    db_id = db_id if _valid_fp(db_id) else ""
    if not hosts and not db_id:
        raise TranslationError("fingerprint_unavailable", 409, "This server's database identity could not be established, so the "
                               "same-database protection cannot run. Nothing was done.")
    return {"db": db_id, "hosts": hosts}


def identities() -> list:
    """All valid identities of this server, the database identity first when available. Refuses when there is none."""
    ids = identity_set()
    return ([ids["db"]] if ids["db"] else []) + ids["hosts"]


def same_database(pkg: dict, ids: dict) -> tuple:
    """(is_same, basis). Primary: the database identity, when BOTH the package and this server have one (equal = same, different = different,
    whatever host:port says). Fallback: the host-based identities, when either side lacks it. Nothing comparable = refused (fail closed)."""
    pkg_db = pkg.get("source_db_id") or ""
    if pkg_db and ids["db"]:
        return pkg_db == ids["db"], "database_id"
    pkg_hosts = [f for f in pkg["source_fingerprints"] if f != pkg_db]
    if pkg_hosts and ids["hosts"]:
        return bool(set(pkg_hosts) & set(ids["hosts"])), "host_fallback"
    raise TranslationError("fingerprint_unavailable", 409, "The package and this server have no identity of the same kind to compare, so the "
                           "same-database protection cannot run. Export the package again from Staging. Nothing was done.")


# ── required unique index (read-only verification) ─────────────────────────────────────────────────────────────────────────
MAPPING_INDEX_NAME = "translation_language_countries_lang"


def _index_info() -> dict:
    return T.db[T.LANG_COUNTRIES].index_information()           # read-only; never creates, drops or changes an index


def require_mapping_index() -> None:
    """The country-mapping freeze relies on the unique index on translation_language_countries.lang (the dashboard's conditional write
    collides with it to be refused). Verify, read-only, that it exists with the exact name, key {lang: 1} and unique=true (and is not a
    partial index). Missing, wrong or unverifiable -> the operation is refused. Nothing is ever created, dropped or altered here."""
    try:
        info = _index_info().get(MAPPING_INDEX_NAME)
        ok = (isinstance(info, dict) and [tuple(k) for k in (info.get("key") or [])] == [("lang", 1)] and info.get("unique") is True
              and not info.get("partialFilterExpression"))
    except Exception:
        ok = False
    if not ok:
        raise TranslationError("mapping_index_unavailable", 409, "The required unique index on the country-mapping collection "
                               f"({MAPPING_INDEX_NAME} on lang) is missing, incorrectly defined or could not be verified, so the country-mapping "
                               "protection is unavailable. Nothing was done. This tool does not create or change indexes.")


def _refused(e: X.TransferError, code: str = "transfer_refused", status: int = 409) -> TranslationError:
    return TranslationError(code, status, str(e)[:600])      # the tool's messages never contain connection strings or translation text


# ── locking ─────────────────────────────────────────────────────────────────────────────────────────────────────────────
class _Busy:
    """Context manager: one operation at a time in this process, and (apply only) one in the whole environment via a lock document
    that carries a random token. refresh() proves the token is still held and extends the lock; it is called before every write phase."""

    def __init__(self, db_lock: bool = False, owner: str = ""):
        self.db_lock, self.owner, self.held, self.token = db_lock, owner[:40], False, os.urandom(8).hex()

    def __enter__(self):
        if not _local.acquire(blocking=False):
            raise TranslationError("transfer_busy", 409, "Another transfer operation is running. Wait for it to finish.")
        try:
            if self.db_lock:
                self._take_db_lock()
        except BaseException:
            _local.release()
            raise
        self.held = True
        return self

    def _take_db_lock(self):
        from pymongo.errors import DuplicateKeyError
        coll = T.db[LOCK_COLLECTION]
        for _ in range(2):
            now = datetime.utcnow()
            try:
                coll.insert_one({"_id": "transfer", "token": self.token, "owner": self.owner, "at": now, "expires": now + timedelta(minutes=LOCK_MINUTES)})
                return
            except DuplicateKeyError:
                coll.delete_one({"_id": "transfer", "expires": {"$lt": now}})        # a crashed run's stale lock only
        raise TranslationError("transfer_busy", 409, "A transfer is already in progress (or was interrupted less than "
                               f"{LOCK_MINUTES} minutes ago). Try again later.")

    def refresh(self) -> None:
        """Atomically: still ours and not expired -> extend; otherwise stop before anything else is written."""
        if not self.db_lock:
            return
        now = datetime.utcnow()
        r = T.db[LOCK_COLLECTION].update_one({"_id": "transfer", "token": self.token, "expires": {"$gte": now}},
                                             {"$set": {"expires": now + timedelta(minutes=LOCK_MINUTES)}})
        if r.matched_count != 1:
            raise TranslationError("transfer_lock_lost", 409, "The transfer lock is no longer held by this operation, so it was stopped "
                                   "before writing further. Run the dry run again.")

    def __exit__(self, *exc):
        try:
            if self.db_lock:
                T.db[LOCK_COLLECTION].delete_one({"_id": "transfer", "token": self.token})
        finally:
            if self.held:
                _local.release()
        return False


# ── package helpers ───────────────────────────────────────────────────────────────────────────────────────────────────────
def _sha(data: dict) -> str:
    return X.sha256_hex(X.canonical_json(data))


def _malformed(msg: str = "The package structure is malformed.") -> TranslationError:
    return TranslationError("package_malformed", 422, msg)


def _shape_check(pkg) -> None:
    if not isinstance(pkg, dict):
        raise _malformed("The file is not a transfer package.")
    data = pkg.get("data")
    if not isinstance(data, dict):
        raise _malformed()
    for name in ("languages", "keys", "versions"):
        items = data.get(name)
        if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
            raise _malformed()
    for k in data["keys"]:
        if "placeholders" in k and not isinstance(k["placeholders"], list):
            raise _malformed()


def parse_package(raw: bytes, filename: str = "") -> dict:
    """Bytes of an uploaded file -> a validated package dict. Reads nothing from the database. Raises TranslationError (never a bare 500)."""
    if not raw:
        raise TranslationError("package_empty", 422, "The file is empty.")
    if len(raw) > MAX_PACKAGE_BYTES:
        raise TranslationError("package_too_large", 413, f"The file is larger than {MAX_PACKAGE_BYTES // (1024 * 1024)} MB.")
    if filename and not filename.lower().endswith(".json"):
        raise TranslationError("package_not_json", 422, "Upload the transfer.json file exported from Staging.")
    try:
        pkg = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise TranslationError("package_unreadable", 422, "The file is not valid JSON text.")
    _shape_check(pkg)
    try:
        problems = X.validate_package(pkg)                    # the tool's validation, unchanged and not weakened
    except TranslationError:
        raise
    except Exception:
        raise _malformed()
    if problems:
        raise TranslationError("package_invalid", 422, {"problems": problems[:15], "total": len(problems)})
    if pkg.get("source_environment") != "staging":
        raise TranslationError("wrong_source_environment", 409, f"The package was exported from {pkg.get('source_environment')!r}; only a staging package is accepted.")
    data = pkg["data"]
    scope = []
    if sorted(str(l.get("code")) for l in data["languages"]) != sorted(ALLOWED_LANGS):
        scope.append("the package must contain exactly the language " + ", ".join(ALLOWED_LANGS))
    elif any(l.get("bundled") not in (None, False) for l in data["languages"]):
        scope.append("the transferred language must not be marked as bundled")
    elif data["languages"][0].get("status") != "active":
        scope.append("the Arabic language must be active (published) in the package")
    if not data["versions"] or any(v.get("lang") not in ALLOWED_LANGS or v.get("track") not in TRACKS for v in data["versions"]):
        scope.append("the package must contain only the published app text of " + ", ".join(ALLOWED_LANGS))
    if any(k.get("group") not in KEY_GROUPS for k in data["keys"]):
        scope.append("the key registry must contain app keys only (legal-group keys are not part of this transfer)")
    if scope:
        raise TranslationError("package_out_of_scope", 422, "; ".join(scope))
    fps, db_id = pkg.get("source_fingerprints"), pkg.get("source_db_id")
    ok = (_valid_fp(pkg.get("source_fingerprint")) and isinstance(fps, list) and 1 <= len(fps) <= 3 and all(_valid_fp(f) for f in fps)
          and pkg["source_fingerprint"] in fps)
    if ok and db_id is not None:                  # optional database identity: valid, listed, and the package's primary identity
        ok = _valid_fp(db_id) and db_id in fps and pkg["source_fingerprint"] == db_id
    if not ok:
        raise TranslationError("package_fingerprint_invalid", 422, "The package does not carry a valid source database identity, so it "
                               "cannot be checked against this server. Export it again from Staging.")
    return pkg


# ── export (staging, read-only) ──────────────────────────────────────────────────────────────────────────────────────────
def export_package(lang: str = "ar") -> dict:
    """Returns {"package": {...}, "summary": {...}}. Staging only. Reads the database with find() only."""
    _require("staging", "transfer_export_staging_only")
    lang = str(lang or "").strip()
    if lang not in ALLOWED_LANGS:
        raise TranslationError("language_not_allowed", 422, "Only Arabic (ar) can be exported with this feature.")
    ids_set = identity_set()                                   # refuses (fail closed) when this server's identity is unknown
    ids = ([ids_set["db"]] if ids_set["db"] else []) + ids_set["hosts"]
    require_mapping_index()
    if T.db[T.LANGS].find_one({"code": lang}) is None:
        raise TranslationError("unknown_language", 404)
    with _Busy():
        try:
            pkg = X.export_package(T.db, "staging", TRACKS, ids[0])
        except X.TransferError as e:
            raise _refused(e, "export_refused")
        data = pkg["data"]
        data["languages"] = [l for l in data["languages"] if l["code"] == lang]
        data["versions"] = [v for v in data["versions"] if v["lang"] == lang and v["track"] in TRACKS]
        # The tool exports its whole key registry for every track it is asked about (the tool is generic). This transfer carries the
        # app keys only: legal-group keys are dropped here, and a package that still contains them is refused on import.
        data["keys"] = [k for k in data["keys"] if k.get("group") in KEY_GROUPS]
        if not data["versions"]:
            raise TranslationError("nothing_published", 409, "Arabic has no published app text on this server; nothing to export.")
        pkg["tracks"] = list(TRACKS)
        pkg["counts"] = {"languages": len(data["languages"]), "keys": len(data["keys"]), "versions": len(data["versions"])}
        pkg["content_sha256"] = _sha(data)
        pkg["source_fingerprint"] = ids[0]              # the database identity when available (the tool's own equality check uses this one)
        pkg["source_fingerprints"] = ids
        if ids_set["db"]:
            pkg["source_db_id"] = ids_set["db"]         # a one-way hash of a collection UUID: no host name, user name, password or connection string
        problems = X.validate_package(pkg)
        if problems:
            raise TranslationError("export_invalid", 422, {"problems": problems[:15], "total": len(problems)})
        if any(l.get("bundled") not in (None, False) for l in data["languages"]) or data["languages"][0].get("status") != "active":
            raise TranslationError("export_refused", 409, "Arabic must be active and not bundled on Staging to be exported.")
        return {"package": pkg, "summary": summarize(pkg)}


def summarize(pkg: dict) -> dict:
    data = pkg["data"]
    v = data["versions"][0]
    return {"source_environment": pkg["source_environment"], "created_at": pkg.get("created_at"), "package_sha256": pkg["content_sha256"],
            "language": {k: data["languages"][0].get(k) for k in ("code", "name_en", "name_native", "direction", "status")},
            "keys": len(data["keys"]), "values": len(v["strings"]), "track": v["track"], "version": v["version"], "version_hash": v["hash"],
            "published_at": v.get("published_at")}


# ── production: planning ──────────────────────────────────────────────────────────────────────────────────────────────────
def _raw_countries():
    """The stored country list of ar exactly as saved, sorted (None = no mapping document)."""
    d = T.db[T.LANG_COUNTRIES].find_one({"lang": LANG})
    if d is None:
        return None
    c = d.get("countries")
    return sorted(str(x) for x in c) if isinstance(c, list) else ["<invalid>"]


def _mapping_state(prod_status) -> dict:
    required = sorted(REQUIRED_COUNTRIES)
    try:
        T.clean_countries(required)
        supported = True
    except TranslationError:
        supported = False
    existing = _raw_countries()
    conflicts = []
    if not supported:
        action = "conflict"
        conflicts.append("Jordan (JO) and Saudi Arabia (SA) are not both in this server's country master; the Arabic mapping cannot be set.")
    elif prod_status == "active":
        if existing == required:
            action = "already_correct"
        else:
            action = "conflict"
            conflicts.append("Arabic is already ACTIVE in Production and its country mapping is "
                             f"{', '.join(existing) if existing else 'empty'}, not exactly Jordan and Saudi Arabia (JO, SA). "
                             "This tool never edits the mapping of an active language; correct it in Production first.")
    elif existing == required:
        action = "preserve"
    elif not existing:
        action = "set"
    else:
        action = "conflict"
        conflicts.append(f"The Production Arabic country mapping is {', '.join(existing)}, not exactly Jordan and Saudi Arabia (JO, SA). "
                         "This tool does not overwrite a different mapping; correct it in the dashboard and run the dry run again.")
    return {"required": required, "existing": existing or [], "has_document": existing is not None, "action": action, "conflicts": conflicts}


def _working_copy(pkg: dict, prod_status) -> dict:
    """The copy handed to the tool. The language is planned as a DRAFT (or as active when Production already has it active), so that the
    tool inserts it inactive and an existing Production draft is recognised as the same language instead of a conflict. Activation is a
    separate, ordered step after the mapping. Names, direction, keys, values and the version are untouched, and the version hash does not
    include the language status."""
    w = copy.deepcopy(pkg)
    lang = w["data"]["languages"][0]
    if prod_status == "active":
        lang["status"] = "active"
    elif prod_status in (None, "draft"):
        lang["status"] = "draft"                       # (a 'disabled' Production language keeps the package status -> conflict)
    w["content_sha256"] = _sha(w["data"])
    return w


def _plan(pkg: dict) -> dict:
    ids = identity_set()                               # refuses (fail closed) when this server's identity is unknown
    same, basis = same_database(pkg, ids)
    if same:
        raise TranslationError("same_database", 409, "This server's database is the same one the package was exported from. Refused.")
    # The tool compares the package's first identity (source_fingerprint) with the target identity it is given: give it the SAME kind.
    tool_target = ids["db"] if basis == "database_id" else (ids["hosts"][0] if ids["hosts"] else "")
    cur = T.db[T.LANGS].find_one({"code": LANG})
    prod_status = cur.get("status") if cur else None
    try:
        plan = X.plan_import(_working_copy(pkg, prod_status), T.db, "production", pkg["source_fingerprint"], tool_target)
    except X.TransferError as e:
        raise _refused(e)
    plan["identity_basis"] = basis
    plan["package_sha256"] = pkg["content_sha256"]    # the tool's own audit entry carries the ORIGINAL package hash
    mapping = _mapping_state(prod_status)
    plan["conflicts"] = list(plan["conflicts"]) + mapping["conflicts"]
    missing = {c: len(plan["insert"][c]) for c in plan["insert"]}
    total = sum(missing.values())
    if prod_status == "active" and total:
        plan["conflicts"].append(
            f"Arabic is already ACTIVE in Production and {total} record(s) are missing ({missing[T.KEYS]} keys, {missing[T.VALUES]} values, "
            f"{missing[T.VERSIONS]} versions, {missing[T.LANGS]} languages). This tool never inserts into an active language, because customers "
            "could see partially transferred text, and it never deactivates one automatically. Nothing was changed; resolve it by hand.")
    plan["panel"] = {"prod_status": prod_status, "mapping": mapping, "will_activate": prod_status != "active", "to_insert": total,
                     "no_op": prod_status == "active" and total == 0 and not plan["conflicts"]}
    return plan


def _language_differences(pkg: dict, plan: dict) -> list:
    out = []
    working = _working_copy(pkg, plan["panel"]["prod_status"])["data"]["languages"][0]
    cur = T.db[T.LANGS].find_one({"code": LANG})
    if cur is not None:
        for f in _LANG_FIELDS:
            if cur.get(f) != working.get(f):
                out.append({"language": LANG, "field": f, "production": cur.get(f), "package": working.get(f)})
    return out


def _existing(pkg: dict) -> dict:
    cur = T.db[T.LANGS].find_one({"code": LANG})
    cm = T.db[T.LANG_COUNTRIES].find_one({"lang": LANG})
    countries = (cm or {}).get("countries") or []
    return {"language": ({k: cur.get(k) for k in ("code", "name_en", "name_native", "direction", "status")} if cur else None),
            "country_mapping": sorted(str(c) for c in countries) if isinstance(countries, list) else [],
            "keys": T.db[T.KEYS].count_documents({}), "values": T.db[T.VALUES].count_documents({"lang": LANG}),
            "versions": T.db[T.VERSIONS].count_documents({"lang": LANG})}


def _steps(plan: dict) -> list:
    p, m = plan["panel"], plan["panel"]["mapping"]
    ins = {c: len(plan["insert"][c]) for c in plan["insert"]}
    names = " and ".join(COUNTRY_NAMES[c] for c in REQUIRED_COUNTRIES)
    out = []
    if p["prod_status"] is None:
        out.append(f"Insert the Arabic language record as a DRAFT (not served) and {ins[T.KEYS]} keys, {ins[T.VALUES]} values, {ins[T.VERSIONS]} published version.")
    elif p["prod_status"] == "draft":
        out.append(f"Adopt the existing Production Arabic DRAFT in place (it is not deleted or replaced); insert {ins[T.KEYS]} keys, {ins[T.VALUES]} values, "
                   f"{ins[T.VERSIONS]} published version. Existing identical records are skipped.")
    elif p["prod_status"] == "active":
        out.append("Production Arabic is already ACTIVE. " + ("Everything in the package is already there and identical: nothing to do, nothing will be written."
                                                          if p["to_insert"] == 0 else "Records are missing, so this is a CONFLICT: nothing is inserted into an active language."))
    else:
        out.append(f"Production Arabic is {p['prod_status']}; this is reported as a conflict.")
    if m["action"] == "set":
        out.append(f"Set the Arabic country mapping to {names} (it is empty now). Audited. Arabic is still a draft at this point, so nobody is offered it.")
    elif m["action"] == "preserve":
        out.append(f"Keep the existing Arabic country mapping ({', '.join(m['existing'])}); it is already exactly {names}. Not rewritten.")
    elif m["action"] == "already_correct":
        out.append(f"The Arabic country mapping is already exactly {names}; not changed.")
    if m["action"] != "conflict" and p["will_activate"]:
        out.append("Read the mapping back; it must be exactly " + names + " before anything else happens.")
        out.append(f"Freeze the Arabic country mapping for up to {FREEZE_MINUTES} minutes with one atomic write that only succeeds while it is exactly {names}; "
                   "the dashboard cannot change it meanwhile. Other languages' mappings are not affected.")
        out.append("Re-confirm the freeze and the mapping atomically, then switch Arabic from draft to ACTIVE (one compare-and-set). Audited.")
        out.append("Read the public manifest back as a safety net, then release the freeze.")
    return out


def check_package(raw: bytes, filename: str = "") -> dict:
    """Production dry run. Validates the package, compares it with THIS database and returns a report. Writes no translation data."""
    _require("production", "transfer_import_production_only")
    pkg = parse_package(raw, filename)
    require_mapping_index()
    with _Busy():
        plan = _plan(pkg)
        s = summarize(pkg)
        conflicts = list(plan["conflicts"])
        panel = plan["panel"]
        mapping = panel["mapping"]
        would = {c: len(plan["insert"][c]) for c in plan["insert"]}
        return {
            "source_environment": pkg["source_environment"], "target_environment": "production",
            "package_sha256": pkg["content_sha256"], "language": s["language"], "keys_in_package": s["keys"], "values_in_package": s["values"],
            "published_version": {"track": s["track"], "version": s["version"], "hash": s["version_hash"], "published_at": s["published_at"]},
            "versions": plan["versions_view"], "existing_production": _existing(pkg),
            "would_insert": would, "skipped_identical": dict(plan["unchanged"]),
            "conflicts": conflicts[:50], "conflict_count": len(conflicts), "language_differences": _language_differences(pkg, plan),
            "no_op": bool(panel["no_op"]),
            "activation": {"production_language_status": panel["prod_status"] or "absent", "will_activate": panel["will_activate"],
                           "adopts_existing_draft": panel["prod_status"] == "draft", "after_transfer": "active",
                           "kill_switch_on": T.kill_switch_on()},
            "country_mapping": {"required": mapping["required"], "required_names": [COUNTRY_NAMES[c] for c in REQUIRED_COUNTRIES],
                                "existing": mapping["existing"], "action": mapping["action"]},
            "steps": _steps(plan),
            "validation_errors": [], "can_apply": not conflicts,
            "identity_check": plan.get("identity_basis"),            # "database_id" (collection UUID) or "host_fallback"; never a host name
            "note": "Dry run: nothing was written. Nothing is overwritten or deleted. The kill switch, audit trail and drafts are not transferred.",
            "audit_details": {"package_sha256": pkg["content_sha256"], "conflicts": len(conflicts), "would_insert": would, "bytes": len(raw),
                              "mapping_action": mapping["action"], "will_activate": panel["will_activate"],
                              "identity_check": plan.get("identity_basis")},
            "hash": pkg["content_sha256"],
        }


# ── production: apply ───────────────────────────────────────────────────────────────────────────────────────────────────────
def dry_run_recorded(package_sha256: str) -> bool:
    """Has a successful, conflict-free dry run of THIS package been recorded (in this environment's audit trail) recently?"""
    since = datetime.utcnow() - timedelta(minutes=DRY_RUN_VALID_MINUTES)
    return T.db["translation_audit"].find_one({"action": "transfer_dry_run", "outcome": "ok", "details.package_sha256": package_sha256,
                                               "details.conflicts": 0, "at": {"$gte": since}}) is not None


def _audit_step(action: str, admin: dict, outcome: str, details: dict, strict: bool = False) -> None:
    audit.record(action, admin, outcome, environment=T.environment(), lang=LANG, details=details, strict=strict)


def _audit_failed(action: str, admin: dict, exc: BaseException, extra: dict = None) -> None:
    """Closes a "started" entry of a sub-step with a "failed" entry (error CODE only, no text from the package). Best effort: a problem in
    the audit write itself must not hide the original error, which is re-raised by the caller and recorded by the outer transfer_apply."""
    try:
        d = {"error": str(getattr(exc, "code", "") or type(exc).__name__)[:80]}
        d.update(extra or {})
        _audit_step(action, admin, "failed", d)
    except Exception:
        pass


def _set_mapping(actor: str, admin: dict, before: list) -> None:
    _audit_step("transfer_set_countries", admin, "started", {"before": before, "after": list(REQUIRED_COUNTRIES)}, strict=True)
    try:
        T.set_language_countries(LANG, list(REQUIRED_COUNTRIES), actor)               # upsert of the ONE mapping row of `ar`
    except Exception as e:
        _audit_failed("transfer_set_countries", admin, e, {"before": before})
        raise
    _audit_step("transfer_set_countries", admin, "ok", {"before": before, "after": list(REQUIRED_COUNTRIES)})


def _verify_mapping() -> None:
    if _raw_countries() != sorted(REQUIRED_COUNTRIES):
        raise TranslationError("mapping_verification_failed", 409, "The Arabic country mapping is not exactly Jordan and Saudi Arabia, so Arabic "
                               "was NOT activated. It remains a draft.")


def _freeze_mapping(token: str, actor: str) -> None:
    """One atomic conditional write on the Arabic mapping row: it matches only while the mapping is EXACTLY {JO, SA} and nobody else holds an
    unexpired freeze. After it, services.translations.set_language_countries refuses to change this row. No match = the mapping changed (or is
    locked) since it was verified: stop, Arabic stays a draft."""
    now = datetime.utcnow()
    r = T.db[T.LANG_COUNTRIES].update_one(
        {"lang": LANG, "countries": {"$all": list(REQUIRED_COUNTRIES), "$size": len(REQUIRED_COUNTRIES)},
         "$or": [{"transfer_freeze": {"$exists": False}}, {"transfer_freeze.until": {"$lt": now}}]},
        {"$set": {"transfer_freeze": {"token": token, "by": actor, "until": now + timedelta(minutes=FREEZE_MINUTES)}}})
    if r.matched_count != 1:
        raise TranslationError("mapping_changed", 409, "The Arabic country mapping changed or is locked, so Arabic was NOT activated. It remains a draft.")


def _confirm_freeze(token: str) -> None:
    """The last check before the switch, atomic: still our freeze, not expired, and the mapping is still exactly {JO, SA}."""
    now = datetime.utcnow()
    r = T.db[T.LANG_COUNTRIES].update_one(
        {"lang": LANG, "transfer_freeze.token": token, "transfer_freeze.until": {"$gte": now},
         "countries": {"$all": list(REQUIRED_COUNTRIES), "$size": len(REQUIRED_COUNTRIES)}},
        {"$set": {"transfer_freeze.until": now + timedelta(minutes=FREEZE_MINUTES)}})
    if r.matched_count != 1:
        raise TranslationError("mapping_changed", 409, "The Arabic country mapping changed or its lock was lost, so Arabic was NOT activated. It remains a draft.")


def _release_freeze(token: str) -> None:
    try:
        T.db[T.LANG_COUNTRIES].update_one({"lang": LANG, "transfer_freeze.token": token}, {"$unset": {"transfer_freeze": ""}})
    except Exception:
        pass            # an unreleased freeze expires by itself after FREEZE_MINUTES


def _activate(actor: str, admin: dict, token: str) -> None:
    if T.db[T.VERSIONS].find_one({"lang": LANG, "track": "app"}) is None:
        raise TranslationError("activation_refused", 409, "Arabic has no published app version in Production; it was NOT activated.")
    _confirm_freeze(token)
    _hook("before_activate")
    _audit_step("transfer_activate", admin, "started", {"from": "draft", "to": "active", "countries": list(REQUIRED_COUNTRIES)}, strict=True)
    recorded = False
    try:
        _confirm_freeze(token)                      # the strict audit write sat in between: confirm again, atomically, right before the switch
        r = T.db[T.LANGS].update_one({"code": LANG, "status": "draft"}, {"$set": {"status": "active"}})
        if r.matched_count != 1:
            raise TranslationError("activation_refused", 409, "The Arabic language record was not a draft when activation ran; nothing was changed.")
        ok = False
        try:
            mf = T.public_manifest()
            if mf.get("kill_switch"):
                ok = _raw_countries() == sorted(REQUIRED_COUNTRIES)                    # the kill switch hides every language; mapping is checked directly
            else:
                entry = [l for l in mf.get("languages", []) if l.get("code") == LANG]
                ok = (len(entry) == 1 and entry[0].get("countries") == sorted(REQUIRED_COUNTRIES)
                      and (mf.get("language_countries") or {}).get(LANG) == sorted(REQUIRED_COUNTRIES))
        except Exception:
            ok = False
        if not ok:                                  # safety net only: the freeze should make this unreachable
            T.db[T.LANGS].update_one({"code": LANG, "status": "active"}, {"$set": {"status": "draft"}})
            recorded = True
            _audit_step("transfer_activate", admin, "failed", {"rolled_back_to": "draft"})
            raise TranslationError("activation_rolled_back", 409, "After activation the published manifest did not show Arabic restricted to "
                                   "Jordan and Saudi Arabia, so the activation was rolled back (Arabic is a draft again).")
    except Exception as e:
        if not recorded:
            _audit_failed("transfer_activate", admin, e)
        raise
    _audit_step("transfer_activate", admin, "ok", {"from": "draft", "to": "active", "countries": list(REQUIRED_COUNTRIES)})


def apply_package(raw: bytes, filename: str, confirm_phrase: str, expected_sha256: str, admin) -> dict:
    """Production apply. Every precondition is checked on the server. Order: tool insert (language as draft) -> mapping -> verify -> activate."""
    _require("production", "transfer_import_production_only")
    admin = admin if isinstance(admin, dict) else {"id": str(admin or "dashboard")}
    actor = str(admin.get("id") or "dashboard")[:40]
    if confirm_phrase != CONFIRM_PHRASE:          # exact: no trimming, no case folding
        raise TranslationError("confirmation_required", 422, f"Type {CONFIRM_PHRASE} exactly to confirm.")
    pkg = parse_package(raw, filename)
    identities()                                    # fail closed before anything else
    require_mapping_index()
    sha = pkg["content_sha256"]
    if str(expected_sha256 or "").strip() != sha:
        raise TranslationError("package_changed", 409, "This file is not the package that was checked. Run the dry run again with this file.")
    if not dry_run_recorded(sha):
        raise TranslationError("dry_run_required", 409, f"Run a dry run of this exact package first (valid for {DRY_RUN_VALID_MINUTES} minutes, no conflicts).")
    with _Busy(db_lock=True, owner=actor) as lock:
        _hook("locked")
        plan = _plan(pkg)                           # planned again NOW: never applies a stale plan
        if plan["conflicts"]:
            raise TranslationError("conflicts", 409, {"conflicts": plan["conflicts"][:50], "total": len(plan["conflicts"]),
                                                      "language_differences": _language_differences(pkg, plan)})
        panel = plan["panel"]
        _hook("before_write_check")
        lock.refresh()                              # the token must still be ours before the first write
        if panel["to_insert"]:
            try:
                written = X.apply_plan(plan, T.db, pkg["source_environment"], actor=actor)
            except X.TransferError as e:
                raise _refused(e, "apply_failed", 500)
        else:
            written = {c: 0 for c in plan["insert"]}   # nothing to insert: the tool is not even called (an active, identical Arabic is a pure no-op)
        _hook("after_insert")
        try:
            lock.refresh()
            if panel["mapping"]["action"] == "set":
                _set_mapping(actor, admin, panel["mapping"]["existing"])
            _hook("after_mapping")
            _verify_mapping()
            if panel["will_activate"]:
                lock.refresh()
                _hook("before_freeze")
                _freeze_mapping(lock.token, actor)
                _hook("after_freeze")
                _activate(actor, admin, lock.token)
        except TranslationError as e:
            msg = e.detail if isinstance(e.detail, str) else ""
            raise TranslationError(e.code, e.status, ("The translations were inserted but the transfer did not finish: " + msg
                                                      + " Arabic is not active. Run the dry run again to resume.") if msg else None)
        finally:
            if panel["will_activate"]:
                _release_freeze(lock.token)
        return {"applied": True, "written": written, "package_sha256": sha, "published_version": summarize(pkg)["version"],
                "activated": panel["will_activate"], "mapping_action": panel["mapping"]["action"],
                "countries": list(REQUIRED_COUNTRIES),
                "no_op": bool(panel["no_op"]),
                "note": ("Nothing to do: Arabic is already active in Production and everything in the package is already there. Nothing was written."
                         if panel["no_op"] else
                         "Arabic is active and offered in Jordan and Saudi Arabia only. The dashboard Publish was not used and the kill switch is unchanged."),
                "audit_details": {"package_sha256": sha, "written": written, "mapping_action": panel["mapping"]["action"],
                                  "activated": panel["will_activate"]},
                "hash": sha}
