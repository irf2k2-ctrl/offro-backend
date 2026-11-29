"""WhatsApp campaigns: the run mode (TEST / LIVE) is saved on the server, shown on the Review & schedule screen exactly as saved, and a LIVE
confirmation never survives an unschedule, a revert to draft, a new schedule or a changed audience. Meta and the sender are fake: nothing
reaches a network and no message is ever sent. Run:  python -m pytest test_wa_live_mode_visibility.py -q -W ignore"""
import json
import os
import re
import shutil
import subprocess
from datetime import datetime, timedelta

import pytest

import services.wa_campaign_manager as M
import services.wa_campaign_worker as W
import test_wa_campaign_lifecycle as L
from test_wa_campaign_lifecycle import (BASE, P1, P2, TESTNUM, _env, act, admin, audit_log, client, confirm_body, H, meta,  # noqa: F401
                                        mk, patch, ready_campaign, sender, world)
from test_wa_campaign_worker import camp, drain, on, tick

D = L._DB
HERE = os.path.dirname(os.path.abspath(__file__))


def detail(cid):
    r = client.get("%s/%s" % (BASE, cid), headers=H("adm"))
    assert r.status_code == 200, r.text
    return r.json()


def schedule(cid):
    r = act(cid, "schedule", **confirm_body(cid))
    assert r.status_code == 200, r.text
    return r.json()["campaign"]


def go_live(cid, n=None, expect=200):
    n = detail(cid)["snapshot"]["eligible"] if n is None else n
    r = act(cid, "run-config", mode="live", confirm={"acknowledge": True, "mode": "live", "eligible_count": n})
    assert r.status_code == expect, r.text
    return r


def due(cid):
    """Pretend the send time has arrived (the schedule endpoint itself requires a future time)."""
    D[M.CAMPAIGNS].update_one({"_id": M.ObjectId(cid)}, {"$set": {"schedule.send_at": datetime.utcnow() - timedelta(minutes=1)}})


# ═════════ backend ═════════

def test_1_a_new_campaign_is_in_test_mode(admin):
    c = mk()
    assert detail(c["id"])["run_config"] == {"mode": "test", "set_at": None}


def test_2_scheduling_without_a_live_confirmation_keeps_test_mode(admin, _env, sender):
    cid, _ids = ready_campaign()
    out = schedule(cid)
    assert out["run_config"] == {"mode": "test", "set_at": None}
    assert "run_config" not in camp(cid)                                    # nothing was saved: test is the default, not a stored choice
    due(cid)
    on(_env, P1, P2)
    _env["mp"].setenv("WA_CAMPAIGN_BULK_LIVE_ENABLED", "1")                 # even with the live key on, an unconfirmed campaign runs as test
    W.launch_due()
    assert camp(cid)["run"]["mode"] == "test" and sender.calls == []


def test_3_confirming_live_saves_it_and_the_detail_response_shows_it(admin):
    cid, _ids = ready_campaign()
    schedule(cid)
    r = go_live(cid)
    assert r.json()["mode"] == "live" and r.json()["run_config"]["mode"] == "live"
    assert camp(cid)["run_config"]["mode"] == "live"
    d = detail(cid)
    assert d["run_config"]["mode"] == "live" and d["run_config"]["set_at"].endswith("Z")
    assert set(d["run_config"]) == {"mode", "set_at"}, "nothing else of run_config (who set it) is exposed"
    assert "set_by" not in json.dumps(d)
    # a campaign list row (built from the same detail) still works
    assert client.get(BASE, headers=H("adm")).status_code == 200


def test_5_reopening_shows_the_saved_mode(admin):
    cid, _ids = ready_campaign()
    schedule(cid)
    go_live(cid)
    assert detail(cid)["run_config"]["mode"] == detail(cid)["run_config"]["mode"] == "live"
    assert client.get("%s/%s/run" % (BASE, cid), headers=H("adm")).json()["mode"] == "live"          # Run & report agrees


def test_6_switching_back_to_test_is_saved_and_shown(admin):
    cid, _ids = ready_campaign()
    schedule(cid)
    go_live(cid)
    r = act(cid, "run-config", mode="test")
    assert r.status_code == 200 and r.json()["run_config"]["mode"] == "test"
    assert detail(cid)["run_config"]["mode"] == "test"


def test_7_unscheduling_a_live_campaign_clears_the_live_confirmation(admin):
    cid, _ids = ready_campaign()
    schedule(cid)
    go_live(cid)
    assert act(cid, "unschedule").status_code == 200
    assert "run_config" not in camp(cid)
    assert detail(cid)["run_config"] == {"mode": "test", "set_at": None}


def test_8_reverting_to_draft_clears_a_live_confirmation(admin):
    cid, _ids = ready_campaign()
    # a campaign that already carries a LIVE choice (saved before this fix, or by any other path) while it is ready
    D[M.CAMPAIGNS].update_one({"_id": M.ObjectId(cid)}, {"$set": {"run_config": {"mode": "live", "set_at": datetime.utcnow()}}})
    assert act(cid, "revert-to-draft").status_code == 200
    assert "run_config" not in camp(cid) and detail(cid)["run_config"]["mode"] == "test"


def test_9_rescheduling_starts_in_test_and_needs_a_fresh_live_confirmation(admin, _env, sender):
    cid, _ids = ready_campaign()
    schedule(cid)
    go_live(cid)
    act(cid, "unschedule")
    out = schedule(cid)
    assert out["run_config"]["mode"] == "test"
    # the same, for a campaign left in ready by the old behaviour with a stale live choice: scheduling drops it
    act(cid, "unschedule")
    D[M.CAMPAIGNS].update_one({"_id": M.ObjectId(cid)}, {"$set": {"run_config": {"mode": "live", "set_at": datetime.utcnow()}}})
    assert schedule(cid)["run_config"]["mode"] == "test" and "run_config" not in camp(cid)
    # and the worker really runs it as test even with every live key on
    due(cid)
    on(_env, P1, P2)
    _env["mp"].setenv("WA_CAMPAIGN_BULK_LIVE_ENABLED", "1")
    W.launch_due()
    assert camp(cid)["run"]["mode"] == "test"


def test_10_a_changed_audience_needs_the_current_eligible_count(admin):
    cid, ids = ready_campaign()
    old = detail(cid)["snapshot"]["eligible"]
    schedule(cid)
    go_live(cid, old)
    act(cid, "unschedule")
    assert act(cid, "revert-to-draft").status_code == 200
    assert patch(cid, audience={"merchants": {"ids": ids[:1]}}).status_code == 200            # a smaller audience
    assert act(cid, "validate").status_code == 200
    new = detail(cid)["snapshot"]["eligible"]
    assert new != old
    assert detail(cid)["run_config"]["mode"] == "test"
    schedule(cid)
    r = go_live(cid, old, expect=400)                                                        # the old count is refused
    assert r.json()["detail"]["code"] == "confirmation_required"
    assert detail(cid)["run_config"]["mode"] == "test"
    go_live(cid, new)                                                                        # the current one is accepted
    assert detail(cid)["run_config"]["mode"] == "live"


def test_11_the_audit_log_records_the_real_outcome_and_no_personal_data(admin):
    cid, _ids = ready_campaign()
    schedule(cid)
    go_live(cid, 99, expect=400)                                                             # refused
    go_live(cid)                                                                             # ok
    act(cid, "run-config", mode="test")                                                      # ok
    rows = [(a["outcome"], (a.get("details") or {}).get("mode"), (a.get("details") or {}).get("reason")) for a in audit_log("campaign.run_config")]
    assert rows.count(("attempt", "live", None)) == 2 and rows.count(("attempt", "test", None)) == 1
    assert ("refused", "live", "confirmation_required") in rows
    assert ("ok", "live", None) in rows and ("ok", "test", None) in rows
    ok = [a for a in audit_log("campaign.run_config") if a["outcome"] == "ok"][0]
    assert ok["campaign_id"] == cid and ok["details"]["eligible"] == detail(cid)["snapshot"]["eligible"]
    blob = json.dumps([{k: v for k, v in a.items() if k != "_id"} for a in audit_log("campaign.run_config")], default=str)
    for secret in (P1, P2, TESTNUM):
        assert secret not in blob and secret[-4:] not in blob.replace(cid, "")
    # a refusal for another reason (not scheduled) is also recorded as refused
    c2, _ = ready_campaign()
    assert act(c2, "run-config", mode="test").status_code == 409
    assert any(a["outcome"] == "refused" and a["campaign_id"] == c2 and a["details"]["reason"] == "not_scheduled" for a in audit_log("campaign.run_config"))


def test_12_test_number_restriction_and_the_live_key_still_apply(admin, _env, sender):
    cid, _ids = ready_campaign()
    schedule(cid)
    go_live(cid)
    act(cid, "unschedule")
    schedule(cid)                                                                            # back to test
    due(cid)
    on(_env, TESTNUM)                                                                        # allow-list holds ONLY the test number, not P1 / P2
    _env["mp"].setenv("WA_CAMPAIGN_BULK_LIVE_ENABLED", "1")
    drain()
    assert sender.calls == [], "test mode reaches nobody outside the allow-list"
    assert {r["cancel_reason"] for r in D[M.RECIPIENTS].find({"campaign_id": cid}) if r.get("cancel_reason")} == {"not_a_test_number"}
    # a LIVE campaign still needs the live key: with it off the campaign stays scheduled and nothing is sent
    c2, _ = ready_campaign()
    schedule(c2)
    go_live(c2)
    due(c2)
    _env["mp"].delenv("WA_CAMPAIGN_BULK_LIVE_ENABLED")
    W.launch_due()
    assert camp(c2)["status"] == "scheduled" and sender.calls == []


# ═════════ Review & schedule screen (the real editor JS against a fake server; no browser, no network) ═════════

NODE = shutil.which("node")


def screens(scenarios):
    p = subprocess.run([NODE, os.path.join(HERE, "test_wa_live_mode_panel_harness.js"), json.dumps(scenarios)], capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    return json.loads(p.stdout)


needs_node = pytest.mark.skipif(not NODE, reason="node is not installed")


@needs_node
def test_4_the_screen_shows_live_immediately_and_again_after_reopening_and_back_to_test():
    r = screens({"s": {"actions": [["live", "ed-runmode-live"], ["reopened", "ed-reload"], ["back", "ed-runmode-test"], ["reopened_test", "ed-reload"]]}})["s"]
    st = r["steps"]
    assert "Test: allow-listed numbers only" in st["opened"]["actions"] and "LIVE MODE" not in st["opened"]["actions"]
    assert "Switch to LIVE mode" in st["opened"]["actions"] and "Use test mode" not in st["opened"]["actions"]
    live = st["live"]["actions"]                                              # same screen, no tab change
    assert "LIVE MODE" in live and "LIVE: all eligible recipients" in live and "Test: allow-listed numbers only" not in live
    assert "Use test mode" in live and "Switch to LIVE mode" not in live
    assert "LIVE MODE" in st["reopened"]["actions"] and "LIVE: all eligible recipients" in st["reopened"]["actions"]
    assert "Test: allow-listed numbers only" in st["back"]["actions"] and "LIVE MODE" not in st["back"]["actions"]
    assert "Test: allow-listed numbers only" in st["reopened_test"]["actions"]
    assert r["saved"]["mode"] == "test"
    # it redraws from the server's answer: after the POST the screen asked the server for the campaign again
    gets = [c for c in r["calls"] if c == ["GET", "/campaigns/c1"]]
    assert len(gets) >= 3
    assert ["ok", "Run mode: LIVE."] in r["toasts"]


@needs_node
def test_the_screen_shows_what_the_server_saved_not_a_local_assumption():
    out = screens({
        "saved_live": {"initial": {"mode": "live", "set_at": "2026-11-29T14:00:00Z"}},
        "refused": {"reject": "Live mode needs confirm {acknowledge: true, mode: 'live', eligible_count: 3}.", "actions": [["after", "ed-runmode-live"]]},
        "unreadable": {"omitRunConfig": True},
    })
    assert "LIVE MODE" in out["saved_live"]["steps"]["opened"]["actions"] and "Live confirmed" in out["saved_live"]["steps"]["opened"]["actions"]
    after = out["refused"]["steps"]["after"]
    assert "LIVE MODE" not in after["actions"] and "Test: allow-listed numbers only" in after["actions"]       # the server refused: still test
    assert "Live mode needs confirm" in after["msg"]
    un = out["unreadable"]["steps"]["opened"]["actions"]
    assert "could not be read" in un and "Test: allow-listed numbers only" not in un and "LIVE MODE" not in un


@needs_node
def test_declining_the_confirmation_changes_nothing():
    r = screens({"s": {"confirm": False, "actions": [["after", "ed-runmode-live"]]}})["s"]
    assert ["POST", "/campaigns/c1/run-config"] not in r["calls"] and "LIVE MODE" not in r["steps"]["after"]["actions"]


def test_the_confirmation_wording_is_accurate_and_the_ui_never_trusts_the_post_reply():
    ed = open(os.path.join(HERE, "static/js/wa_campaigns_editor.js"), encoding="utf-8").read()
    core = open(os.path.join(HERE, "static/js/wa_campaigns.js"), encoding="utf-8").read()
    dlg = ed[ed.index("title: 'Switch to LIVE mode?'"):][:2200]
    assert "non-Production" not in ed and "non-Production" not in core
    for needle in ("confirmed live mode here", "live-sending key", "kill switch", "consent and eligibility", "in Production"):
        assert needle in dlg, needle
    assert "type: String(snap.eligible)" in dlg and "checkbox:" in dlg
    assert not re.search(r"E\.c\s*=\s*await api\(path\('/run-config'\)", ed), "the screen must be redrawn from the saved campaign, not from the POST reply"
