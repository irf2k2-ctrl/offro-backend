"""WhatsApp Campaigns admin enhancements: rename imported lists, Bulk Record Consent, permanent campaign delete.
Meta / sender are fake; nothing touches the network.  Run:  python -m pytest test_wa_admin_enhancements.py -q -W ignore"""
from datetime import datetime, timedelta

import pytest

import services.wa_audience as AU
import services.wa_campaign_manager as M
import services.wa_campaign_worker as W
import services.wa_consent as C
import test_wa_campaign_lifecycle as L
from test_wa_campaign_lifecycle import (P1, P2, P3, P4, _env, admin, audit_log, client, make_user, grant, H, meta, mk, patch, act,  # noqa: F401
                                        ready_campaign, sender, start, stop, admin_consent, world)
from test_wa_campaign_worker import scheduled, tick, states, camp, ADMIN  # noqa: F401

D = L._DB
ROOT = "/admin/whatsapp-campaigns"
IMP = ROOT + "/audience/imports"
BASE = ROOT + "/campaigns"
WHEN = (datetime.utcnow() - timedelta(days=1)).isoformat() + "Z"
Q1, Q2, Q3 = "919811111111", "919822222222", "919833333333"


def mk_import(phones, token="adm"):
    r = client.post(IMP, headers=H(token), json={"entries": [{"phone": p, "name": "N%d" % i} for i, p in enumerate(phones)]})
    assert r.status_code == 200, r.text
    return r.json()["import_id"]


def bulk(import_id, refs=None, token="adm", **over):
    body = {"import_id": import_id, "source": "signup_form", "evidence_ref": "FORM-2026-001", "consented_at": WHEN, "attested": True}
    if refs is None:
        body["select_all"] = True
    else:
        body["refs"] = refs
    body.update(over)
    return client.post(ROOT + "/consent/from-list", headers=H(token), json=body)


def ledger():
    return list(D[C.EVENTS].find({"event": "admin_opt_in"}))


# ═════════════════════ Enhancement 1: rename ═════════════════════

def test_rename_changes_only_the_name(admin):
    iid = mk_import([Q1, Q2])
    before = D[AU.IMPORTS].find_one({"_id": AU.ObjectId(iid)})
    r = client.patch("%s/%s" % (IMP, iid), headers=H("adm"), json={"name": "  December   Merchant Contacts "})
    assert r.status_code == 200 and r.json()["name"] == "December Merchant Contacts"
    after = D[AU.IMPORTS].find_one({"_id": AU.ObjectId(iid)})
    assert after["_id"] == before["_id"] and after["recipients"] == before["recipients"] and after["counts"] == before["counts"]
    assert D[AU.IMPORTS].count_documents({}) == 1
    items = client.get(IMP, headers=H("adm")).json()["items"]
    assert items[0]["name"] == "December Merchant Contacts" and items[0]["counts"]["valid"] == 2
    assert [a["outcome"] for a in audit_log("audience.import_rename")] == ["attempt", "renamed"]


@pytest.mark.parametrize("name", ["", "   ", None, 5, "x" * 81, "bad\x00name"])
def test_rename_validates_the_name(admin, name):
    iid = mk_import([Q1])
    assert client.patch("%s/%s" % (IMP, iid), headers=H("adm"), json={"name": name}).status_code == 400
    assert not D[AU.IMPORTS].find_one({})["name"] if "name" in D[AU.IMPORTS].find_one({}) else True


def test_rename_unknown_extra_fields_and_missing(admin):
    iid = mk_import([Q1])
    assert client.patch("%s/%s" % (IMP, iid), headers=H("adm"), json={"name": "ok", "recipients": []}).status_code == 400
    assert client.patch(IMP + "/64b000000000000000000000", headers=H("adm"), json={"name": "ok"}).status_code == 404
    assert client.patch(IMP + "/not-an-id", headers=H("adm"), json={"name": "ok"}).status_code == 404


def test_rename_needs_edit_permission(admin):
    iid = mk_import([Q1])
    make_user("viewer", grant("view"))
    assert client.patch("%s/%s" % (IMP, iid), headers=H("viewer"), json={"name": "Nope name"}).status_code == 403
    assert client.patch("%s/%s" % (IMP, iid), json={"name": "Nope name"}).status_code in (401, 403)


def test_renamed_list_still_works_in_a_campaign(admin):
    sync_ids = world()                                                     # template enabled, consent in place
    iid = mk_import([P1, P2])
    assert client.patch("%s/%s" % (IMP, iid), headers=H("adm"), json={"name": "Renamed list"}).status_code == 200
    c = mk()
    assert patch(c["id"], template={"name": "offro_offer", "language": "en"}, audience={"imports": [iid]}).status_code == 200
    assert act(c["id"], "validate").status_code == 200


# ═════════════════════ Enhancement 2: bulk consent ═════════════════════

def test_contacts_listing_is_masked_and_shows_status(admin):
    iid = mk_import([Q1, Q2])
    start(Q2)
    r = client.get("%s/%s/contacts" % (IMP, iid), headers=H("adm")).json()
    assert r["total"] == 2 and [i["phone_masked"] for i in r["items"]] == ["***1111", "***2222"]
    assert [i["consent"] for i in r["items"]] == ["none", "opted_in"]
    assert Q1 not in str(r) and Q2 not in str(r)


def test_a_number_in_a_list_is_never_opted_in_by_itself(admin):
    mk_import([Q1, Q2])
    assert D[C.CONTACTS].count_documents({}) == 0 and ledger() == []


def test_bulk_records_selected_contacts_only(admin):
    iid = mk_import([Q1, Q2, Q3])
    r = bulk(iid, refs=[0, 2])
    assert r.status_code == 200, r.text
    b = r.json()
    assert (b["selected"], b["recorded"], b["already_opted_in"], b["skipped"], b["failed"]) == (2, 2, 0, 0, 0)
    assert C.consent_status(Q1) == "opted_in" and C.consent_status(Q3) == "opted_in" and C.consent_status(Q2) == "unknown"
    ev = ledger()
    assert len(ev) == 2 and all(e["admin_id"] and e["evidence_ref"] == "FORM-2026-001" and e["attested"] for e in ev)
    assert all(e["admin_name"] == "Asha Admin" and e["recorded_at"] for e in ev)


def test_bulk_select_all(admin):
    iid = mk_import([Q1, Q2, Q3])
    b = bulk(iid).json()
    assert b["recorded"] == 3 and b["list_name"]
    assert len(ledger()) == 3


def test_bulk_never_overrides_stop(admin):
    iid = mk_import([Q1, Q2])
    stop(Q1)
    before = D[C.CONTACTS].find_one({"_id": Q1})
    b = bulk(iid).json()
    assert (b["recorded"], b["skipped"]) == (1, 1) and b["skipped_reasons"] == {"opted_out": 1}
    after = D[C.CONTACTS].find_one({"_id": Q1})
    assert after == before and C.consent_status(Q1) == "opted_out"
    assert all(e["phone"] != Q1 for e in ledger())


def test_bulk_leaves_existing_consent_untouched_and_adds_no_duplicate(admin):
    iid = mk_import([Q1, Q2])
    start(Q1)
    before = D[C.CONTACTS].find_one({"_id": Q1})
    ev_before = D[C.EVENTS].count_documents({"phone": Q1})
    b = bulk(iid).json()
    assert (b["recorded"], b["already_opted_in"]) == (1, 1)
    assert D[C.CONTACTS].find_one({"_id": Q1}) == before
    assert D[C.EVENTS].count_documents({"phone": Q1}) == ev_before
    again = bulk(iid).json()                                              # same request twice: nothing new
    assert (again["recorded"], again["already_opted_in"]) == (0, 2)
    assert len(ledger()) == 1


@pytest.mark.parametrize("over", [{"source": "carrier_pigeon"}, {"source": None}, {"evidence_ref": "abc"}, {"evidence_ref": ""},
                                  {"consented_at": "not a date"}, {"consented_at": (datetime.utcnow() + timedelta(days=3)).isoformat()},
                                  {"attested": False}, {"attested": "yes"}, {"attested": None}])
def test_invalid_evidence_refuses_everything(admin, over):
    iid = mk_import([Q1, Q2])
    assert bulk(iid, **over).status_code == 400
    assert D[C.CONTACTS].count_documents({}) == 0 and ledger() == []


def test_bulk_selection_validation(admin):
    iid = mk_import([Q1])
    assert bulk(iid, refs=[]).status_code == 400
    assert bulk(iid, refs=[5]).status_code == 400
    assert bulk(iid, refs=["0"]).status_code == 400
    assert bulk(iid, refs=[True]).status_code == 400
    assert bulk("64b000000000000000000000", refs=[0]).status_code == 404
    assert D[C.CONTACTS].count_documents({}) == 0


def test_bulk_needs_approve_permission(admin):
    iid = mk_import([Q1])
    make_user("editor", grant("view", "add", "edit", "delete"))
    assert bulk(iid, token="editor").status_code == 403
    assert D[C.CONTACTS].count_documents({}) == 0


def test_bulk_is_audited_with_admin_and_counts_but_no_full_numbers(admin):
    iid = mk_import([Q1, Q2])
    bulk(iid)
    entries = audit_log("consent.admin_bulk_record")
    assert [e["outcome"] for e in entries] == ["attempt", "completed"]
    done = entries[-1]
    assert done["admin"]["name"] == "Asha Admin" and done["at"] and done["details"]["recorded"] == 2
    assert done["details"]["import_id"] == iid
    assert len(audit_log("consent.admin_record")) == 2
    assert Q1 not in str(audit_log()) and Q2 not in str(audit_log())


def test_bulk_refused_if_audit_is_down(admin, _env):
    from test_wa_webhook_consent import _BrokenDb
    import services.wa_campaign_audit as AUD
    iid = mk_import([Q1])
    _env["mp"].setattr(AUD, "db", _BrokenDb(D, {AUD.AUDIT: {"insert_one"}}))
    assert bulk(iid).status_code == 503
    assert D[C.CONTACTS].count_documents({}) == 0


def test_a_failing_contact_is_reported_not_hidden(admin, _env):
    iid = mk_import([Q1, Q2])
    real = C.record_admin_consent

    def flaky(phone, *a, **k):
        if phone == Q2:
            raise RuntimeError("db down")
        return real(phone, *a, **k)
    _env["mp"].setattr(C, "record_admin_consent", flaky)
    b = bulk(iid).json()
    assert (b["recorded"], b["failed"]) == (1, 1)
    assert C.consent_status(Q2) == "unknown"


def test_single_consent_recording_still_works(admin):
    r = client.post(ROOT + "/consent", headers=H("adm"), json={"phone": Q1, "source": "signup_form", "evidence_ref": "FORM-77777",
                                                                 "consented_at": WHEN, "attested": True})
    assert r.status_code == 200 and r.json()["result"] == "recorded"
    stop(Q2)
    r = client.post(ROOT + "/consent", headers=H("adm"), json={"phone": Q2, "source": "signup_form", "evidence_ref": "FORM-77777",
                                                                 "consented_at": WHEN, "attested": True})
    assert r.status_code == 409


# ═════════════════════ Enhancement 3: delete campaigns ═════════════════════

def delete(cid, token="adm"):
    return client.delete("%s/%s" % (BASE, cid), headers=H(token))


def test_delete_draft_and_ready(admin):
    d = mk()
    assert delete(d["id"]).status_code == 200 and D[M.CAMPAIGNS].count_documents({}) == 0
    cid, _ = ready_campaign()
    assert D[M.RECIPIENTS].count_documents({"campaign_id": cid}) > 0
    assert delete(cid).status_code == 200
    assert D[M.CAMPAIGNS].count_documents({}) == 0 and D[M.RECIPIENTS].count_documents({}) == 0


def test_delete_cancelled(admin):
    cid, _ = ready_campaign()
    assert act(cid, "cancel").status_code == 200
    assert delete(cid).status_code == 200 and D[M.CAMPAIGNS].count_documents({}) == 0


def finished_campaign(env):
    cid, _ = scheduled(env)
    for _ in range(10):
        tick()
    assert camp(cid)["status"] == "completed", camp(cid)["status"]
    return cid


def test_delete_completed_keeps_shared_data_and_audit(admin, _env, sender):
    iid = mk_import([P1, P2])
    cid = finished_campaign(_env)
    assert D[M.RECIPIENTS].count_documents({"campaign_id": cid}) > 0
    D[M.TEST_SENDS].insert_one({"campaign_id": cid, "status": "sent"})
    D[M.TEST_LOCKS].insert_one({"_id": "lock1", "campaign_id": cid})
    other = mk(name="Another campaign")
    D[M.RECIPIENTS].insert_one({"campaign_id": other["id"], "phone": P1, "state": "snapshot"})
    tpl_count, imp_count = D[T_COLL()].count_documents({}), D[AU.IMPORTS].count_documents({})
    contacts, events = list(D[C.CONTACTS].find({})), D[C.EVENTS].count_documents({})
    r = delete(cid)
    assert r.status_code == 200 and r.json()["removed"]["recipients"] > 0
    assert D[M.CAMPAIGNS].find_one({"_id": M.ObjectId(cid)}) is None
    assert D[M.RECIPIENTS].count_documents({"campaign_id": cid}) == 0
    assert D[M.TEST_SENDS].count_documents({"campaign_id": cid}) == 0 and D[M.TEST_LOCKS].count_documents({"campaign_id": cid}) == 0
    assert D[M.RECIPIENTS].count_documents({"campaign_id": other["id"]}) == 1          # other campaigns untouched
    assert D[T_COLL()].count_documents({}) == tpl_count and D[AU.IMPORTS].count_documents({}) == imp_count
    assert list(D[C.CONTACTS].find({})) == contacts and D[C.EVENTS].count_documents({}) == events
    entries = audit_log("campaign.delete")
    assert [e["outcome"] for e in entries] == ["attempt", "deleted"]
    last = entries[-1]
    assert last["campaign_id"] == cid and last["details"]["name"] and last["admin"]["name"] == "Asha Admin" and last["at"]
    assert last["details"]["status"] == "completed"
    assert D[M.CAMPAIGNS].count_documents({}) == 1 and iid


def T_COLL():
    import services.wa_templates as T
    return T.TEMPLATES


def test_scheduled_running_and_paused_campaigns_cannot_be_deleted(admin, _env, sender):
    cid, _ = scheduled(_env)
    assert camp(cid)["status"] == "scheduled"
    r = delete(cid)
    assert r.status_code == 409 and D[M.CAMPAIGNS].count_documents({}) == 1
    assert D[M.RECIPIENTS].count_documents({"campaign_id": cid}) > 0
    D[M.CAMPAIGNS].update_one({"_id": M.ObjectId(cid)}, {"$set": {"status": "running"}})
    assert delete(cid).status_code == 409
    D[M.CAMPAIGNS].update_one({"_id": M.ObjectId(cid)}, {"$set": {"status": "paused"}})
    assert delete(cid).status_code == 409
    assert D[M.CAMPAIGNS].count_documents({}) == 1


def test_scheduled_can_be_deleted_after_cancelling_and_worker_never_sends(admin, _env, sender):
    cid, _ = scheduled(_env)
    assert act(cid, "cancel").status_code == 200
    assert delete(cid).status_code == 200
    for _ in range(5):
        tick()
    assert sender.calls == [] and D[M.RECIPIENTS].count_documents({}) == 0


def test_worker_ignores_a_deleted_campaign_even_with_orphan_records(admin, _env, sender):
    cid, _ = scheduled(_env)
    act(cid, "cancel")
    delete(cid)
    D[M.RECIPIENTS].insert_one({"campaign_id": cid, "phone": P1, "state": "queued", "next_attempt_at": datetime.utcnow(),
                                "send_started": False})                   # a stray record that somehow survived
    for _ in range(5):
        tick()
    assert sender.calls == []


def test_a_message_in_flight_blocks_deleting_a_finished_campaign(admin, _env, sender):
    cid = finished_campaign(_env)
    D[M.RECIPIENTS].update_one({"campaign_id": cid}, {"$set": {"state": "sending"}})
    assert delete(cid).status_code == 409 and D[M.CAMPAIGNS].count_documents({}) == 1


def test_delete_is_authorised_on_the_server(admin):
    c = mk()
    make_user("noperm", grant("view", "add", "edit", "approve"))
    assert delete(c["id"], token="noperm").status_code == 403
    assert client.delete("%s/%s" % (BASE, c["id"])).status_code in (401, 403)
    assert delete("64b000000000000000000000").status_code == 404
    assert D[M.CAMPAIGNS].count_documents({}) == 1


def test_delete_is_refused_if_the_audit_cannot_be_written(admin, _env):
    from test_wa_webhook_consent import _BrokenDb
    import services.wa_campaign_audit as AUD
    c = mk()
    _env["mp"].setattr(AUD, "db", _BrokenDb(D, {AUD.AUDIT: {"insert_one"}}))
    assert delete(c["id"]).status_code == 503 and D[M.CAMPAIGNS].count_documents({}) == 1


def test_delete_race_only_one_wins(admin):
    c = mk()
    doc = M.get(c["id"])
    M.delete(doc)
    with pytest.raises(M.CampaignError):
        M.delete(doc)                                                      # the second (stale) delete finds nothing
