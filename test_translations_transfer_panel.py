"""TEMPORARY Translation Transfer panel (Staging -> Production, Arabic, Option B: Arabic becomes active, offered in JO + SA only).
Mock database only (mongomock): no network, no real database, no credentials. One in-memory database stands in for both environments:
"moving to production" = wipe the translation collections, switch the declared environment AND the (fake) MongoDB address, exactly like
test_translations_transfer.py does.
Run:  python -m pytest test_translations_transfer_panel.py -q -W ignore"""
import copy
import datetime as dt
import json
import os
import threading

import pytest

from routers import translation_transfer as TR
from services import translation_transfer_panel as P
from services import translations as T
from tools import transfer_translations as X
from translation_test_support import (DB, add_ar, audit_actions, client, editor, fake_super, publish, put, setup_env, super_admin,
                                      sync_fixture_keys, viewer, wipe_translation_data)
import translation_test_support as _S

_S.app.include_router(TR.router, prefix="/admin")   # the temporary router, mounted on the shared test app

BASE = "/admin/translations/transfer"
PHRASE = "TRANSFER ARABIC TO PRODUCTION"
JO_SA = ("JO", "SA")
URL = {"staging": "mongodb://user:pw@stg-host.example:27017/offro", "production": "mongodb://user:pw@prd-host.example:27017/offro"}
TRANSLATION_COLLECTIONS = (T.LANGS, T.KEYS, T.VALUES, T.VERSIONS, T.STATE, T.LANG_COUNTRIES)


@pytest.fixture(autouse=True)
def staging(monkeypatch):
    setup_env(monkeypatch, "staging")
    monkeypatch.setenv("MONGO_URL", URL["staging"])
    sync_fixture_keys()


def staged():
    h = super_admin()
    add_ar(h)
    assert put(h, "loginTitle", "مرحبا بك في عرض").status_code == 200
    assert put(h, "otpSent", "أرسلنا رمزا إلى {phone}").status_code == 200
    assert publish(h).status_code == 200
    return h


def export_bytes():
    r = client.post(BASE + "/export", headers=super_admin(), json={"lang": "ar"})
    assert r.status_code == 200, r.text
    return r.json()


def to_production(monkeypatch):
    wipe_translation_data()
    for c in (T.LANG_COUNTRIES, P.LOCK_COLLECTION):
        DB.drop_collection(c)
    T.ensure_indexes()
    setup_env(monkeypatch, "production")
    monkeypatch.setenv("MONGO_URL", URL["production"])


def upload(path, body, name="transfer.json", headers=None, **form):
    return client.post(BASE + path, headers=super_admin() if headers is None else headers, files={"file": (name, body, "application/json")}, data=form)


def snapshot(collections=TRANSLATION_COLLECTIONS):
    return {c: sorted(json.dumps(d, default=str, sort_keys=True) for d in DB[c].find({})) for c in collections}


def pkg_bytes(pkg):
    return json.dumps(pkg).encode()


def rehash(pkg):
    pkg["content_sha256"] = X.sha256_hex(X.canonical_json(pkg["data"]))
    return pkg


def ar_offer():
    """What the public manifest offers for Arabic right now: None (not offered) or the tuple of countries."""
    e = [l for l in T.public_manifest()["languages"] if l["code"] == "ar"]
    return tuple(e[0]["countries"]) if e else None


def prod_draft(mapping=JO_SA, **over):
    """An Arabic DRAFT language (and optionally its country mapping) as Production already has it."""
    doc = {"code": "ar", "name_en": "Arabic", "name_native": "العربية", "direction": "rtl", "status": "draft", "bundled": False,
           "created_by": "someone", "marker": "keep-me"}
    doc.update(over)
    DB.translation_languages.insert_one(doc)
    if mapping is not None:
        DB.translation_language_countries.insert_one({"lang": "ar", "countries": list(mapping), "updated_by": "someone", "marker": "keep-me"})


@pytest.fixture
def package(monkeypatch):
    """A real Arabic export made on staging; the environment is then production with an empty translation database."""
    staged()
    out = export_bytes()
    to_production(monkeypatch)
    return out["package"]


@pytest.fixture
def offer_log(monkeypatch):
    """After EVERY write to a translation collection, record what the public manifest offers for Arabic."""
    import mongomock.collection as mc
    log = []

    def wrap(name):
        orig = getattr(mc.Collection, name)

        def f(self, *a, **k):
            r = orig(self, *a, **k)
            if self.name.startswith("translation_") and self.name not in ("translation_audit", P.LOCK_COLLECTION):
                log.append((name, self.name, ar_offer()))
            return r
        monkeypatch.setattr(mc.Collection, name, f)
    for n in ("insert_one", "insert_many", "update_one", "update_many", "replace_one", "delete_one", "delete_many", "find_one_and_update"):
        wrap(n)
    return log



def run_apply(package, **over):
    form = {"confirm": PHRASE, "package_sha256": package["content_sha256"]}
    form.update(over)
    return upload("/apply", pkg_bytes(package), **form)


def dry_then_apply(package):
    rep = upload("/check", pkg_bytes(package)).json()
    assert rep.get("can_apply") is True, rep
    return run_apply(package)


# ── export ────────────────────────────────────────────────────────────────────────────────────────────────────────────────
class TestExport:
    def test_staging_export_succeeds_is_arabic_app_only_and_writes_nothing(self):
        staged()
        before = snapshot()
        r = client.post(BASE + "/export", headers=super_admin(), json={"lang": "ar"})
        assert r.status_code == 200
        out = r.json()
        pkg, s = out["package"], out["summary"]
        assert X.validate_package(pkg) == []
        assert pkg["source_environment"] == "staging" and pkg["tracks"] == ["app"]
        assert [l["code"] for l in pkg["data"]["languages"]] == ["ar"]
        assert [(v["lang"], v["track"]) for v in pkg["data"]["versions"]] == [("ar", "app")]
        assert s["package_sha256"] == pkg["content_sha256"] and s["values"] == 2 and s["keys"] == len(pkg["data"]["keys"])
        assert pkg["source_fingerprint"] in pkg["source_fingerprints"] and all(len(f) == 64 for f in pkg["source_fingerprints"])
        assert snapshot() == before                                   # read only
        assert "no-store" in r.headers["cache-control"]

    def test_export_contains_app_keys_only_legal_group_keys_are_dropped(self):
        staged()
        legal = dict(DB.translation_keys.find_one({"group": "app"}, {"_id": 0}))
        legal.update({"key": "legalOnlyKey", "group": "legal", "english": "Terms"})
        DB.translation_keys.insert_one(legal)
        pkg = export_bytes()["package"]
        assert {k["group"] for k in pkg["data"]["keys"]} == {"app"} and "legalOnlyKey" not in {k["key"] for k in pkg["data"]["keys"]}
        assert X.validate_package(pkg) == [] and pkg["counts"]["keys"] == len(pkg["data"]["keys"])

    def test_export_carries_no_credentials(self):
        staged()
        text = client.post(BASE + "/export", headers=super_admin(), json={"lang": "ar"}).text
        assert "pw@" not in text and "mongodb://" not in text and "stg-host" not in text

    def test_production_cannot_use_the_export_endpoint(self, monkeypatch):
        staged()
        to_production(monkeypatch)
        r = client.post(BASE + "/export", headers=super_admin(), json={"lang": "ar"})
        assert r.status_code == 409 and r.json()["detail"]["code"] == "transfer_export_staging_only"

    def test_unknown_environment_cannot_export_or_import(self, monkeypatch):
        staged()
        setup_env(monkeypatch, None)
        assert client.post(BASE + "/export", headers=super_admin(), json={"lang": "ar"}).status_code == 409
        assert upload("/check", b"{}").status_code == 409

    def test_only_arabic_can_be_exported_and_unpublished_arabic_is_refused(self):
        h = super_admin()
        assert client.post(BASE + "/export", headers=h, json={"lang": "hi"}).json()["detail"]["code"] == "language_not_allowed"
        assert client.post(BASE + "/export", headers=h, json={"lang": "ar"}).json()["detail"]["code"] == "unknown_language"
        add_ar(h)
        assert client.post(BASE + "/export", headers=h, json={"lang": "ar"}).status_code == 409      # nothing published yet

    def test_bundled_arabic_cannot_be_exported(self):
        staged()
        DB.translation_languages.update_one({"code": "ar"}, {"$set": {"bundled": True}})
        r = client.post(BASE + "/export", headers=super_admin(), json={"lang": "ar"})
        assert r.status_code in (409, 422)


# ── fingerprints: fail closed ─────────────────────────────────────────────────────────────────────────────────────────────
class TestFingerprints:
    def test_staging_export_refused_when_the_identity_is_empty(self, monkeypatch):
        staged()
        monkeypatch.delenv("MONGO_URL")
        before = snapshot()
        r = client.post(BASE + "/export", headers=super_admin(), json={"lang": "ar"})
        assert r.status_code == 409 and r.json()["detail"]["code"] == "fingerprint_unavailable"
        assert "package" not in r.text and snapshot() == before

    def test_staging_export_refused_when_the_identity_is_invalid(self, monkeypatch):
        staged()
        monkeypatch.setattr(P, "_uri_identity", lambda: "not-a-fingerprint")
        monkeypatch.setattr(P, "_client_identity", lambda: "ABC")
        assert client.post(BASE + "/export", headers=super_admin(), json={"lang": "ar"}).json()["detail"]["code"] == "fingerprint_unavailable"

    def test_production_check_and_apply_refused_when_the_identity_is_empty(self, package, monkeypatch):
        assert upload("/check", pkg_bytes(package)).json()["can_apply"] is True          # fine while the identity is known
        monkeypatch.delenv("MONGO_URL")
        before = snapshot()
        r = upload("/check", pkg_bytes(package))
        assert r.status_code == 409 and r.json()["detail"]["code"] == "fingerprint_unavailable"
        r = run_apply(package)
        assert r.status_code == 409 and r.json()["detail"]["code"] == "fingerprint_unavailable"
        assert snapshot() == before

    def test_production_refused_when_the_identity_is_invalid(self, package, monkeypatch):
        monkeypatch.setattr(P, "_uri_identity", lambda: "")
        monkeypatch.setattr(P, "_client_identity", lambda: "zz" * 32)
        assert upload("/check", pkg_bytes(package)).json()["detail"]["code"] == "fingerprint_unavailable"

    def test_same_database_by_address_is_refused_for_check_and_apply(self, package, monkeypatch):
        upload("/check", pkg_bytes(package))                                              # recorded while the addresses differ
        monkeypatch.setenv("MONGO_URL", URL["staging"])                                   # production now claims staging's database
        before = snapshot()
        r = upload("/check", pkg_bytes(package))
        assert r.status_code == 409 and r.json()["detail"]["code"] == "same_database"
        r = run_apply(package)
        assert r.status_code == 409 and r.json()["detail"]["code"] == "same_database"
        assert snapshot() == before

    def test_same_database_is_detected_from_the_connected_client_too(self, monkeypatch):
        monkeypatch.setattr(P, "_client_nodes", lambda: ["shared-cluster.example:27017"])
        staged()
        pkg = export_bytes()["package"]
        to_production(monkeypatch)
        monkeypatch.setattr(P, "_client_nodes", lambda: ["shared-cluster.example:27017"])     # different MONGO_URL, same connected cluster + db name
        r = upload("/check", pkg_bytes(pkg))
        assert r.status_code == 409 and r.json()["detail"]["code"] == "same_database"

    def test_package_without_a_valid_source_identity_is_refused(self, package):
        for mutate in (lambda p: p.pop("source_fingerprints"), lambda p: p.pop("source_fingerprint"),
                       lambda p: p.update(source_fingerprint="abc"), lambda p: p.update(source_fingerprints=[]),
                       lambda p: p.update(source_fingerprints=["x" * 64]), lambda p: p.update(source_fingerprint="a" * 64)):
            bad = copy.deepcopy(package)
            mutate(bad)
            r = upload("/check", pkg_bytes(bad))
            assert r.status_code == 422 and r.json()["detail"]["code"] == "package_fingerprint_invalid"

    def test_identity_never_contains_credentials(self):
        ids = P.identities()
        assert ids and all(len(i) == 64 for i in ids) and "pw" not in "".join(ids)


# ── production dry run ────────────────────────────────────────────────────────────────────────────────────────────────────
class TestDryRun:
    def test_valid_package_dry_run_reports_everything_and_writes_no_translation_data(self, package):
        before = snapshot()
        r = upload("/check", pkg_bytes(package))
        assert r.status_code == 200, r.text
        rep = r.json()
        assert rep["source_environment"] == "staging" and rep["target_environment"] == "production"
        assert rep["language"]["code"] == "ar" and rep["language"]["name_native"] == "العربية"
        assert rep["keys_in_package"] == len(package["data"]["keys"]) and rep["values_in_package"] == 2
        assert rep["published_version"]["version"] == 1 and rep["package_sha256"] == package["content_sha256"]
        assert rep["existing_production"]["language"] is None and rep["existing_production"]["values"] == 0
        assert rep["would_insert"]["translation_languages"] == 1 and rep["would_insert"]["translation_versions"] == 1
        assert rep["conflict_count"] == 0 and rep["conflicts"] == [] and rep["can_apply"] is True and rep["validation_errors"] == []
        assert rep["activation"]["will_activate"] is True and rep["activation"]["production_language_status"] == "absent"
        assert rep["country_mapping"]["required"] == ["JO", "SA"] and rep["country_mapping"]["action"] == "set"
        assert len(rep["steps"]) >= 5 and "ACTIVE" in " ".join(rep["steps"])
        assert snapshot() == before                                   # ZERO translation writes
        assert "transfer_dry_run" in audit_actions("ok")

    def test_dry_run_audit_holds_hashes_and_counts_not_translation_text(self, package):
        upload("/check", pkg_bytes(package))
        text = json.dumps(list(DB.translation_audit.find({}, {"_id": 0})), default=str, ensure_ascii=False)
        assert "مرحبا بك في عرض" not in text and package["content_sha256"] in text

    def test_staging_cannot_use_the_import_endpoints(self, monkeypatch):
        staged()
        pkg = export_bytes()["package"]
        r = upload("/check", pkg_bytes(pkg))
        assert r.status_code == 409 and r.json()["detail"]["code"] == "transfer_import_production_only"
        r = upload("/apply", pkg_bytes(pkg), confirm=PHRASE, package_sha256=pkg["content_sha256"])
        assert r.status_code == 409 and r.json()["detail"]["code"] == "transfer_import_production_only"

    def test_invalid_packages_are_rejected_before_any_database_work(self, package):
        before = snapshot()
        bad = copy.deepcopy(package)
        bad["data"]["versions"][0]["strings"]["loginTitle"] = "tampered"
        for body, code in ((b"", "package_empty"), (b"not json {", "package_unreadable"), (b"\xff\xfe\x00", "package_unreadable"),
                           (pkg_bytes(bad), "package_invalid"), (b"[]", "package_malformed"), (b"{}", "package_malformed")):
            r = upload("/check", body)
            assert r.status_code in (413, 422) and r.json()["detail"]["code"] == code, (code, r.text)
        assert upload("/check", pkg_bytes(package), name="transfer.exe").json()["detail"]["code"] == "package_not_json"
        assert upload("/check", b"x" * (P.MAX_PACKAGE_BYTES + 1)).json()["detail"]["code"] == "package_too_large"
        assert snapshot() == before

    def test_malformed_structures_return_422_never_500(self, package):
        before = snapshot()

        def case(fn):
            b = copy.deepcopy(package)
            fn(b)
            return b

        def login_key(b):
            return next(k for k in b["data"]["keys"] if k["key"] == "loginTitle")
        cases = [
            case(lambda b: b["data"].update(languages=["x"])),
            case(lambda b: b["data"].update(languages="x")),
            case(lambda b: b["data"].update(keys=[1, 2])),
            case(lambda b: b["data"].update(versions=[None])),
            case(lambda b: b.update(data=[])),
            case(lambda b: b.update(data=None)),
            rehash(case(lambda b: login_key(b).update(placeholders=5))),
            rehash(case(lambda b: login_key(b).update(max_length="abc"))),
            rehash(case(lambda b: b["data"]["versions"][0].update(strings=["a"]))),
            rehash(case(lambda b: b["data"]["versions"][0].update(strings={"loginTitle": 5}))),
            rehash(case(lambda b: b["data"]["languages"][0].update(code=["ar"]))),
        ]
        for c in cases:
            for path, extra in (("/check", {}), ("/apply", {"confirm": PHRASE, "package_sha256": "0" * 64})):
                r = upload(path, pkg_bytes(c), **extra)
                assert r.status_code == 422, (r.status_code, r.text[:200])
        assert snapshot() == before

    def test_path_like_file_names_are_harmless(self, package):
        assert upload("/check", pkg_bytes(package), name="../../etc/passwd.json").status_code == 200

    def test_wrong_source_environment_is_rejected(self, package):
        bad = copy.deepcopy(package)
        bad["source_environment"] = "production"
        r = upload("/check", pkg_bytes(bad))
        assert r.status_code == 409 and r.json()["detail"]["code"] == "wrong_source_environment"

    def test_wrong_target_environment_is_rejected(self, package, monkeypatch):
        setup_env(monkeypatch, "staging")                              # a staging server can never be an import target
        assert upload("/check", pkg_bytes(package)).json()["detail"]["code"] == "transfer_import_production_only"
        setup_env(monkeypatch, "production")
        DB.translation_versions.insert_one({"track": "app", "lang": "xx", "version": 1, "strings": {}, "hash": "h", "environment": "staging"})
        r = upload("/check", pkg_bytes(package))                      # a database holding staging-labelled versions is not production
        assert r.status_code == 409 and "labelled" in json.dumps(r.json())

    def test_package_scope_is_enforced(self, package):
        def with_(fn):
            b = copy.deepcopy(package)
            fn(b)
            return rehash(b)
        extra = with_(lambda b: (b["data"]["languages"].append({"code": "hi", "name_en": "Hindi", "name_native": "हिन्दी", "direction": "ltr",
                                                                 "status": "draft", "bundled": False}), b["counts"].update(languages=2)))
        assert upload("/check", pkg_bytes(extra)).json()["detail"]["code"] == "package_out_of_scope"
        bundled = with_(lambda b: b["data"]["languages"][0].update(bundled=True))
        r = upload("/check", pkg_bytes(bundled))
        assert r.status_code == 422 and "bundled" in json.dumps(r.json())
        draft = with_(lambda b: b["data"]["languages"][0].update(status="draft"))
        assert upload("/check", pkg_bytes(draft)).json()["detail"]["code"] == "package_out_of_scope"
        legal = with_(lambda b: b["data"]["keys"].append({**b["data"]["keys"][0], "key": "legalOnlyKey", "group": "legal"}))
        r = upload("/check", pkg_bytes(legal))
        assert r.status_code == 422 and "app keys only" in json.dumps(r.json())


# ── the existing Production Arabic draft and country mapping ─────────────────────────────────────────────────────────────────
class TestProductionDraft:
    def test_draft_with_correct_mapping_is_adopted_mapping_preserved_and_arabic_activated(self, package):
        prod_draft(JO_SA)
        draft_before, map_before = DB.translation_languages.find_one({"code": "ar"}), DB.translation_language_countries.find_one({"lang": "ar"})
        rep = upload("/check", pkg_bytes(package)).json()
        assert rep["can_apply"] is True and rep["conflict_count"] == 0
        assert rep["activation"]["adopts_existing_draft"] is True and rep["activation"]["will_activate"] is True
        assert rep["country_mapping"]["action"] == "preserve" and rep["country_mapping"]["existing"] == ["JO", "SA"]
        assert rep["skipped_identical"]["translation_languages"] == 1 and rep["would_insert"]["translation_languages"] == 0
        assert DB.translation_languages.find_one({"code": "ar"}) == draft_before and ar_offer() is None
        r = run_apply(package)
        assert r.status_code == 200, r.text
        lang = DB.translation_languages.find_one({"code": "ar"})
        assert lang["_id"] == draft_before["_id"] and lang["marker"] == "keep-me"                  # the SAME record, adopted in place
        assert lang["status"] == "active" and DB.translation_languages.count_documents({"code": "ar"}) == 1
        assert DB.translation_language_countries.find_one({"lang": "ar"}) == map_before            # not rewritten at all
        assert "transfer_set_countries" not in audit_actions("ok") and "transfer_activate" in audit_actions("ok")
        assert ar_offer() == JO_SA

    def test_draft_without_a_mapping_gets_exactly_jordan_and_saudi_arabia_before_activation(self, package):
        prod_draft(mapping=None)
        rep = upload("/check", pkg_bytes(package)).json()
        assert rep["country_mapping"]["action"] == "set" and rep["can_apply"] is True
        assert run_apply(package).status_code == 200
        assert DB.translation_language_countries.find_one({"lang": "ar"})["countries"] == ["JO", "SA"]
        assert DB.translation_languages.find_one({"code": "ar"})["status"] == "active"
        assert "transfer_set_countries" in audit_actions("ok")

    def test_draft_with_an_empty_mapping_is_set_not_left_worldwide(self, package):
        prod_draft(mapping=[])
        assert upload("/check", pkg_bytes(package)).json()["country_mapping"]["action"] == "set"
        assert run_apply(package).status_code == 200
        assert DB.translation_language_countries.find_one({"lang": "ar"})["countries"] == ["JO", "SA"] and ar_offer() == JO_SA

    def test_draft_with_a_different_mapping_is_a_conflict_and_nothing_changes(self, package):
        for countries in (["IN", "JO"], ["SA"], ["JO", "SA", "AE"]):
            DB.translation_languages.delete_many({})
            DB.translation_language_countries.delete_many({})
            prod_draft(countries)
            before = snapshot()
            rep = upload("/check", pkg_bytes(package)).json()
            assert rep["can_apply"] is False and rep["country_mapping"]["action"] == "conflict"
            assert any("country mapping" in c for c in rep["conflicts"])
            assert run_apply(package).json()["detail"]["code"] == "dry_run_required"
            assert snapshot() == before

    def test_draft_with_different_details_is_a_conflict_reported_exactly(self, package):
        prod_draft(JO_SA, name_native="عربي")
        before = snapshot()
        rep = upload("/check", pkg_bytes(package)).json()
        assert rep["can_apply"] is False and any("language ar already exists" in c for c in rep["conflicts"])
        assert {"language": "ar", "field": "name_native", "production": "عربي", "package": "العربية"} in rep["language_differences"]
        assert rep["existing_production"]["language"]["status"] == "draft" and rep["existing_production"]["country_mapping"] == ["JO", "SA"]
        assert snapshot() == before

    def test_draft_with_a_different_value_is_a_conflict(self, package):
        prod_draft(JO_SA)
        DB.translation_values.insert_one({"lang": "ar", "key": "loginTitle", "track": "app", "value": "draft text", "status": "draft"})
        before = snapshot()
        rep = upload("/check", pkg_bytes(package)).json()
        assert rep["can_apply"] is False and any("loginTitle" in c for c in rep["conflicts"]) and rep["existing_production"]["values"] == 1
        assert run_apply(package).status_code == 409
        assert snapshot() == before

    def test_a_disabled_production_arabic_is_a_conflict(self, package):
        prod_draft(JO_SA, status="disabled")
        rep = upload("/check", pkg_bytes(package)).json()
        assert rep["can_apply"] is False and any("language ar already exists" in c for c in rep["conflicts"])

    def test_an_already_active_arabic_with_the_wrong_mapping_is_a_conflict_and_is_never_edited(self, package):
        prod_draft(mapping=[], status="active")
        before = snapshot()
        rep = upload("/check", pkg_bytes(package)).json()
        assert rep["can_apply"] is False and rep["country_mapping"]["action"] == "conflict" and any("ACTIVE" in c for c in rep["conflicts"])
        assert snapshot() == before

    def test_other_languages_values_versions_and_mappings_are_untouched(self, package):
        DB.translation_languages.insert_one({"code": "hi", "name_en": "Hindi", "name_native": "हिन्दी", "direction": "ltr", "status": "active", "bundled": False})
        DB.translation_language_countries.insert_one({"lang": "hi", "countries": ["IN"]})
        DB.translation_language_countries.insert_one({"lang": "en", "countries": []})
        DB.translation_values.insert_one({"lang": "hi", "key": "loginTitle", "track": "app", "value": "नमस्ते", "status": "draft"})
        DB.translation_versions.insert_one({"track": "app", "lang": "hi", "version": 3, "strings": {"loginTitle": "नमस्ते"}, "hash": "h3", "environment": "production"})
        prod_draft(JO_SA)

        def others():
            return {"langs": list(DB.translation_languages.find({"code": {"$ne": "ar"}})), "maps": list(DB.translation_language_countries.find({"lang": {"$ne": "ar"}})),
                    "vals": list(DB.translation_values.find({"lang": {"$ne": "ar"}})), "vers": list(DB.translation_versions.find({"lang": {"$ne": "ar"}}))}
        before = others()
        assert dry_then_apply(package).status_code == 200
        assert others() == before
        assert DB.translation_values.count_documents({"lang": "ar"}) == 2


# ── apply ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────
class TestApply:
    def test_apply_needs_the_exact_phrase(self, package):
        assert upload("/check", pkg_bytes(package)).status_code == 200
        before = snapshot()
        for phrase in ("", "transfer arabic to production", PHRASE + " ", " " + PHRASE, "TRANSFER ARABIC", "yes"):
            r = run_apply(package, confirm=phrase)
            assert r.status_code == 422 and r.json()["detail"]["code"] == "confirmation_required", phrase
        assert snapshot() == before

    def test_apply_needs_a_prior_dry_run_of_the_same_package(self, package):
        before = snapshot()
        r = run_apply(package)
        assert r.status_code == 409 and r.json()["detail"]["code"] == "dry_run_required"
        assert snapshot() == before
        upload("/check", pkg_bytes(package))
        other = copy.deepcopy(package)
        other["data"]["versions"][0]["strings"]["otpSent"] = "نص آخر {phone}"
        other["data"]["versions"][0]["hash"] = X.hash_strings(other["data"]["versions"][0]["strings"])
        rehash(other)
        r = upload("/apply", pkg_bytes(other), confirm=PHRASE, package_sha256=other["content_sha256"])
        assert r.json()["detail"]["code"] == "dry_run_required"       # the dry run of a different package does not count
        assert snapshot() == before

    def test_apply_refuses_a_file_that_is_not_the_checked_one(self, package):
        upload("/check", pkg_bytes(package))
        r = run_apply(package, package_sha256="0" * 64)
        assert r.status_code == 409 and r.json()["detail"]["code"] == "package_changed"

    def test_a_dry_run_that_found_conflicts_does_not_unlock_apply(self, package):
        prod_draft(JO_SA, direction="ltr")
        before = snapshot()
        assert upload("/check", pkg_bytes(package)).json()["can_apply"] is False
        r = run_apply(package)
        assert r.status_code == 409 and r.json()["detail"]["code"] == "dry_run_required"
        assert snapshot() == before

    def test_conflicts_appearing_after_the_dry_run_stop_the_apply_and_change_nothing(self, package):
        assert upload("/check", pkg_bytes(package)).json()["can_apply"] is True
        prod_draft(JO_SA, direction="ltr")
        before = snapshot()
        r = run_apply(package)
        assert r.status_code == 409 and r.json()["detail"]["code"] == "conflicts"
        assert any("language ar" in c for c in r.json()["detail"]["detail"]["conflicts"])
        assert snapshot() == before

    def test_successful_apply_makes_arabic_active_for_jordan_and_saudi_arabia_only(self, package):
        DB.translation_state.insert_one({"_id": "state", "kill_switch": False, "note": "keep"})
        assert upload("/check", pkg_bytes(package)).json()["can_apply"] is True
        state_before = DB.translation_state.find_one({"_id": "state"})
        r = run_apply(package)
        assert r.status_code == 200, r.text
        out = r.json()
        assert out["applied"] is True and out["activated"] is True and out["mapping_action"] == "set" and out["countries"] == ["JO", "SA"]
        assert out["written"]["translation_versions"] == 1 and out["written"]["translation_languages"] == 1
        assert DB.translation_languages.find_one({"code": "ar"})["status"] == "active"
        assert DB.translation_language_countries.find_one({"lang": "ar"})["countries"] == ["JO", "SA"]
        v = DB.translation_versions.find_one({"lang": "ar", "track": "app"})
        assert v["version"] == 1 and v["hash"] == package["data"]["versions"][0]["hash"] and v["environment"] == "production"
        assert DB.translation_versions.count_documents({}) == 1                    # no extra version: the Publish flow was not run
        assert DB.translation_state.find_one({"_id": "state"}) == state_before    # kill switch untouched
        assert "publish" not in audit_actions() and {"transfer_apply", "transfer_import", "transfer_set_countries", "transfer_activate"} <= set(audit_actions("ok"))
        mf = T.public_manifest()
        ar = [l for l in mf["languages"] if l["code"] == "ar"][0]
        assert ar["countries"] == ["JO", "SA"] and mf["language_countries"]["ar"] == ["JO", "SA"]    # the lists the app reads: exactly these two

    def test_apply_with_the_kill_switch_on_still_activates_with_the_right_mapping(self, package):
        DB.translation_state.insert_one({"_id": "state", "kill_switch": True})
        rep = upload("/check", pkg_bytes(package)).json()
        assert rep["activation"]["kill_switch_on"] is True and rep["can_apply"] is True
        assert run_apply(package).status_code == 200
        assert DB.translation_languages.find_one({"code": "ar"})["status"] == "active"
        assert DB.translation_language_countries.find_one({"lang": "ar"})["countries"] == ["JO", "SA"]
        assert DB.translation_state.find_one({"_id": "state"})["kill_switch"] is True       # untouched

    def test_applying_again_is_a_no_op_and_never_overwrites(self, package):
        assert dry_then_apply(package).status_code == 200
        snap = snapshot()
        rep = upload("/check", pkg_bytes(package)).json()
        assert rep["can_apply"] is True and rep["activation"]["will_activate"] is False and rep["country_mapping"]["action"] == "already_correct"
        assert rep["skipped_identical"]["translation_versions"] == 1 and rep["skipped_identical"]["translation_languages"] == 1
        audits = DB.translation_audit.count_documents({"action": {"$in": ["transfer_set_countries", "transfer_activate"]}})
        r = run_apply(package)
        assert r.status_code == 200 and r.json()["activated"] is False
        assert snapshot() == snap
        assert DB.translation_audit.count_documents({"action": {"$in": ["transfer_set_countries", "transfer_activate"]}}) == audits

    def test_apply_does_not_overwrite_an_existing_different_value(self, package):
        DB.translation_values.insert_one({"lang": "ar", "key": "loginTitle", "track": "app", "value": "existing", "status": "draft"})
        before = snapshot()
        rep = upload("/check", pkg_bytes(package)).json()
        assert rep["can_apply"] is False and any("loginTitle" in c for c in rep["conflicts"])
        assert run_apply(package).status_code == 409
        assert DB.translation_values.find_one({"lang": "ar", "key": "loginTitle"})["value"] == "existing"
        assert snapshot() == before


# ── order: never active while the mapping is not exactly JO + SA ───────────────────────────────────────────────────────────
class TestActivationOrder:
    @pytest.mark.parametrize("setup", ["empty_db", "draft_correct_mapping", "draft_no_mapping", "draft_empty_mapping"])
    def test_arabic_is_never_offered_anywhere_else_or_with_an_empty_mapping_at_any_point(self, package, offer_log, setup):
        if setup == "draft_correct_mapping":
            prod_draft(JO_SA)
        elif setup == "draft_no_mapping":
            prod_draft(None)
        elif setup == "draft_empty_mapping":
            prod_draft([])
        upload("/check", pkg_bytes(package))
        offer_log.clear()
        assert run_apply(package).status_code == 200
        states = [s for _, _, s in offer_log]
        assert states and set(states) <= {None, JO_SA}, offer_log                      # never [], never another country list
        first_live = next(i for i, e in enumerate(offer_log) if e[2] is not None)
        assert offer_log[first_live][:2] == ("update_one", "translation_languages")   # it becomes live by the status switch, nothing else
        before_live = [(n, c) for n, c, s in offer_log[:first_live]]
        assert ("insert_one", "translation_versions") in before_live                  # the version was in before activation
        if setup != "draft_correct_mapping":
            assert any(c == "translation_language_countries" for _, c in before_live)  # the mapping was written BEFORE the switch
        assert ar_offer() == JO_SA

    def test_the_hooks_show_the_order_and_arabic_is_not_offered_before_activation(self, package, monkeypatch):
        seen = []
        monkeypatch.setattr(P, "_STEP_HOOK", lambda name: seen.append((name, ar_offer(), DB.translation_languages.find_one({"code": "ar"}))))
        assert dry_then_apply(package).status_code == 200
        assert [n for n, _, _ in seen] == ["locked", "before_write_check", "after_insert", "after_mapping", "before_freeze", "after_freeze", "before_activate"]
        assert all(o is None for _, o, _ in seen)
        assert seen[0][2] is None and all(x[2]["status"] == "draft" for x in seen[2:])
        assert DB.translation_language_countries.find_one({"lang": "ar"})["countries"] == ["JO", "SA"]

    def test_if_the_mapping_cannot_be_set_arabic_stays_a_draft(self, package, monkeypatch):
        upload("/check", pkg_bytes(package))
        monkeypatch.setattr(T, "set_language_countries", lambda *a, **k: [])        # simulates a write that did not take effect
        r = run_apply(package)
        assert r.status_code == 409 and r.json()["detail"]["code"] == "mapping_verification_failed"
        assert DB.translation_languages.find_one({"code": "ar"})["status"] == "draft" and ar_offer() is None
        assert "transfer_activate" not in audit_actions()

    def test_if_the_manifest_does_not_show_jo_sa_after_activation_it_is_rolled_back_to_draft(self, package, monkeypatch):
        upload("/check", pkg_bytes(package))
        monkeypatch.setattr(T, "public_manifest", lambda: {"kill_switch": False, "languages": [{"code": "ar", "countries": []}], "language_countries": {"ar": []}})
        r = run_apply(package)
        assert r.status_code == 409 and r.json()["detail"]["code"] == "activation_rolled_back"
        assert DB.translation_languages.find_one({"code": "ar"})["status"] == "draft"
        assert "transfer_activate" in audit_actions("failed")

    def test_a_failed_apply_can_be_resumed_after_the_cause_is_gone(self, package, monkeypatch):
        upload("/check", pkg_bytes(package))
        real = T.set_language_countries
        monkeypatch.setattr(T, "set_language_countries", lambda *a, **k: [])
        assert run_apply(package).status_code == 409
        monkeypatch.setattr(T, "set_language_countries", real)
        rep = upload("/check", pkg_bytes(package)).json()
        assert rep["can_apply"] is True and rep["activation"]["adopts_existing_draft"] is True and rep["would_insert"]["translation_versions"] == 0
        assert run_apply(package).status_code == 200 and ar_offer() == JO_SA


def put_countries(lang, countries):
    return client.put(f"/admin/translations/languages/{lang}/countries", headers=super_admin(), json={"countries": countries})


# ── an already ACTIVE Production Arabic ──────────────────────────────────────────────────────────────────────────────────
class TestActiveArabic:
    def completed(self, package):
        assert dry_then_apply(package).status_code == 200
        assert DB.translation_languages.find_one({"code": "ar"})["status"] == "active"

    def test_active_and_identical_is_a_pure_no_op(self, package):
        self.completed(package)
        snap, imports = snapshot(), DB.translation_audit.count_documents({"action": "transfer_import"})
        rep = upload("/check", pkg_bytes(package)).json()
        assert rep["can_apply"] is True and rep["no_op"] is True and rep["conflict_count"] == 0
        assert rep["would_insert"] == {c: 0 for c in rep["would_insert"]} and rep["activation"]["will_activate"] is False
        assert any("nothing to do" in t.lower() for t in rep["steps"])
        r = run_apply(package)
        assert r.status_code == 200 and r.json()["no_op"] is True and r.json()["written"] == {c: 0 for c in r.json()["written"]}
        assert snapshot() == snap                                                       # nothing written to any translation collection
        assert DB.translation_audit.count_documents({"action": "transfer_import"}) == imports      # the tool was not even called
        assert DB.translation_language_countries.find_one({"lang": "ar"}).get("transfer_freeze") is None
        assert ar_offer() == JO_SA

    @pytest.mark.parametrize("what", ["keys", "values", "versions"])
    def test_active_with_missing_records_is_refused_and_nothing_is_inserted(self, package, what):
        self.completed(package)
        if what == "keys":
            DB.translation_keys.delete_one({"key": "otpSent"})
        elif what == "values":
            DB.translation_values.delete_one({"lang": "ar", "key": "otpSent"})
        else:
            DB.translation_versions.delete_many({"lang": "ar"})
        snap = snapshot()
        rep = upload("/check", pkg_bytes(package)).json()
        assert rep["can_apply"] is False and rep["no_op"] is False
        assert any("already ACTIVE" in c and "missing" in c and what in c for c in rep["conflicts"]), rep["conflicts"]
        assert any("CONFLICT" in t for t in rep["steps"])
        r = run_apply(package)                                                              # the earlier clean dry run is still recorded: apply re-plans and refuses
        assert r.status_code == 409 and r.json()["detail"]["code"] == "conflicts"
        assert any("already ACTIVE" in c for c in r.json()["detail"]["detail"]["conflicts"])
        assert snapshot() == snap
        assert DB.translation_languages.find_one({"code": "ar"})["status"] == "active"    # never deactivated

    def test_active_with_everything_missing_but_mapping_correct_is_refused(self, package):
        prod_draft(JO_SA, status="active")
        snap = snapshot()
        rep = upload("/check", pkg_bytes(package)).json()
        assert rep["can_apply"] is False and any("already ACTIVE" in c and "missing" in c for c in rep["conflicts"])
        assert snapshot() == snap and ar_offer() is None          # (no version published, so nothing is offered either)

    def test_arabic_becoming_active_after_the_dry_run_blocks_the_apply(self, package):
        assert upload("/check", pkg_bytes(package)).json()["can_apply"] is True            # clean dry run on an empty Production
        prod_draft(JO_SA, status="active")                                                  # someone activates Arabic meanwhile
        snap = snapshot()
        r = run_apply(package)
        assert r.status_code == 409 and r.json()["detail"]["code"] == "conflicts"
        assert any("already ACTIVE" in c for c in r.json()["detail"]["detail"]["conflicts"])
        assert snapshot() == snap and DB.translation_languages.find_one({"code": "ar"})["status"] == "active"
        assert DB.translation_keys.count_documents({}) == 0 and DB.translation_versions.count_documents({}) == 0


# ── the country mapping cannot change between the final check and the activation ─────────────────────────────────────────
class TestMappingRace:
    def attempt_at(self, monkeypatch, point, fn):
        out = {}

        def hook(name):
            if name == point:
                out["result"] = fn()
        monkeypatch.setattr(P, "_STEP_HOOK", hook)
        return out

    def test_a_dashboard_change_before_the_freeze_aborts_and_arabic_is_never_activated(self, package, monkeypatch, offer_log):
        prod_draft(JO_SA)
        upload("/check", pkg_bytes(package))
        out = self.attempt_at(monkeypatch, "before_freeze", lambda: put_countries("ar", ["IN"]))
        offer_log.clear()
        r = run_apply(package)
        assert out["result"].status_code == 200                                              # the dashboard change was allowed (nothing frozen yet)
        assert r.status_code == 409 and r.json()["detail"]["code"] == "mapping_changed"
        assert DB.translation_languages.find_one({"code": "ar"})["status"] == "draft"
        assert DB.translation_language_countries.find_one({"lang": "ar"})["countries"] == ["IN"]    # the administrator's change stands
        assert {s for _, _, s in offer_log} == {None} and "transfer_activate" not in audit_actions()
        assert DB.translation_language_countries.find_one({"lang": "ar"}).get("transfer_freeze") is None

    @pytest.mark.parametrize("point", ["after_freeze", "before_activate"])
    def test_a_dashboard_change_while_frozen_is_refused_and_arabic_activates_with_jo_sa(self, package, monkeypatch, offer_log, point):
        DB.translation_languages.insert_one({"code": "hi", "name_en": "Hindi", "name_native": "हिन्दी", "direction": "ltr", "status": "active", "bundled": False})
        DB.translation_language_countries.insert_one({"lang": "hi", "countries": ["IN"]})
        upload("/check", pkg_bytes(package))
        res = {}

        def hook(name):
            if name == point:
                res["ar"] = put_countries("ar", ["IN", "JO"])
                res["hi"] = put_countries("hi", ["IN", "JO"])
                res["frozen"] = DB.translation_language_countries.find_one({"lang": "ar"}).get("transfer_freeze")
        monkeypatch.setattr(P, "_STEP_HOOK", hook)
        offer_log.clear()
        r = run_apply(package)
        assert res["ar"].status_code == 409 and res["ar"].json()["detail"]["code"] == "language_mapping_locked"
        assert res["hi"].status_code == 200                                                  # other languages' mappings are not affected
        assert DB.translation_language_countries.find_one({"lang": "hi"})["countries"] == ["IN", "JO"]
        assert res["frozen"] and res["frozen"]["token"]
        assert r.status_code == 200, r.text
        assert DB.translation_language_countries.find_one({"lang": "ar"})["countries"] == ["JO", "SA"]
        assert DB.translation_languages.find_one({"code": "ar"})["status"] == "active" and ar_offer() == JO_SA
        assert {s for n, c, s in offer_log if c in ("translation_languages", "translation_language_countries") and s is not None} <= {JO_SA}
        assert "transfer_freeze" not in DB.translation_language_countries.find_one({"lang": "ar"})         # released
        assert put_countries("ar", ["JO", "SA", "IN"]).status_code == 200                      # the dashboard works normally again afterwards

    def test_a_writer_that_bypasses_the_dashboard_guard_is_caught_by_the_final_confirmation(self, package, monkeypatch, offer_log):
        upload("/check", pkg_bytes(package))
        monkeypatch.setattr(P, "_STEP_HOOK", lambda n: DB.translation_language_countries.update_one(
            {"lang": "ar"}, {"$set": {"countries": ["IN"]}}) if n == "before_activate" else None)
        offer_log.clear()
        r = run_apply(package)
        assert r.status_code == 409 and r.json()["detail"]["code"] == "mapping_changed"
        assert DB.translation_languages.find_one({"code": "ar"})["status"] == "draft" and ar_offer() is None
        assert {s for _, _, s in offer_log} == {None}                                        # Arabic was never active, so never offered
        assert "transfer_freeze" not in DB.translation_language_countries.find_one({"lang": "ar"})

    def test_the_freeze_is_released_when_the_apply_fails(self, package, monkeypatch):
        upload("/check", pkg_bytes(package))
        monkeypatch.setattr(T, "public_manifest", lambda: {"kill_switch": False, "languages": [], "language_countries": {}})
        assert run_apply(package).json()["detail"]["code"] == "activation_rolled_back"
        assert "transfer_freeze" not in DB.translation_language_countries.find_one({"lang": "ar"})
        assert DB.translation_languages.find_one({"code": "ar"})["status"] == "draft"

    def test_a_crashed_freeze_blocks_the_dashboard_only_until_it_expires(self, package):
        DB.translation_languages.insert_one({"code": "ar", "name_en": "Arabic", "name_native": "العربية", "direction": "rtl", "status": "draft", "bundled": False})
        DB.translation_language_countries.insert_one({"lang": "ar", "countries": ["JO", "SA"],
                                                      "transfer_freeze": {"token": "x", "until": dt.datetime.utcnow() + dt.timedelta(minutes=3)}})
        r = put_countries("ar", ["SA"])
        assert r.status_code == 409 and r.json()["detail"]["code"] == "language_mapping_locked"
        assert DB.translation_language_countries.find_one({"lang": "ar"})["countries"] == ["JO", "SA"]
        DB.translation_language_countries.update_one({"lang": "ar"}, {"$set": {"transfer_freeze.until": dt.datetime.utcnow() - dt.timedelta(seconds=1)}})
        assert put_countries("ar", ["SA"]).status_code == 200
        doc = DB.translation_language_countries.find_one({"lang": "ar"})
        assert doc["countries"] == ["SA"] and "transfer_freeze" not in doc

    def test_normal_mapping_updates_are_unchanged_without_a_freeze(self, package):
        DB.translation_languages.insert_one({"code": "hi", "name_en": "Hindi", "name_native": "हिन्दी", "direction": "ltr", "status": "active", "bundled": False})
        assert put_countries("hi", ["IN"]).json()["countries"] == ["IN"]                    # creates the row
        assert put_countries("hi", ["JO", "IN"]).json()["countries"] == ["IN", "JO"]        # replaces it
        assert DB.translation_language_countries.count_documents({"lang": "hi"}) == 1


# ── required unique index on translation_language_countries.lang ─────────────────────────────────────────────────────────
class TestMappingIndex:
    NAME = P.MAPPING_INDEX_NAME

    def replace_index(self, **kw):
        c = DB.translation_language_countries
        if self.NAME in c.index_information():
            c.drop_index(self.NAME)
        if kw:
            c.create_index(kw.pop("field", "lang"), name=kw.pop("name", self.NAME), **kw)

    def refused(self, r):
        return r.status_code == 409 and r.json()["detail"]["code"] == "mapping_index_unavailable" and "index" in r.json()["detail"]["detail"]

    def test_the_correct_unique_index_passes(self, package):
        P.require_mapping_index()                                                           # does not raise
        assert upload("/check", pkg_bytes(package)).status_code == 200 and dry_then_apply(package).status_code == 200

    @pytest.mark.parametrize("variant", ["missing", "not_unique", "wrong_field", "wrong_name", "partial"])
    def test_a_missing_or_wrong_index_refuses_check_and_apply_without_writes(self, package, variant):
        upload("/check", pkg_bytes(package))                                                # a clean dry run is recorded while the index is fine
        if variant == "missing":
            self.replace_index()
        elif variant == "not_unique":
            self.replace_index(unique=False)
        elif variant == "wrong_field":
            self.replace_index(field="countries", unique=True)
        elif variant == "wrong_name":
            self.replace_index(name="some_other_name", unique=True)
        else:
            self.replace_index(unique=True, partialFilterExpression={"lang": {"$exists": True}})
        before, indexes = snapshot(), DB.translation_language_countries.index_information()
        assert self.refused(upload("/check", pkg_bytes(package)))
        assert self.refused(run_apply(package))
        assert snapshot() == before and DB[P.LOCK_COLLECTION].count_documents({}) == 0
        assert DB.translation_language_countries.index_information() == indexes             # nothing was created, dropped or changed
        assert DB.translation_languages.count_documents({"code": "ar"}) == 0

    def test_a_missing_or_wrong_index_refuses_the_staging_export(self):
        staged()
        before = snapshot()
        self.replace_index()
        assert self.refused(client.post(BASE + "/export", headers=super_admin(), json={"lang": "ar"}))
        self.replace_index(unique=False)
        assert self.refused(client.post(BASE + "/export", headers=super_admin(), json={"lang": "ar"}))
        assert snapshot() == before

    def test_a_database_error_while_verifying_refuses_safely(self, package, monkeypatch):
        upload("/check", pkg_bytes(package))
        def boom():
            raise RuntimeError("mongodb://user:pw@secret-host/boom")
        monkeypatch.setattr(P, "_index_info", boom)
        before = snapshot()
        for r in (upload("/check", pkg_bytes(package)), run_apply(package)):
            assert self.refused(r) and "secret-host" not in r.text and "pw@" not in r.text and "mongodb://" not in r.text
        assert snapshot() == before

    def test_an_unexpected_index_information_shape_is_refused(self, package, monkeypatch):
        for bad in ({}, {self.NAME: None}, {self.NAME: {"key": "lang", "unique": True}}, {self.NAME: {"key": [("lang", -1)], "unique": True}},
                    {self.NAME: {"key": [("lang", 1), ("x", 1)], "unique": True}}, {self.NAME: {"key": [("lang", 1)], "unique": "true"}}):
            monkeypatch.setattr(P, "_index_info", lambda bad=bad: bad)
            assert self.refused(upload("/check", pkg_bytes(package))), bad

    def test_normal_translation_operations_are_unaffected_by_the_check(self, package):
        DB.translation_languages.insert_one({"code": "hi", "name_en": "Hindi", "name_native": "हिन्दी", "direction": "ltr", "status": "active", "bundled": False})
        self.replace_index()                                                                # even with the index gone, the panel check is not involved
        assert put_countries("hi", ["IN"]).status_code == 200
        assert put_countries("hi", ["JO", "IN"]).json()["countries"] == ["IN", "JO"]
        assert client.get("/admin/translations/environment", headers=super_admin()).status_code == 200
        assert self.refused(upload("/check", pkg_bytes(package)))                           # ...and only the transfer is refused

    def test_verification_only_reads_the_index_information(self):
        src = open(P.__file__, encoding="utf-8").read()
        seg = src[src.index("def require_mapping_index"):src.index("def _refused")]
        for forbidden in ("create_index", "drop_index", "drop_indexes", "rename", "ensure_indexes", "command("):
            assert forbidden not in seg


# ── lock ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────
class TestLock:
    def test_lock_lasts_30_minutes_and_is_released(self, package, monkeypatch):
        assert P.LOCK_MINUTES == 30
        seen = []
        monkeypatch.setattr(P, "_STEP_HOOK", lambda n: seen.append((n, DB[P.LOCK_COLLECTION].find_one({"_id": "transfer"}))))
        dry_then_apply(package)
        doc = seen[0][1]
        assert dt.timedelta(minutes=29) < doc["expires"] - doc["at"] <= dt.timedelta(minutes=30)
        assert DB[P.LOCK_COLLECTION].count_documents({}) == 0                     # released afterwards

    @pytest.mark.parametrize("how", ["deleted", "other_token", "expired"])
    def test_a_lost_lock_stops_the_apply_before_the_first_write(self, package, monkeypatch, how):
        upload("/check", pkg_bytes(package))

        def tamper(name):
            if name == "before_write_check":
                if how == "deleted":
                    DB[P.LOCK_COLLECTION].delete_many({})
                elif how == "other_token":
                    DB[P.LOCK_COLLECTION].update_one({"_id": "transfer"}, {"$set": {"token": "someone-else"}})
                else:
                    DB[P.LOCK_COLLECTION].update_one({"_id": "transfer"}, {"$set": {"expires": dt.datetime.utcnow() - dt.timedelta(seconds=1)}})
        monkeypatch.setattr(P, "_STEP_HOOK", tamper)
        before = snapshot()
        r = run_apply(package)
        assert r.status_code == 409 and r.json()["detail"]["code"] == "transfer_lock_lost"
        assert snapshot() == before                                                  # nothing was written
        if how == "other_token":
            assert DB[P.LOCK_COLLECTION].find_one({"_id": "transfer"})["token"] == "someone-else"   # the other owner's lock is not removed by us

    def test_a_lock_lost_after_the_insert_stops_before_mapping_and_activation(self, package, monkeypatch):
        upload("/check", pkg_bytes(package))
        monkeypatch.setattr(P, "_STEP_HOOK", lambda n: DB[P.LOCK_COLLECTION].delete_many({}) if n == "after_insert" else None)
        r = run_apply(package)
        assert r.status_code == 409 and r.json()["detail"]["code"] == "transfer_lock_lost"
        assert DB.translation_languages.find_one({"code": "ar"})["status"] == "draft" and ar_offer() is None
        assert DB.translation_language_countries.count_documents({"lang": "ar"}) == 0

    def test_second_operation_is_refused_while_one_runs(self, package):
        with P._Busy():
            r = upload("/check", pkg_bytes(package))
            assert r.status_code == 409 and r.json()["detail"]["code"] == "transfer_busy"
        assert upload("/check", pkg_bytes(package)).status_code == 200

    def test_database_lock_blocks_a_second_apply_and_is_released_afterwards(self, package):
        upload("/check", pkg_bytes(package))
        DB[P.LOCK_COLLECTION].insert_one({"_id": "transfer", "token": "other", "at": dt.datetime.utcnow(), "expires": dt.datetime.utcnow() + dt.timedelta(minutes=5)})
        before = snapshot()
        r = run_apply(package)
        assert r.status_code == 409 and r.json()["detail"]["code"] == "transfer_busy"
        assert snapshot() == before
        DB[P.LOCK_COLLECTION].delete_many({})
        assert run_apply(package).status_code == 200
        assert DB[P.LOCK_COLLECTION].count_documents({}) == 0

    def test_a_stale_lock_from_a_crashed_run_is_cleared(self, package):
        upload("/check", pkg_bytes(package))
        DB[P.LOCK_COLLECTION].insert_one({"_id": "transfer", "token": "old", "expires": dt.datetime.utcnow() - dt.timedelta(minutes=1)})
        assert run_apply(package).status_code == 200

    def test_two_simultaneous_applies_write_once(self, package):
        upload("/check", pkg_bytes(package))
        codes = []

        def go():
            codes.append(run_apply(package).status_code)
        ts = [threading.Thread(target=go) for _ in range(3)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        assert all(c in (200, 409) for c in codes) and 200 in codes
        assert DB.translation_versions.count_documents({"lang": "ar", "track": "app"}) == 1
        assert DB.translation_languages.count_documents({"code": "ar"}) == 1 and ar_offer() == JO_SA


# ── authorisation ─────────────────────────────────────────────────────────────────────────────────────────────────────────
class TestAuthorization:
    def calls(self, package):
        body = pkg_bytes(package)
        return [lambda h: client.get(BASE + "/status", headers=h),
                lambda h: client.post(BASE + "/export", headers=h, json={"lang": "ar"}),
                lambda h: upload("/check", body, headers=h),
                lambda h: upload("/apply", body, headers=h, confirm=PHRASE, package_sha256=package["content_sha256"])]

    def test_only_the_system_super_admin_is_allowed(self, package):
        users = {"anonymous": {}, "bad-token": {"Authorization": "Bearer nope"}, "editor": editor(), "viewer": viewer(), "renamed-role": fake_super()}
        before = snapshot()
        for who, h in users.items():
            for call in self.calls(package):
                r = call(h)
                assert r.status_code in (401, 403), (who, r.status_code)
        assert snapshot() == before
        assert client.get(BASE + "/status", headers=super_admin()).status_code == 200

    def test_status_reports_what_this_server_offers(self, package, monkeypatch):
        s = client.get(BASE + "/status", headers=super_admin()).json()
        assert s["environment"] == "production" and s["can_import"] and not s["can_export"] and s["confirm_phrase"] == PHRASE
        assert s["required_countries"] == ["JO", "SA"]
        setup_env(monkeypatch, "staging")
        s = client.get(BASE + "/status", headers=super_admin()).json()
        assert s["can_export"] and not s["can_import"]


# ── audit, secrets, no side effects ───────────────────────────────────────────────────────────────────────────────────────
class TestAuditAndSafety:
    def test_every_operation_is_audited_with_started_and_outcome(self, package):
        dry_then_apply(package)
        for action in ("transfer_dry_run", "transfer_apply", "transfer_set_countries", "transfer_activate"):
            outcomes = [d["outcome"] for d in DB.translation_audit.find({"action": action})]
            assert outcomes[:1] == ["started"] and outcomes[-1:] == ["ok"], (action, outcomes)
        a = DB.translation_audit.find_one({"action": "transfer_activate", "outcome": "ok"})
        assert a["admin"]["system_super_admin"] is True and a["details"]["countries"] == ["JO", "SA"] and a["lang"] == "ar"
        s = DB.translation_audit.find_one({"action": "transfer_set_countries", "outcome": "ok"})
        assert s["details"]["before"] == [] and s["details"]["after"] == ["JO", "SA"]

    def test_refused_operations_are_audited_as_failed(self, package):
        upload("/apply", pkg_bytes(package), confirm="wrong", package_sha256=package["content_sha256"])
        assert "transfer_apply" in audit_actions("failed")

    def test_errors_and_audit_do_not_leak_secrets(self, package):
        r = upload("/check", b"{bad")
        assert "pw@" not in r.text and "Traceback" not in r.text and "mongodb://" not in r.text
        dry_then_apply(package)
        text = json.dumps(list(DB.translation_audit.find({}, {"_id": 0})), default=str, ensure_ascii=False)
        assert "pw@" not in text and "mongodb://" not in text and "مرحبا بك في عرض" not in text

    def test_nothing_is_stored_on_disk(self, package, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        dry_then_apply(package)
        assert list(tmp_path.iterdir()) == []


# ── the module itself must not be a second implementation ─────────────────────────────────────────────────────────────────
class TestReuse:
    def test_panel_uses_the_tools_functions_and_writes_only_where_documented(self):
        src = open(P.__file__, encoding="utf-8").read()
        for fn in ("X.export_package", "X.validate_package", "X.plan_import", "X.apply_plan"):
            assert fn in src
        for forbidden in ("replace_one", "delete_many", "drop_collection", "bulk_write", "insert_many", "update_many"):
            assert forbidden not in src
        assert src.count(".insert_one(") == 1                                      # the lock document only
        assert src.count(".update_one(") == 6                                      # lock refresh, freeze, confirm, release, activate (draft->active), rollback - nothing else
        assert "T.set_language_countries(" in src                                  # the mapping goes through the product's own service
        assert not any(c in src for c in ("T.KEYS].insert", "T.VALUES].insert", "T.VERSIONS].insert"))   # records are inserted by the tool only

    def test_the_tool_itself_is_unchanged(self):
        import subprocess
        root = os.path.dirname(os.path.abspath(__file__))
        out = subprocess.run(["git", "diff", "--stat", "--", "tools/transfer_translations.py"], capture_output=True, text=True, cwd=root).stdout
        assert out.strip() == ""


class TestFrontendAssets:
    def test_script_is_loaded_and_has_the_safeguards(self):
        html = open("templates/admin_dashboard.html", encoding="utf-8").read()
        assert "/static/js/translation_transfer.js" in html
        js = open("static/js/translation_transfer.js", encoding="utf-8").read()
        assert PHRASE in js and "localStorage" not in js and "eval(" not in js
        assert js.count("innerHTML") == 2                              # setHtml() only (plus its mention in the header comment)
        assert "Jordan and Saudi Arabia" in js
        assert "trn_pane_transfer" in open("templates/partials/translations.html", encoding="utf-8").read()


# ── V5 fix 1: a failing sub-step is closed with its own "failed" audit entry ─────────────────────────────────────────────
class TestSubStepFailureAudit:
    def entries(self, action):
        return [(d["outcome"], d.get("details") or {}) for d in DB.translation_audit.find({"action": action}).sort("_id", 1)]

    def test_a_failing_mapping_write_gets_a_failed_entry_and_the_outer_apply_failure(self, package, monkeypatch):
        upload("/check", pkg_bytes(package))

        def boom(*a, **k):
            raise T.TranslationError("language_mapping_locked", 409, "locked")
        monkeypatch.setattr(T, "set_language_countries", boom)
        r = run_apply(package)
        assert r.status_code == 409 and r.json()["detail"]["code"] == "language_mapping_locked"
        e = self.entries("transfer_set_countries")
        assert [o for o, _ in e] == ["started", "failed"] and e[1][1]["error"] == "language_mapping_locked"
        assert e[1][1]["before"] == [] and set(e[1][1]) == {"error", "before"}               # error code + the same fields as "started": no text
        assert [o for o, _ in self.entries("transfer_apply")][-1] == "failed"                 # the overall failure entry is still there
        assert "transfer_activate" not in audit_actions() and DB.translation_languages.find_one({"code": "ar"})["status"] == "draft"

    def test_an_unexpected_exception_in_the_mapping_step_is_recorded_by_class_name_only(self, package, monkeypatch):
        upload("/check", pkg_bytes(package))

        def boom(*a, **k):
            raise RuntimeError("mongodb://user:pw@host/secret")
        monkeypatch.setattr(T, "set_language_countries", boom)
        with pytest.raises(RuntimeError):
            P.apply_package(pkg_bytes(package), "transfer.json", PHRASE, package["content_sha256"], {"id": "a1"})
        e = self.entries("transfer_set_countries")
        assert [o for o, _ in e] == ["started", "failed"] and e[1][1]["error"] == "RuntimeError"
        assert "pw@" not in json.dumps(list(DB.translation_audit.find({}, {"_id": 0})), default=str)

    def test_a_failure_after_activation_started_gets_a_failed_entry(self, package, monkeypatch):
        upload("/check", pkg_bytes(package))
        monkeypatch.setattr(P, "_STEP_HOOK", lambda n: DB.translation_language_countries.update_one(
            {"lang": "ar"}, {"$set": {"countries": ["IN"]}}) if n == "before_activate" else None)    # bypasses the guard: caught by the 2nd confirm
        r = run_apply(package)
        assert r.status_code == 409 and r.json()["detail"]["code"] == "mapping_changed"
        e = self.entries("transfer_activate")
        assert [o for o, _ in e] == ["started", "failed"] and e[1][1] == {"error": "mapping_changed"}
        assert DB.translation_languages.find_one({"code": "ar"})["status"] == "draft"

    def test_the_activation_not_a_draft_failure_is_recorded(self, package, monkeypatch):
        upload("/check", pkg_bytes(package))
        monkeypatch.setattr(P, "_STEP_HOOK", lambda n: DB.translation_languages.update_one(
            {"code": "ar"}, {"$set": {"status": "disabled"}}) if n == "before_activate" else None)
        r = run_apply(package)
        assert r.status_code == 409 and r.json()["detail"]["code"] == "activation_refused"
        assert [(o, d.get("error")) for o, d in self.entries("transfer_activate")] == [("started", None), ("failed", "activation_refused")]

    def test_the_manifest_rollback_still_records_exactly_one_failed_entry(self, package, monkeypatch):
        upload("/check", pkg_bytes(package))
        monkeypatch.setattr(T, "public_manifest", lambda *a, **k: {"languages": [], "language_countries": {}})
        r = run_apply(package)
        assert r.status_code == 409 and r.json()["detail"]["code"] == "activation_rolled_back"
        e = self.entries("transfer_activate")
        assert [o for o, _ in e] == ["started", "failed"] and e[1][1] == {"rolled_back_to": "draft"}      # existing format, not duplicated
        assert DB.translation_languages.find_one({"code": "ar"})["status"] == "draft"

    def test_a_failure_before_a_sub_step_started_writes_no_sub_step_entry(self, package, monkeypatch):
        monkeypatch.setattr(P, "_STEP_HOOK", None)
        r = run_apply(package)                                   # no dry run: refused long before any write phase
        assert r.status_code == 409 and r.json()["detail"]["code"] == "dry_run_required"
        assert "transfer_set_countries" not in audit_actions() and "transfer_activate" not in audit_actions()

    def test_a_broken_audit_write_does_not_hide_the_original_error(self, package, monkeypatch):
        upload("/check", pkg_bytes(package))
        real = P._audit_step

        def flaky(action, admin, outcome, details, strict=False):
            if action in ("transfer_set_countries", "transfer_activate") and outcome == "failed":
                raise RuntimeError("audit store down")
            return real(action, admin, outcome, details, strict)
        monkeypatch.setattr(P, "_audit_step", flaky)
        monkeypatch.setattr(P, "_STEP_HOOK", lambda n: DB.translation_language_countries.update_one(
            {"lang": "ar"}, {"$set": {"countries": ["IN"]}}) if n == "before_activate" else None)
        r = run_apply(package)
        assert r.status_code == 409 and r.json()["detail"]["code"] == "mapping_changed"       # the real reason, not the audit problem

    def test_a_successful_apply_adds_no_failed_entries(self, package):
        assert dry_then_apply(package).status_code == 200
        for a in ("transfer_set_countries", "transfer_activate"):
            assert [o for o, _ in self.entries(a)] == ["started", "ok"]


class _ClockMeta(type(dt.datetime)):
    def __instancecheck__(cls, obj):                          # real datetimes (stored in the database) still count as instances of the fake class
        return isinstance(obj, dt.datetime)


# ── V5 fix 2: "language_mapping_locked" only for a real, unexpired transfer freeze ──────────────────────────────────────
class TestDuplicateKeyClassification:
    @pytest.fixture(autouse=True)
    def _ar(self):
        wipe_translation_data()
        DB.drop_collection(T.LANG_COUNTRIES)
        T.ensure_indexes()
        prod_draft(None)                                   # an Arabic language record, no mapping row yet

    def freeze(self, lang="ar", minutes=5):
        DB.translation_language_countries.update_one({"lang": lang}, {"$set": {"transfer_freeze": {
            "token": "t", "by": "x", "until": dt.datetime.utcnow() + dt.timedelta(minutes=minutes)}}})

    def test_an_active_freeze_is_still_reported_as_locked(self):
        DB.translation_language_countries.insert_one({"lang": "ar", "countries": ["JO", "SA"]})
        self.freeze()
        with pytest.raises(T.TranslationError) as e:
            T.set_language_countries("ar", ["IN"], "a1")
        assert e.value.code == "language_mapping_locked" and e.value.status == 409
        assert DB.translation_language_countries.find_one({"lang": "ar"})["countries"] == ["JO", "SA"]

    def test_an_expired_freeze_does_not_lock_and_is_cleared(self):
        DB.translation_language_countries.insert_one({"lang": "ar", "countries": ["JO", "SA"]})
        self.freeze(minutes=-1)
        assert T.set_language_countries("ar", ["IN"], "a1") == ["IN"]
        row = DB.translation_language_countries.find_one({"lang": "ar"})
        assert row["countries"] == ["IN"] and "transfer_freeze" not in row

    def test_a_first_time_upsert_race_is_retried_and_succeeds_without_a_lock_message(self, monkeypatch):
        from pymongo.errors import DuplicateKeyError
        import mongomock.collection as mc
        orig, calls = mc.Collection.update_one, []

        def racing(self, filt, upd, *a, **k):
            if self.name == T.LANG_COUNTRIES and not calls:
                calls.append(1)
                DB.translation_language_countries.insert_one({"lang": "ar", "countries": ["JO"]})   # the other writer won the race
                raise DuplicateKeyError("E11000 duplicate key")
            return orig(self, filt, upd, *a, **k)
        monkeypatch.setattr(mc.Collection, "update_one", racing)
        assert T.set_language_countries("ar", ["SA"], "a1") == ["SA"]
        assert DB.translation_language_countries.count_documents({"lang": "ar"}) == 1
        assert DB.translation_language_countries.find_one({"lang": "ar"})["countries"] == ["SA"]

    def test_a_persistent_duplicate_without_a_freeze_is_not_called_a_lock(self, monkeypatch):
        from pymongo.errors import DuplicateKeyError
        import mongomock.collection as mc
        orig = mc.Collection.update_one

        def always(self, filt, upd, *a, **k):
            if self.name == T.LANG_COUNTRIES:
                raise DuplicateKeyError("E11000 duplicate key")
            return orig(self, filt, upd, *a, **k)
        monkeypatch.setattr(mc.Collection, "update_one", always)
        with pytest.raises(DuplicateKeyError):
            T.set_language_countries("ar", ["SA"], "a1")

    def test_a_freeze_that_appears_during_the_retry_is_reported_as_locked(self, monkeypatch):
        from pymongo.errors import DuplicateKeyError
        import mongomock.collection as mc
        DB.translation_language_countries.insert_one({"lang": "ar", "countries": ["JO", "SA"]})
        orig, n = mc.Collection.update_one, []

        def racing(self, filt, upd, *a, **k):
            if self.name == T.LANG_COUNTRIES and len(n) < 2:
                n.append(1)
                if len(n) == 2:
                    orig(self, {"lang": "ar"}, {"$set": {"transfer_freeze": {"token": "t", "by": "x",
                                                                           "until": dt.datetime.utcnow() + dt.timedelta(minutes=5)}}})
                raise DuplicateKeyError("E11000 duplicate key")
            return orig(self, filt, upd, *a, **k)
        monkeypatch.setattr(mc.Collection, "update_one", racing)
        with pytest.raises(T.TranslationError) as e:
            T.set_language_countries("ar", ["IN"], "a1")
        assert e.value.code == "language_mapping_locked"

    def test_normal_mapping_updates_for_other_languages_are_unaffected(self):
        DB.translation_languages.insert_one({"code": "hi", "name_en": "Hindi", "name_native": "x", "direction": "ltr", "status": "active", "bundled": False})
        assert T.set_language_countries("hi", ["IN"], "a1") == ["IN"]
        assert T.set_language_countries("hi", ["IN", "JO"], "a1") == ["IN", "JO"]
        assert DB.translation_language_countries.count_documents({"lang": "hi"}) == 1

    def test_a_freeze_that_expires_between_the_first_attempt_and_the_retry_no_longer_blocks(self, monkeypatch):
        """Scripted clock: attempt 1 runs at T0 (freeze valid until T0+1min -> duplicate), the read-back and the retry run at T0+2min (expired).
        The retry must use a FRESH timestamp; with the timestamp of attempt 1 the freeze would still look live and the write would fail."""
        t0 = dt.datetime(2030, 1, 1, 12, 0, 0)
        DB.translation_language_countries.insert_one({"lang": "ar", "countries": ["JO", "SA"], "transfer_freeze": {"token": "t", "by": "x", "until": t0 + dt.timedelta(minutes=1)}})
        ticks = [t0, t0 + dt.timedelta(minutes=2)]

        class Clock(dt.datetime, metaclass=_ClockMeta):
            @classmethod
            def utcnow(cls):
                return ticks.pop(0) if len(ticks) > 1 else ticks[0]
        monkeypatch.setattr(T, "datetime", Clock)
        assert T.set_language_countries("ar", ["IN"], "a1") == ["IN"]
        row = DB.translation_language_countries.find_one({"lang": "ar"})
        assert row["countries"] == ["IN"] and "transfer_freeze" not in row and row["updated_at"] == t0 + dt.timedelta(minutes=2)
        assert DB.translation_language_countries.count_documents({"lang": "ar"}) == 1

    def test_a_freeze_that_is_still_valid_at_the_retry_is_reported_as_locked(self, monkeypatch):
        t0 = dt.datetime(2030, 1, 1, 12, 0, 0)
        DB.translation_language_countries.insert_one({"lang": "ar", "countries": ["JO", "SA"], "transfer_freeze": {"token": "t", "by": "x", "until": t0 + dt.timedelta(minutes=5)}})
        ticks = [t0, t0 + dt.timedelta(minutes=1)]

        class Clock(dt.datetime, metaclass=_ClockMeta):
            @classmethod
            def utcnow(cls):
                return ticks.pop(0) if len(ticks) > 1 else ticks[0]
        monkeypatch.setattr(T, "datetime", Clock)
        with pytest.raises(T.TranslationError) as e:
            T.set_language_countries("ar", ["IN"], "a1")
        assert e.value.code == "language_mapping_locked"
        assert DB.translation_language_countries.find_one({"lang": "ar"})["countries"] == ["JO", "SA"]


# ── V6: database identity from the collection UUID (primary), host-based identity as the fallback ────────────────────────
UUID_STG, UUID_PRD = "11" * 16, "22" * 16


def stub_uuid(monkeypatch, value):
    monkeypatch.setattr(P, "_collection_uuid", lambda: value)


def export_with_uuid(monkeypatch, value):
    stub_uuid(monkeypatch, value)
    staged()
    pkg = export_bytes()["package"]
    to_production(monkeypatch)
    return pkg


class TestDatabaseIdentity:
    def test_01_same_host_but_different_database_uuid_is_allowed(self, monkeypatch):
        pkg = export_with_uuid(monkeypatch, UUID_STG)
        monkeypatch.setenv("MONGO_URL", URL["staging"])                           # production now has the SAME host:port as staging
        stub_uuid(monkeypatch, "")
        assert upload("/check", pkg_bytes(pkg)).json()["detail"]["code"] == "same_database"        # control: without a UUID the host rule refuses
        stub_uuid(monkeypatch, UUID_PRD)
        r = upload("/check", pkg_bytes(pkg))
        assert r.status_code == 200 and r.json()["can_apply"] is True and r.json()["identity_check"] == "database_id"
        assert run_apply(pkg).status_code == 200 and ar_offer() == JO_SA

    def test_02_same_uuid_is_refused_even_when_the_host_differs(self, monkeypatch):
        pkg = export_with_uuid(monkeypatch, UUID_STG)
        stub_uuid(monkeypatch, UUID_PRD)
        assert upload("/check", pkg_bytes(pkg)).status_code == 200                # a dry run is recorded while the databases differ
        stub_uuid(monkeypatch, UUID_STG)                                          # URL differs (prd-host), UUID now equal
        before = snapshot()
        for r in (upload("/check", pkg_bytes(pkg)), run_apply(pkg)):
            assert r.status_code == 409 and r.json()["detail"]["code"] == "same_database"
        assert snapshot() == before

    def test_03_same_uuid_and_same_host_is_refused(self, monkeypatch):
        pkg = export_with_uuid(monkeypatch, UUID_STG)
        monkeypatch.setenv("MONGO_URL", URL["staging"])
        stub_uuid(monkeypatch, UUID_STG)
        assert upload("/check", pkg_bytes(pkg)).json()["detail"]["code"] == "same_database"

    def test_04_fallback_when_the_package_has_no_database_identity(self, monkeypatch):
        pkg = export_with_uuid(monkeypatch, "")                                   # exported where no UUID was readable
        assert "source_db_id" not in pkg
        stub_uuid(monkeypatch, UUID_PRD)                                          # this server can read one: the package cannot be compared by it
        r = upload("/check", pkg_bytes(pkg))
        assert r.status_code == 200 and r.json()["identity_check"] == "host_fallback"
        monkeypatch.setenv("MONGO_URL", URL["staging"])
        assert upload("/check", pkg_bytes(pkg)).json()["detail"]["code"] == "same_database"       # host overlap is still refused

    def test_05_fallback_when_this_server_cannot_read_its_uuid(self, monkeypatch):
        pkg = export_with_uuid(monkeypatch, UUID_STG)
        stub_uuid(monkeypatch, "")
        r = upload("/check", pkg_bytes(pkg))
        assert r.status_code == 200 and r.json()["identity_check"] == "host_fallback"
        monkeypatch.setenv("MONGO_URL", URL["staging"])                           # the package's host identities (without the UUID one) overlap
        assert upload("/check", pkg_bytes(pkg)).json()["detail"]["code"] == "same_database"

    def test_05b_no_usable_identity_at_all_is_refused_and_nothing_comparable_is_refused(self, monkeypatch):
        pkg = export_with_uuid(monkeypatch, UUID_STG)
        stub_uuid(monkeypatch, "")
        monkeypatch.delenv("MONGO_URL")
        monkeypatch.setattr(P, "_client_nodes", lambda: [])
        before = snapshot()
        assert upload("/check", pkg_bytes(pkg)).json()["detail"]["code"] == "fingerprint_unavailable"
        assert run_apply(pkg).json()["detail"]["code"] == "fingerprint_unavailable"
        assert snapshot() == before
        # server has only a UUID identity, package only host identities: nothing comparable -> refused, not allowed
        stub_uuid(monkeypatch, UUID_PRD)
        hosts_only = copy.deepcopy(pkg)
        hosts_only.pop("source_db_id")
        hosts_only["source_fingerprints"] = [f for f in hosts_only["source_fingerprints"] if f != pkg["source_db_id"]]
        hosts_only["source_fingerprint"] = hosts_only["source_fingerprints"][0]
        assert upload("/check", pkg_bytes(hosts_only)).json()["detail"]["code"] == "fingerprint_unavailable"

    def test_06_the_tool_equality_check_still_works_with_the_new_primary_identity(self, monkeypatch):
        pkg = export_with_uuid(monkeypatch, UUID_STG)
        assert pkg["source_fingerprint"] == pkg["source_db_id"] and pkg["source_fingerprint"] in pkg["source_fingerprints"]
        stub_uuid(monkeypatch, UUID_PRD)
        seen, real = [], X.plan_import
        monkeypatch.setattr(X, "plan_import", lambda p, db, env, sfp="", tfp="": (seen.append((p["source_fingerprint"], tfp)), real(p, db, env, sfp, tfp))[1])
        assert upload("/check", pkg_bytes(pkg)).status_code == 200
        assert seen and seen[0][0] == pkg["source_db_id"] and seen[0][1] == P.identity_set()["db"] and seen[0][0] != seen[0][1]   # same KIND, different value
        wc = P._working_copy(pkg, None)                                           # and the unmodified tool still refuses equal identities
        with pytest.raises(X.TransferError, match="same server and database"):
            real(wc, DB, "production", wc["source_fingerprint"], wc["source_fingerprint"])

    def test_07_export_carries_the_identity_and_no_connection_details(self, monkeypatch):
        stub_uuid(monkeypatch, UUID_STG)
        staged()
        out = export_bytes()
        text = json.dumps(out, ensure_ascii=False)
        pkg = out["package"]
        assert P._valid_fp(pkg["source_db_id"]) and pkg["source_fingerprints"][0] == pkg["source_db_id"] == pkg["source_fingerprint"]
        assert 1 <= len(pkg["source_fingerprints"]) <= 3
        for secret in ("stg-host", "prd-host", "pw@", "user:", "mongodb://", UUID_STG):
            assert secret not in text, secret
        assert X.validate_package(pkg) == []                                      # the tool still accepts the package

    def test_09_refusal_messages_name_no_host_and_no_uuid(self, monkeypatch):
        pkg = export_with_uuid(monkeypatch, UUID_STG)
        stub_uuid(monkeypatch, UUID_STG)
        text = upload("/check", pkg_bytes(pkg)).text
        for secret in ("stg-host", "prd-host", "mongodb", UUID_STG, "pw"):
            assert secret not in text

    @pytest.mark.parametrize("mutate", [
        lambda p: p.update(source_db_id="zz"),
        lambda p: p.update(source_db_id="f" * 64),                                  # not listed in source_fingerprints
        lambda p: p.update(source_db_id=p["source_fingerprints"][1]),                 # listed, but not the package's primary identity
    ])
    def test_inconsistent_package_identities_are_refused(self, monkeypatch, mutate):
        pkg = export_with_uuid(monkeypatch, UUID_STG)
        bad = copy.deepcopy(pkg)
        mutate(bad)
        stub_uuid(monkeypatch, UUID_PRD)
        r = upload("/check", pkg_bytes(bad))
        assert r.status_code == 422 and r.json()["detail"]["code"] == "package_fingerprint_invalid"


class _FakeDb:
    """Only list_collections exists: any other access (a write, creating a collection) would raise."""
    name = "offro_db"

    def __init__(self, rows=None, error=None):
        self.rows, self.error, self.calls = rows, error, []

    def list_collections(self, *a, **k):
        self.calls.append((a, k))
        if self.error:
            raise self.error
        return iter(self.rows or [])


class TestCollectionUuidReader:
    def read(self, monkeypatch, db):
        monkeypatch.setattr(T, "db", db)
        return P._collection_uuid()

    def test_reads_uuid_forms_with_a_name_filter_and_nothing_else(self, monkeypatch):
        import uuid as _u
        from bson.binary import Binary, UuidRepresentation
        u = _u.UUID("12345678-1234-5678-1234-567812345678")
        for val in (u, Binary(u.bytes, 4), u.bytes):
            db = _FakeDb([{"name": T.LANGS, "info": {"uuid": val}}])
            assert self.read(monkeypatch, db) == u.hex
            assert db.calls == [((), {"filter": {"name": T.LANGS}})]               # read-only, filtered to the one collection

    @pytest.mark.parametrize("db", [
        _FakeDb([]), _FakeDb(error=RuntimeError("boom")), _FakeDb([{"name": "x"}]), _FakeDb([{"info": {"uuid": None}}]),
        _FakeDb([{"info": {"uuid": b"\x00" * 16}}]), _FakeDb([{"info": {"uuid": b"short"}}]),
        _FakeDb([{"info": {"uuid": b"\x01" * 16}}, {"info": {"uuid": b"\x02" * 16}}])])
    def test_unavailable_or_unusable_uuid_gives_empty(self, monkeypatch, db):
        assert self.read(monkeypatch, db) == ""

    def test_the_mock_database_cannot_list_collections_so_it_falls_back(self):
        assert P._collection_uuid() == "" and P._db_identity() == ""
