"""Merchant expiry reminders: four item types, 4-day/1-day stages, ONE push per merchant per local day, language + country + timezone,
duplicate prevention (incl. concurrent instances), renewal, ineligible items, FCM failure + retry, admin API, token language."""
import sys
import threading
from datetime import datetime, timedelta

import pytest
from bson import ObjectId
from fastapi.testclient import TestClient

import server
from services import expiry_reminder_templates as T
from services import expiry_reminders as ER

fake = sys.modules["database"].db
c = TestClient(server.app)
SA, LOW = {"Authorization": "Bearer sa"}, {"Authorization": "Bearer low"}
IN_10AM = datetime(2026, 12, 15, 5, 0)          # 10:30 in India (local date 2026-12-15)
D4, D1 = datetime(2026, 12, 19), datetime(2026, 12, 16)   # 4 / 1 days after the Indian local date


class Sender:
    def __init__(self, results=None):
        self.calls, self.results, self.lock = [], list(results or []), threading.Lock()

    def __call__(self, token, title, body, data, collapse):
        with self.lock:
            self.calls.append({"token": token, "title": title, "body": body, "data": data, "collapse": collapse})
            return self.results.pop(0) if self.results else {"ok": True, "error_class": "", "permanent": False}


@pytest.fixture(autouse=True)
def _world():
    for col in ("accounts", "stores", "merchant_products", "merchant_banners", "promo_sliders", "deals", "subscriptions", "autopay_mandates",
                ER.SETTINGS, ER.LOG, ER.DIGESTS, "dashboard_users", "dashboard_roles", "users"):
        fake[col].delete_many({})
    sa = fake.dashboard_roles.insert_one({"role_name": "Super Admin", "permissions": {}}).inserted_id
    lo = fake.dashboard_roles.insert_one({"role_name": "Viewer", "permissions": {"Notifications": {"view": True}}}).inserted_id
    fake.dashboard_users.insert_one({"token": "sa", "status": "active", "full_name": "Asha", "mobile": "91", "role_id": sa})
    fake.dashboard_users.insert_one({"token": "low", "status": "active", "full_name": "Vik", "mobile": "92", "role_id": lo})
    ER.ensure_indexes_safe()
    yield


def merchant(mid="m1", country="IN", lang=None, token="tok-m1"):
    d = {"merchant_id": mid, "phone": "+0", "phone_country": country, "fcm_token": token}
    if lang:
        d["app_language"] = lang
    fake.accounts.insert_one(d)
    return mid


def store(mid="m1", end=D4, name="Cafe One", status="active"):
    return fake.stores.insert_one({"merchant_id": mid, "store_name": name, "status": status, "subscription_end": end}).inserted_id


def product(mid="m1", end=D4, title="Latte", **o):
    return fake.merchant_products.insert_one({"merchant_id": mid, "title": title, "end_date": end, "status": "approved", "is_active": True, **o}).inserted_id


def banner(mid="m1", end="2026-12-19", title="Sale banner", **o):
    return fake.merchant_banners.insert_one({"merchant_id": mid, "title": title, "end_date": end, "status": "approved", "approval_status": "approved",
                                             "is_active": True, **o}).inserted_id


def deal(mid="m1", end="2026-12-19", title="Half price", **o):
    return fake.deals.insert_one({"merchant_id": mid, "title": title, "end_date": end, "status": "active", **o}).inserted_id


def run(now=IN_10AM, s=None, **kw):
    s = s or Sender()
    return s, ER.run_once(now, send=s, **kw)


# ── four item types, two stages ───────────────────────────────────────────────────────────────────────────────────
def test_all_four_types_one_consolidated_four_day_notification():
    merchant(); store(); product(); product(title="Mocha"); banner(); deal()
    s, r = run()
    assert len(s.calls) == 1 and r["digests_sent"] == 1
    m = s.calls[0]
    assert "1 store subscription" in m["body"] and "2 products" in m["body"] and "1 banner" in m["body"] and "1 deal" in m["body"]
    assert "4 days" in m["body"]
    assert m["data"]["type"] == "expiry_reminder" and m["data"]["screen"].startswith("merchant_expiry:subscription")
    d = fake[ER.DIGESTS].find_one({})
    assert d["status"] == "sent" and d["counts"] == {"subscription": 1, "product": 2, "banner": 1, "deal": 1}
    assert fake[ER.LOG].count_documents({"status": "sent", "stage": "first"}) == 5


@pytest.mark.parametrize("make,typ", [(lambda: store(end=D1), "subscription"), (lambda: product(end=D1), "product"),
                                       (lambda: banner(end="2026-12-16"), "banner"), (lambda: deal(end="2026-12-16"), "deal")])
def test_each_type_one_day_final_wording(make, typ):
    merchant(); make()
    s, _ = run()
    assert len(s.calls) == 1 and "tomorrow" in s.calls[0]["body"].lower()
    assert s.calls[0]["data"]["target"] == typ
    assert fake[ER.LOG].find_one({})["stage"] == "final"


def test_four_and_one_day_due_same_day_send_one_notification_with_urgent_wording():
    merchant(); product(end=D4, title="Four"); product(end=D1, title="One"); deal(end="2026-12-16")
    s, _ = run()
    assert len(s.calls) == 1
    assert s.calls[0]["title"] == "Renewal needed" and "some tomorrow" in s.calls[0]["body"]
    assert fake[ER.DIGESTS].find_one({})["kind"] == "mixed"
    assert fake[ER.LOG].count_documents({"status": "sent"}) == 3


def test_single_item_names_the_item_and_its_date():
    merchant(); product(title="Latte")
    s, _ = run()
    assert "Latte" in s.calls[0]["body"] and "19 Dec 2026" in s.calls[0]["body"]
    assert s.calls[0]["data"]["item_id"]                      # a single item deep-links to that item


# ── one push per merchant per local day / duplicates ──────────────────────────────────────────────────────────────
def test_second_run_same_day_sends_nothing_even_for_new_items():
    merchant(); product()
    s, _ = run()
    product(title="Added later")
    s2, _ = run(now=IN_10AM + timedelta(hours=3), s=s)
    assert len(s.calls) == 1


def test_next_day_is_a_new_day_with_its_own_reminder():
    merchant(); product(end=datetime(2026, 12, 19)); product(end=datetime(2026, 12, 16), title="Soon")
    s, _ = run()
    assert len(s.calls) == 1
    s2, _ = run(now=IN_10AM + timedelta(days=1))              # 12-16 local: "Soon" ends 12-16 (0 days) -> nothing; the 12-19 one is 3 days
    assert len(s2.calls) == 0


def test_two_instances_running_together_send_exactly_once():
    for i in range(6):
        merchant(f"m{i}", token=f"t{i}"); product(f"m{i}"); deal(f"m{i}")
    s = Sender()
    barrier = threading.Barrier(4)

    def go():
        barrier.wait()
        ER.run_once(IN_10AM, send=s, instance=str(threading.get_ident()))
    ts = [threading.Thread(target=go) for _ in range(4)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(s.calls) == 6 and len({x["token"] for x in s.calls}) == 6
    assert fake[ER.DIGESTS].count_documents({}) == 6


def test_digest_in_flight_on_another_instance_is_not_sent_again():
    merchant(); product()
    fake[ER.DIGESTS].insert_one({"merchant_id": "m1", "local_date": "2026-12-15", "status": "sending", "attempts": 1,
                                 "lease_until": datetime.utcnow() + timedelta(minutes=5)})
    s, _ = run()
    assert s.calls == []


def test_unique_indexes_exist():
    names = {i["name"] for i in fake[ER.LOG].list_indexes()} | {i["name"] for i in fake[ER.DIGESTS].list_indexes()}
    assert {"expiry_log_unique_item_stage", "expiry_digest_unique_day", "expiry_digest_retry"} <= names


# ── renewal / date change ─────────────────────────────────────────────────────────────────────────────────────────
def test_renewed_item_is_reminded_for_its_new_expiry_and_old_failed_rows_are_superseded():
    merchant(); pid = product(end=D4)
    s = Sender([{"ok": False, "error_class": "UNAVAILABLE", "permanent": False}])
    run(s=s)
    assert fake[ER.LOG].find_one({"item_id": str(pid)})["status"] == "failed"
    fake.merchant_products.update_one({"_id": pid}, {"$set": {"end_date": datetime(2027, 1, 30)}})     # renewed
    run(s=s, now=IN_10AM + timedelta(hours=1))
    assert fake[ER.LOG].find_one({"item_id": str(pid), "expiry_date": "2026-12-19"})["status"] == "superseded"
    assert len(s.calls) == 1                                            # nothing sent for the old date
    s3, _ = run(now=datetime(2027, 1, 26, 5, 0), s=Sender())            # 4 days before the NEW date
    assert len(s3.calls) == 1 and fake[ER.LOG].count_documents({"expiry_date": "2027-01-30", "status": "sent"}) == 1


# ── ineligible items ──────────────────────────────────────────────────────────────────────────────────────────────
def test_ineligible_items_are_never_reminded():
    merchant()
    product(status="deleted"); product(is_active=False); product(status="expired"); product(status="pending"); product(status="rejected")
    product(end=None); product(end=datetime(2026, 12, 10))                          # no date / already expired
    banner(is_active=False); banner(status="deleted"); banner(approval_status="pending", status="pending"); banner(deleted_by_admin=True)
    banner(end=""); banner(end="2026-12-10")
    deal(status="expired"); deal(end=""); deal(end="not a date"); deal(end="2026-12-10")
    store(status="deleted"); store(end=None); store(end=datetime(2026, 12, 10))
    s, _ = run()
    assert s.calls == [] and fake[ER.LOG].count_documents({}) == 0


def test_promo_sliders_are_excluded():
    merchant()
    fake.promo_sliders.insert_one({"merchant_phone": "+0", "title": "Admin banner", "end_date": "2026-12-19", "is_active": True})
    s, _ = run()
    assert s.calls == []


def test_autopay_store_skips_subscription_but_other_items_still_notify():
    merchant(); sid = store(); product()
    fake.autopay_mandates.insert_one({"store_id": str(sid), "merchant_id": "m1", "status": "active"})
    s, _ = run()
    assert len(s.calls) == 1 and "subscription" not in s.calls[0]["body"]
    sid2 = store(name="Second")
    fake.autopay_mandates.insert_one({"store_id": str(sid2), "merchant_id": "m1", "status": "cancelled"})   # cancelled mandate: not active
    fake[ER.DIGESTS].delete_many({}); fake[ER.LOG].delete_many({})
    s2, _ = run()
    assert "1 store subscription" in s2.calls[0]["body"]


def test_subscription_uses_latest_paid_subscription_row_not_only_the_store_copy():
    merchant(); sid = store(end=D4)
    fake.subscriptions.insert_one({"store_id": str(sid), "status": "paid", "end_date": datetime(2027, 3, 1)})        # renewed through the rows
    s, _ = run()
    assert s.calls == []
    fake.subscriptions.delete_many({})
    fake.subscriptions.insert_one({"store_id": str(sid), "status": "pending", "end_date": datetime(2027, 3, 1)})   # unpaid row ignored
    s2, _ = run()
    assert len(s2.calls) == 1


def test_banner_keeps_its_own_expiry_rule():
    merchant()
    banner(end="2026-12-15")          # ends 'today' per the banner rule (start of that day already passed) -> expired, never reminded
    s, _ = run(now=IN_10AM)
    assert s.calls == []


def test_deal_formats_are_understood():
    merchant(); deal(end="19 Dec 2026"); deal(end="2026-12-19T00:00:00", title="Iso")
    s, _ = run()
    assert "2 deals" in s.calls[0]["body"]


def test_admin_switches_global_and_per_type():
    merchant(); store(); product(); banner(); deal()
    ER.save_settings({"types": {"banner": False, "deal": False}})
    s, _ = run()
    assert "banner" not in s.calls[0]["body"] and "deal" not in s.calls[0]["body"] and "product" in s.calls[0]["body"]
    fake[ER.DIGESTS].delete_many({}); fake[ER.LOG].delete_many({})
    ER.save_settings({"enabled": False})
    s2, r = run()
    assert s2.calls == [] and r["enabled"] is False


def test_configurable_intervals():
    merchant(); product(end=datetime(2026, 12, 22))        # 7 days
    ER.save_settings({"first_days": 7, "final_days": 2})
    s, _ = run()
    assert len(s.calls) == 1 and "7 days" in s.calls[0]["body"]


# ── language ──────────────────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("pref,iso,want", [("ar", "IN", "ar"), ("en", "SA", "en"), (None, "SA", "ar"), (None, "JO", "ar"), (None, "IN", "en"),
                                            (None, "NP", "en"), (None, "PH", "en"), ("hi", "SA", "en"), ("ar-SA", "IN", "ar"), ("EN", "JO", "en"),
                                            ("", "JO", "ar"), (None, "ZZ", "en")])
def test_language_selection(pref, iso, want):
    assert ER.pick_language(pref, iso) == want


def test_saved_preference_overrides_country_default_end_to_end():
    merchant("m1", "SA", lang="en"); product("m1")
    merchant("m2", "IN", lang="ar", token="t2"); product("m2")
    merchant("m3", "SA", token="t3"); product("m3")
    s = Sender()
    ER.run_once(datetime(2026, 12, 15, 7, 30), send=s)        # 10:30 in Saudi; India is 13:00 (also inside the window)
    by = {x["token"]: x for x in s.calls}
    assert "Expiring" in by["tok-m1"]["body"]
    assert "تنتهي" in by["t2"]["body"] and "تنتهي" in by["t3"]["body"]
    assert {fake[ER.DIGESTS].find_one({"merchant_id": m})["language"] for m in ("m1",)} == {"en"}


def test_arabic_text_quality():
    r = T.render("ar", "final", {"subscription": 1, "product": 12, "banner": 2, "deal": 3}, 4, {"name": "Cafe", "date": datetime(2026, 12, 20).date()})
    b = r["body"]
    assert "اشتراك متجر واحد" in b and "12 منتجًا" in b and "بانران" in b and "3 عروض" in b and "،" in b
    assert "⁨Cafe⁩" in b and "20 ديسمبر 2026" in b
    assert "{" not in b and "{" not in r["title"]
    assert T.days_phrase("ar", 4) == "4 أيام" and T.days_phrase("ar", 2) == "يومين" and T.days_phrase("ar", 11) == "11 يومًا"
    for kind in ("first", "final", "mixed"):
        x = T.render("ar", kind, {"product": 1}, 4)
        assert "{" not in x["title"] + x["body"] and any("؀" <= ch <= "ۿ" for ch in x["body"])
        y = T.render("en", kind, {"product": 1}, 4)
        assert "{" not in y["title"] + y["body"]
    assert T.render("xx", "first", {"deal": 2}, 4)["lang"] == "en"           # missing translation -> English


# ── timezone ──────────────────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("country,utc_ok,utc_early", [("IN", datetime(2026, 12, 15, 4, 30), datetime(2026, 12, 15, 4, 29)),
                                                      ("SA", datetime(2026, 12, 15, 7, 0), datetime(2026, 12, 15, 6, 59)),
                                                      ("JO", datetime(2026, 12, 15, 7, 0), datetime(2026, 12, 15, 6, 59)),
                                                      ("NP", datetime(2026, 12, 15, 4, 15), datetime(2026, 12, 15, 4, 14)),
                                                      ("PH", datetime(2026, 12, 15, 2, 0), datetime(2026, 12, 15, 1, 59))])
def test_sends_at_ten_local_and_not_before(country, utc_ok, utc_early):
    merchant("m1", country); product("m1", end=datetime(2026, 12, 19))
    s, r = run(now=utc_early)
    assert s.calls == [] and r["outside_window"] == 1
    s2, _ = run(now=utc_ok, s=s)
    assert len(s2.calls) == 1


def test_local_calendar_day_counts_days_in_the_merchants_own_timezone():
    # 2026-12-14 20:00 UTC = 2026-12-15 06:30 India... but 2026-12-15 01:00 Philippines time on 12-15 is 17:00 UTC on 12-14.
    merchant("m1", "PH"); product("m1", end=datetime(2026, 12, 19))
    s, _ = run(now=datetime(2026, 12, 15, 2, 30))              # PH 10:30 on 12-15 -> 4 days
    assert len(s.calls) == 1
    fake[ER.DIGESTS].delete_many({}); fake[ER.LOG].delete_many({})
    s2, _ = run(now=datetime(2026, 12, 14, 18, 30), s=Sender())    # PH 02:30 on 12-15 (before 10:00): nothing yet
    assert s2.calls == []


def test_window_closes_late_in_the_evening():
    merchant(); product()
    s, r = run(now=datetime(2026, 12, 15, 17, 0))               # 22:30 India: too late
    assert s.calls == [] and r["outside_window"] == 1
    s2, _ = run(now=datetime(2026, 12, 15, 15, 0))              # 20:30 India: a missed 10:00 run can still catch up
    assert len(s2.calls) == 1


# ── delivery failure + retry ──────────────────────────────────────────────────────────────────────────────────────
def test_fcm_failure_is_logged_then_retried_without_a_duplicate():
    merchant(); product()
    s = Sender([{"ok": False, "error_class": "UNAVAILABLE", "permanent": False}])
    run(s=s)
    d = fake[ER.DIGESTS].find_one({})
    assert d["status"] == "failed" and d["error_class"] == "UNAVAILABLE" and d["attempts"] == 1
    run(s=s, now=IN_10AM + timedelta(minutes=5))                  # too early to retry
    assert len(s.calls) == 1
    fake[ER.DIGESTS].update_one({}, {"$set": {"next_retry_at": datetime.utcnow() - timedelta(minutes=1), "lease_until": datetime.utcnow() - timedelta(minutes=1)}})
    _, r = run(s=s, now=IN_10AM + timedelta(minutes=30))
    assert r["retried"] == 1 and len(s.calls) == 2 and s.calls[1]["collapse"] == s.calls[0]["collapse"]
    d = fake[ER.DIGESTS].find_one({})
    assert d["status"] == "sent" and d["attempts"] == 2
    run(s=s, now=IN_10AM + timedelta(hours=2))
    assert len(s.calls) == 2                                      # sent: never again today
    assert fake[ER.LOG].find_one({})["status"] == "sent"


def test_permanent_error_is_not_retried():
    merchant(); product()
    s = Sender([{"ok": False, "error_class": "UNREGISTERED", "permanent": True}])
    run(s=s)
    assert fake[ER.DIGESTS].find_one({})["status"] == "failed_final"
    run(s=s, now=IN_10AM + timedelta(hours=3))
    assert len(s.calls) == 1


def test_gives_up_after_max_attempts():
    merchant(); product()
    s = Sender([{"ok": False, "error_class": "UNAVAILABLE", "permanent": False}] * 10)
    for i in range(ER.MAX_ATTEMPTS + 2):
        fake[ER.DIGESTS].update_many({}, {"$set": {"next_retry_at": datetime.utcnow() - timedelta(minutes=1), "lease_until": datetime.utcnow() - timedelta(minutes=1)}})
        run(s=s, now=IN_10AM + timedelta(minutes=i))
    assert len(s.calls) == ER.MAX_ATTEMPTS and fake[ER.DIGESTS].find_one({})["status"] == "failed_final"


def test_sender_exception_never_breaks_the_run_and_releases_the_lease():
    merchant(); product()

    def boom(*a):
        raise RuntimeError("secret-token-xyz")
    r = ER.run_once(IN_10AM, send=boom)
    d = fake[ER.DIGESTS].find_one({})
    assert r["digests_failed"] == 1 and d["status"] == "failed" and d["error_class"] == "RuntimeError"
    assert "secret" not in str(d) and "tok-m1" not in str(d) and "tok-m1" not in str(list(fake[ER.LOG].find()))


def test_merchant_without_device_token_is_logged_not_retried():
    merchant(token=""); product()
    s, r = run()
    assert s.calls == [] and r["skipped_no_token"] == 1
    assert fake[ER.DIGESTS].find_one({})["status"] == "no_token"
    assert fake[ER.LOG].find_one({})["status"] == "skipped_no_token"


def test_fcm_message_shape_has_collapse_key_and_channel():
    from services import fcm_push
    m = fcm_push.build_message("tok", "T", "B", {"type": "expiry_reminder", "n": 3}, "expiry-x")["message"]
    assert m["android"]["collapse_key"] == "expiry-x" and m["apns"]["headers"]["apns-collapse-id"] == "expiry-x"
    assert m["android"]["notification"]["channel_id"] == "offro_high_importance" and m["data"]["n"] == "3" and m["data"]["type"] == "expiry_reminder"
    assert fcm_push.send_to_token("t", "a", "b")["error_class"] == "NOT_CONFIGURED"        # no Firebase env in tests: reports, never raises


# ── admin API ─────────────────────────────────────────────────────────────────────────────────────────────────────
def test_settings_api_permissions_and_validation():
    assert c.get("/admin/expiry-reminders/settings").status_code in (401, 403)
    assert c.get("/admin/expiry-reminders/settings", headers=LOW).status_code == 200
    assert c.put("/admin/expiry-reminders/settings", json={"enabled": False}, headers=LOW).status_code == 403
    r = c.put("/admin/expiry-reminders/settings", json={"enabled": False, "first_days": 5, "final_days": 2, "types": {"deal": False}}, headers=SA)
    assert r.status_code == 200 and r.json()["first_days"] == 5 and r.json()["types"]["deal"] is False and r.json()["types"]["product"] is True
    for bad in ({"first_days": 1, "final_days": 3}, {"first_days": 0}, {"send_hour": 25}, {"enabled": "yes"}, {"types": {"x": True}}, {"nope": 1}, {"first_days": True}):
        assert c.put("/admin/expiry-reminders/settings", json=bad, headers=SA).status_code == 400, bad


def test_history_failures_and_dry_run_expose_no_sensitive_data():
    merchant(); product(); deal()
    s = Sender([{"ok": False, "error_class": "UNAVAILABLE", "permanent": False}])
    run(s=s)
    h = c.get("/admin/expiry-reminders/history", headers=LOW).json()
    assert h["total"] == 1 and h["rows"][0]["status"] == "failed" and len(h["rows"][0]["items"]) == 2
    f = c.get("/admin/expiry-reminders/failures", headers=LOW).json()
    assert f["total"] == 1 and f["rows"][0]["error_class"] == "UNAVAILABLE"
    txt = str(h) + str(f)
    assert "tok-m1" not in txt and "fcm" not in txt.lower() and "phone" not in txt.lower()
    assert c.get("/admin/expiry-reminders/history?status=sent", headers=LOW).json()["total"] == 0
    assert c.post("/admin/expiry-reminders/dry-run", headers=LOW).status_code == 403
    before = fake[ER.LOG].count_documents({})
    fake[ER.DIGESTS].delete_many({}); fake[ER.LOG].delete_many({})
    d = c.post("/admin/expiry-reminders/dry-run", headers=SA)
    assert d.status_code == 200 and fake[ER.LOG].count_documents({}) == 0 and fake[ER.DIGESTS].count_documents({}) == 0 and before == 2


def test_register_token_stores_the_app_language():
    aid = fake.accounts.insert_one({"phone": "+919800000001", "phone_country": "IN"}).inserted_id
    r = c.post("/register-fcm-token", json={"token": "abc123", "user_id": str(aid), "language": "ar_SA"})
    assert r.status_code == 200
    a = fake.accounts.find_one({"_id": aid})
    assert a["fcm_token"] == "abc123" and a["app_language"] == "ar"
    c.post("/register-fcm-token", json={"token": "abc124", "user_id": str(aid)})                 # an older app sends no language: kept
    assert fake.accounts.find_one({"_id": aid})["app_language"] == "ar"
    c.post("/register-fcm-token", json={"token": "abc125", "user_id": str(aid), "language": "<script>"})
    assert fake.accounts.find_one({"_id": aid})["app_language"] == "ar"


def test_thread_is_off_unless_the_env_flag_is_set(monkeypatch):
    monkeypatch.delenv("EXPIRY_REMINDERS_ENABLED", raising=False)
    assert ER.start_if_enabled() is False


def test_failed_digests_retried_by_several_instances_at_once_send_exactly_one_more_push_each():
    for i in range(5):
        merchant(f"r{i}", token=f"rt{i}"); product(f"r{i}")
    fail = Sender([{"ok": False, "error_class": "UNAVAILABLE", "permanent": False}] * 5)
    ER.run_once(IN_10AM, send=fail)
    assert len(fail.calls) == 5 and fake[ER.DIGESTS].count_documents({"status": "failed"}) == 5
    past = datetime.utcnow() - timedelta(minutes=1)
    fake[ER.DIGESTS].update_many({}, {"$set": {"next_retry_at": past, "lease_until": past}})
    ok = Sender()
    barrier = threading.Barrier(4)

    def go():
        barrier.wait()
        ER.run_once(IN_10AM + timedelta(minutes=40), send=ok, instance=str(threading.get_ident()))
    ts = [threading.Thread(target=go) for _ in range(4)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(ok.calls) == 5 and len({x["token"] for x in ok.calls}) == 5
    assert fake[ER.DIGESTS].count_documents({"status": "sent"}) == 5
    ER.run_once(IN_10AM + timedelta(hours=3), send=ok)
    assert len(ok.calls) == 5


def test_real_sending_is_disabled_by_default(monkeypatch):
    monkeypatch.delenv("EXPIRY_REMINDERS_ENABLED", raising=False)
    assert ER.enabled_by_env() is False and ER.start_if_enabled() is False
    merchant(); product()
    r = c.post("/admin/expiry-reminders/dry-run", headers=SA)
    assert r.status_code == 200
    assert fake[ER.DIGESTS].count_documents({}) == 0 and fake[ER.LOG].count_documents({}) == 0
