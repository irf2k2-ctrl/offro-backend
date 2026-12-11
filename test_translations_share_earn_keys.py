"""Share & Earn translation keys in the existing Translation Management system.
Run: python -m pytest test_translations_share_earn_keys.py -q -W ignore

Root cause this guards: keys added to the app's ARB files are NOT in the backend registry until tools/sync_translation_keys.py is run, and
a registered key has no Arabic value until one is stored; so the dashboard showed "No translation keys match" for `earn`.
Fixtures: test_data/app_en_share_earn.arb + app_ar_share_earn.arb (the 39 new keys, copied from the Flutter ARB files) on top of the
existing Phase I fixture (72 keys) standing for "everything that was already registered"."""
import json
import os

import pytest

from services import translations as T
from tools import sync_translation_keys as TOOL
from tools.sync_translation_keys import parse_arb
from translation_test_support import DB, add_ar, client, editor, publish, put, setup_env, super_admin

A = "/admin/translations"
HERE = os.path.dirname(os.path.abspath(__file__))
OLD_EN = os.path.join(HERE, "test_data", "app_en_phasei.arb")
NEW_EN = os.path.join(HERE, "test_data", "app_en_share_earn.arb")
NEW_AR = os.path.join(HERE, "test_data", "app_ar_share_earn.arb")
PREFIXES = ["shareEarn", "walletVouchersEmpty", "walletVoucherAllocated", "walletVoucherCode"]   # exact: other walletVoucher* keys are not ours
REQUESTED = ["shareEarnHeading", "shareEarnRewardPoints", "shareEarnHowItWorks", "shareEarnTermsLink", "shareEarnTermsText",
             "shareEarnPointsPerReferral", "shareEarnShared", "shareEarnRegistered", "shareEarnSuccessfulReferral",
             "shareEarnPendingReferral", "shareEarnLimitReached", "shareEarnWhatsApp", "shareEarnShareMessage", "shareEarnDownload",
             "shareEarnStatusSuccess", "shareEarnStatusAlreadyRegistered", "shareEarnStatusInvalid", "shareEarnStatusFailed"]


@pytest.fixture(autouse=True)
def staging(monkeypatch):
    setup_env(monkeypatch, "staging")


def combined_entries():
    return parse_arb(OLD_EN) + parse_arb(NEW_EN)


def share_keys():
    return sorted(e["key"] for e in parse_arb(NEW_EN))


def ar_texts():
    return {e["key"]: e["english"] for e in parse_arb(NEW_AR)}


def registry_before_this_change():
    """The state of staging today: the 72 older keys registered, the Share & Earn keys not."""
    T.sync_keys(parse_arb(OLD_EN))


def rows(headers, **params):
    q = "&".join(f"{k}={v}" for k, v in params.items())
    return client.get(f"{A}/strings?{q}", headers=headers).json()


# ═════ the problem, reproduced ════════════════════════════════════════════════════════════════════════════════════
def test_before_registration_the_dashboard_finds_nothing_for_earn():
    sa = super_admin()
    registry_before_this_change()
    add_ar(sa)
    d = rows(sa, lang="ar", track="app", filter="missing", q="shareEarn")
    assert d["total"] == 0 and d["rows"] == []                                   # "No translation keys match", as seen on staging


# ═════ registration (add-only) ════════════════════════════════════════════════════════════════════════════════════
def test_add_only_registers_every_share_earn_key_and_changes_nothing_else():
    registry_before_this_change()
    before = {d["key"]: d for d in DB.translation_keys.find({}, {"_id": 0})}
    r = T.register_missing_keys(combined_entries())
    assert r["added"] == 39 == len(share_keys()) and r["skipped_existing"] == 72
    assert sum(k.startswith("shareEarn") for k in share_keys()) == 35 and sum(k.startswith("walletVoucher") for k in share_keys()) == 4
    after = {d["key"]: d for d in DB.translation_keys.find({}, {"_id": 0})}
    assert len(after) == 72 + 39
    for k, d in before.items():
        assert after[k] == d                                                     # every existing record is byte-for-byte unchanged
    assert not any(d.get("deprecated") for d in after.values())
    assert T.register_missing_keys(combined_entries()) == {"added": 0, "skipped_existing": 111, "added_keys": []}   # idempotent


def test_add_only_never_deprecates_updates_or_reactivates_existing_keys():
    registry_before_this_change()
    DB.translation_keys.update_one({"key": "loginGuest"}, {"$set": {"deprecated": True, "english": "OLD ENGLISH"}})
    DB.translation_keys.insert_one({"key": "somethingOnlyInTheRegistry", "english": "x", "group": "app", "deprecated": False, "is_plural": False})
    T.register_missing_keys(parse_arb(NEW_EN))                                   # a partial list must not deprecate anything
    assert DB.translation_keys.find_one({"key": "loginGuest"})["deprecated"] is True
    assert DB.translation_keys.find_one({"key": "loginGuest"})["english"] == "OLD ENGLISH"
    assert DB.translation_keys.find_one({"key": "somethingOnlyInTheRegistry"})["deprecated"] is False


def test_registered_keys_carry_the_same_data_as_the_arb_and_the_app_text_category():
    registry_before_this_change()
    T.register_missing_keys(combined_entries())
    for e in parse_arb(NEW_EN):
        d = DB.translation_keys.find_one({"key": e["key"]})
        assert d["english"] == e["english"] and d["group"] == "app" and T.track_of(d) == "app"
        assert d["placeholders"] == e["placeholders"] and d["deprecated"] is False and d["is_plural"] is False
        assert d["screen_group"] in ("share_earn", "wallet", "profile")
    assert DB.translation_keys.find_one({"key": "shareEarnEarnLine"})["placeholders"] == ["points"]
    # developer metadata is never registered as a translation
    assert DB.translation_keys.count_documents({"key": {"$regex": "^@"}}) == 0


# ═════ Arabic values ══════════════════════════════════════════════════════════════════════════════════════════════
def test_every_bundled_arabic_text_passes_the_modules_own_validation_and_is_really_arabic():
    registry_before_this_change()
    T.register_missing_keys(combined_entries())
    import re
    for k, v in ar_texts().items():
        T.validate_value(T.get_key(k), v)                                        # raises on any rule violation
        assert re.search("[؀-ۿ]", v), k
    for e in parse_arb(NEW_EN):
        assert e["english"].strip()


def test_seeding_stores_missing_arabic_as_working_values_only_for_the_named_prefixes_and_never_overwrites(monkeypatch):
    sa = super_admin()
    registry_before_this_change()
    T.register_missing_keys(combined_entries())
    add_ar(sa)
    assert put(sa, "loginGuest", "ARABIC ALREADY THERE (edited by an admin)").status_code == 200
    mine = ar_texts()
    mine["shareEarnHeading"] = "SHOULD NOT BE STORED"                            # pre-existing admin value wins (set below)
    assert put(sa, "shareEarnHeading", "قيمة أدخلها المسؤول").status_code == 200
    unrelated = dict(mine, loginGuest="MUST NOT BE TOUCHED")                     # a key outside the prefixes
    before_other = DB.translation_values.find_one({"lang": "ar", "key": "loginGuest"}, {"_id": 0})
    r = T.seed_missing_values("ar", unrelated, PREFIXES)
    assert r["seeded"] == 38 and r["already_had_value"] == 1 and r["invalid"] == {} and r["not_registered"] == []
    assert DB.translation_values.find_one({"lang": "ar", "key": "shareEarnHeading"})["value"] == "قيمة أدخلها المسؤول"
    assert DB.translation_values.find_one({"lang": "ar", "key": "loginGuest"}, {"_id": 0}) == before_other
    assert DB.translation_values.count_documents({"lang": "ar", "source": "seed"}) == 38
    assert T.seed_missing_values("ar", unrelated, PREFIXES)["seeded"] == 0     # idempotent
    with pytest.raises(T.TranslationError):
        T.seed_missing_values("ar", unrelated, [])                               # never "every key"


def test_seeding_validates_and_skips_unregistered_or_invalid_texts():
    sa = super_admin()
    registry_before_this_change()
    T.register_missing_keys(parse_arb(NEW_EN))
    add_ar(sa)
    texts = {"shareEarnHeading": "<b>bad</b>", "shareEarnEarnLine": "اربح بدون متغير", "shareEarnWhatsApp": "واتساب",
             "shareEarnNotInTheRegistry": "نص"}
    r = T.seed_missing_values("ar", texts, ["shareEarn"])
    assert r["seeded"] == 1 and r["seeded_keys"] == ["shareEarnWhatsApp"]
    assert r["invalid"] == {"shareEarnHeading": "html_not_allowed", "shareEarnEarnLine": "placeholder_mismatch"}
    assert r["not_registered"] == ["shareEarnNotInTheRegistry"]


# ═════ the Admin Dashboard API ════════════════════════════════════════════════════════════════════════════════════
def unrelated_earn_matches():
    """Keys of the OLD registry that merely contain the letters 'earn' (e.g. 'learn'); they are not Share & Earn keys."""
    return sum(1 for e in parse_arb(OLD_EN) if "earn" in (e["key"] + e["english"]).lower())


def register_and_seed(sa):
    registry_before_this_change()
    add_ar(sa)
    T.register_missing_keys(combined_entries())
    return T.seed_missing_values("ar", ar_texts(), PREFIXES)


def test_dashboard_lists_edits_filters_and_searches_the_keys():
    sa = super_admin()
    assert register_and_seed(sa)["seeded"] == 39
    d = rows(sa, lang="ar", track="app", q="earn")                              # Arabic + App text + search "earn"
    got = {r["key"] for r in d["rows"]}
    assert set(share_keys()) - {k for k in share_keys() if k.startswith("walletVoucher")} <= got
    assert set(REQUESTED) <= got and d["total"] == 35 + unrelated_earn_matches()
    row = {r["key"]: r for r in d["rows"]}["shareEarnHowItWorks"]
    assert row["english"] == "How it works" and row["value"] == "كيف يعمل" and row["status"] == "modified" and row["placeholders"] == []
    assert {r["key"]: r for r in d["rows"]}["shareEarnEarnLine"]["placeholders"] == ["points"]
    # filters: Missing no longer lists them (valid Arabic is available), Modified does, Published does not yet
    assert rows(sa, lang="ar", track="app", filter="missing", q="shareEarn")["total"] == 0
    assert rows(sa, lang="ar", track="app", filter="modified", q="shareEarn")["total"] == 35
    assert rows(sa, lang="ar", track="app", filter="published", q="shareEarn")["total"] == 0
    # search also finds by English text, and the legal track does not contain them
    assert any(r["key"] == "shareEarnTermsText" for r in rows(sa, lang="ar", track="app", q="Self-referrals")["rows"])
    assert rows(sa, lang="ar", track="legal", q="earn")["total"] == 0
    # editing works through the normal endpoint, including placeholders and multi-line terms
    assert put(sa, "shareEarnShared", "تمت المشاركة (معدّل)").status_code == 200
    assert put(sa, "shareEarnEarnLine", "اربح {points} لكل إحالة").status_code == 200
    assert put(sa, "shareEarnEarnLine", "اربح بدون متغير").status_code == 422
    terms = ar_texts()["shareEarnTermsText"]
    assert "\n" in terms and put(sa, "shareEarnTermsText", terms + "\n5. بند إضافي.").status_code == 200


def test_before_seeding_registered_keys_show_as_missing_and_the_viewer_can_see_them():
    sa = super_admin()
    registry_before_this_change()
    add_ar(sa)
    T.register_missing_keys(combined_entries())
    d = rows(sa, lang="ar", track="app", filter="missing", q="shareEarn")
    assert d["total"] == 35                                                       # visible now; Missing until a value exists
    from translation_test_support import viewer
    assert rows(viewer(), lang="ar", track="app", q="shareEarn")["total"] == 35


# ═════ publishing and the remote manifest ═════════════════════════════════════════════════════════════════════════
def test_publish_updates_the_manifest_and_serves_the_arabic_values_to_the_app():
    sa = super_admin()
    register_and_seed(sa)
    assert client.get("/translations/manifest").json()["languages"] == []        # nothing published yet
    r = publish(sa, note="Share & Earn")
    assert r.status_code == 200 and r.json()["version"] == 1
    m = client.get("/translations/manifest").json()["languages"][0]
    assert m["code"] == "ar" and m["direction"] == "rtl" and m["tracks"]["app"]["version"] == 1
    f = client.get("/translations/ar?track=app").json()
    assert f["hash"] == m["tracks"]["app"]["hash"] and f["direction"] == "rtl"
    for k in share_keys():
        assert f["strings"][k] == ar_texts()[k], k                              # the exact Arabic the app bundles, served remotely
    assert "{points}" in f["strings"]["shareEarnEarnLine"]
    assert rows(sa, lang="ar", track="app", filter="published", q="shareEarn")["total"] == 35
    assert rows(sa, lang="ar", track="app", filter="modified", q="shareEarn")["total"] == 0
    # an edit after publishing: Modified again, version/hash change only after the next publish
    h1 = f["hash"]
    assert put(sa, "shareEarnDownload", "حمّل OffrO الآن").status_code == 200
    assert client.get("/translations/manifest").json()["languages"][0]["tracks"]["app"]["hash"] == h1
    assert publish(sa).json()["version"] == 2
    m2 = client.get("/translations/manifest").json()["languages"][0]["tracks"]["app"]
    assert m2["version"] == 2 and m2["hash"] != h1
    assert client.get("/translations/ar?track=app").json()["strings"]["shareEarnDownload"] == "حمّل OffrO الآن"
    assert client.get("/translations/en?track=app").status_code == 404           # English is never served as an override


def test_publishing_never_changes_or_drops_unrelated_translations():
    sa = super_admin()
    registry_before_this_change()
    add_ar(sa)
    assert put(sa, "loginGuest", "المتابعة كضيف").status_code == 200
    assert publish(sa).status_code == 200
    T.register_missing_keys(combined_entries())
    T.seed_missing_values("ar", ar_texts(), PREFIXES)
    assert publish(sa).json()["version"] == 2
    s = client.get("/translations/ar?track=app").json()["strings"]
    assert s["loginGuest"] == "المتابعة كضيف" and len(s) == 40


def test_the_kill_switch_still_disables_remote_text_for_the_new_keys():
    sa = super_admin()
    register_and_seed(sa)
    publish(sa)
    assert client.post(A + "/kill-switch", headers=sa, json={"enabled": True, "reason": "test"}).status_code == 200
    assert client.get("/translations/manifest").json()["kill_switch"] is True
    assert client.get("/translations/ar?track=app").status_code == 404


# ═════ the command-line tool ══════════════════════════════════════════════════════════════════════════════════════
def test_tool_dry_run_writes_nothing_and_apply_registers_and_seeds(capsys):
    sa = super_admin()
    registry_before_this_change()
    add_ar(sa)
    combo = os.path.join(HERE, "test_data", "_combined_en.arb")
    en = {**json.load(open(OLD_EN, encoding="utf-8")), **json.load(open(NEW_EN, encoding="utf-8"))}
    json.dump(en, open(combo, "w", encoding="utf-8"), ensure_ascii=False)
    try:
        args = [combo, "--add-only", "--seed-arabic", NEW_AR] + [x for p in PREFIXES for x in ("--prefix", p)]
        assert TOOL.main(args) == 0 and "Dry run" in capsys.readouterr().out
        assert DB.translation_keys.count_documents({}) == 72 and DB.translation_values.count_documents({}) == 0
        assert TOOL.main(args[:4]) == 2 and "needs at least one --prefix" in capsys.readouterr().out
        assert TOOL.main([combo, "--report", "--seed-arabic", NEW_AR] + [x for p in PREFIXES for x in ("--prefix", p)]) == 0
        out = capsys.readouterr().out
        assert "registered 72 of 111" in out and "not registered (39)" in out and "Read-only" in out
        assert DB.translation_keys.count_documents({}) == 72                         # the report wrote nothing
        assert TOOL.main(args + ["--apply"]) == 0
        out = capsys.readouterr().out
        assert "'added': 39" in out and "stored as working values (Modified, not published): 39" in out
        assert DB.translation_keys.count_documents({}) == 111 and DB.translation_values.count_documents({"lang": "ar"}) == 39
        assert TOOL.main(args + ["--apply"]) == 0                                    # safe to repeat
        out = capsys.readouterr().out
        assert "'added': 0" in out and "stored as working values (Modified, not published): 0" in out
        assert [d for d in DB.translation_audit.find({"action": "sync_keys_tool"})]
        assert TOOL.main([combo, "--report"]) == 0 and "not registered (0)" in capsys.readouterr().out
    finally:
        os.remove(combo)


def test_the_old_full_sync_behaviour_is_unchanged():
    assert T.sync_keys(parse_arb(OLD_EN)) == {"added": 72, "updated": 0, "deprecated": 0}
    assert T.sync_keys(parse_arb(OLD_EN) + parse_arb(NEW_EN)) == {"added": 39, "updated": 72, "deprecated": 0}
    assert T.sync_keys(parse_arb(OLD_EN))["deprecated"] == 39                           # the documented behaviour of a full sync


def test_the_real_flutter_arb_files_when_present_register_and_validate():
    en, ar = (os.path.join(HERE, "..", "fe", "lib", "l10n", f"app_{c}.arb") for c in ("en", "ar"))
    if not (os.path.exists(en) and os.path.exists(ar)):
        pytest.skip("Flutter project not next to the backend")
    sa = super_admin()
    add_ar(sa)
    T.register_missing_keys(parse_arb(en))
    r = T.seed_missing_values("ar", {e["key"]: e["english"] for e in parse_arb(ar)}, PREFIXES)
    assert r["seeded"] == 39 and r["invalid"] == {} and r["not_registered"] == []
