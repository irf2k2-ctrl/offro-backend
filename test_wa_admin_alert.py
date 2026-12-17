"""Incoming WhatsApp message -> ONE FCM push to the designated admin phone (WA_ADMIN_NOTIFY_PHONES). Push only: no WhatsApp message is ever sent
by the alert. No network: FCM and the Graph API are faked.
Run:  python -m pytest test_wa_admin_alert.py -q -W ignore"""
import logging

import mongomock
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import routers.webhook as W
import routers.wa_chat as WC
import services.wa_admin_alert as A
import services.wa_consent as C
import services.fcm_push as F

ADMIN_PHONE = "919000000001"
SENDER = "919876543210"
_DB = mongomock.MongoClient()["wa_admin_alert_test"]


def payload(text="Hello, I need more information about your store.", msg_id="wamid.IN1", sender=SENDER, name="Asha Rao", mtype="text"):
    msg = {"from": sender, "id": msg_id, "type": mtype, "timestamp": "1762843200"}
    if mtype == "text":
        msg["text"] = {"body": text}
    return {"object": "whatsapp_business_account", "entry": [{"id": "WABA", "changes": [{"field": "messages", "value": {
        "messaging_product": "whatsapp", "metadata": {"phone_number_id": "PNID", "display_phone_number": "1"},
        "contacts": [{"wa_id": sender, "profile": {"name": name}}], "messages": [msg]}}]}]}


@pytest.fixture(autouse=True)
def env(monkeypatch):
    for n in _DB.list_collection_names():
        _DB.drop_collection(n)
    monkeypatch.setattr(C, "db", _DB)
    monkeypatch.setattr(WC, "db", _DB)
    monkeypatch.setattr(A, "db", _DB)
    monkeypatch.setenv("WA_ADMIN_NOTIFY_PHONES", ADMIN_PHONE)
    monkeypatch.setenv("WA_ADMIN_NOTIFY_ENABLED", "true")
    monkeypatch.delenv("WHATSAPP_WEBHOOK_SIGNATURE_MODE", raising=False)
    monkeypatch.delenv("WHATSAPP_APP_SECRET", raising=False)
    monkeypatch.setattr(W, "_MESSAGE_HANDLERS", [A.on_incoming_message])     # the real handler, nothing else
    monkeypatch.setattr(W, "_STATUS_HANDLERS", [])
    _DB.accounts.insert_one({"phone": ADMIN_PHONE, "fcm_token": "ADMIN-TOKEN"})
    _DB.accounts.insert_one({"phone": "919111111111", "fcm_token": "OTHER-USER-TOKEN"})     # an ordinary user: must never be pushed


@pytest.fixture
def out(monkeypatch):
    """Faked FCM + faked Graph API; records everything that would leave the server."""
    rec = {"push": [], "wa": []}
    monkeypatch.setattr(F, "configured", lambda: True)

    def push(token, title, body, data=None, collapse_key=None):
        rec["push"].append({"token": token, "title": title, "body": body, "data": data or {}, "collapse": collapse_key})
        return {"ok": True, "error_class": "", "permanent": False}
    monkeypatch.setattr(F, "send_to_token", push)

    def wa(phone, message):
        rec["wa"].append((phone, message))
        return {"ok": True, "outcome": "sent", "message_id": "wamid.OUT"}
    monkeypatch.setattr(W, "send_whatsapp_message_checked", wa)
    return rec


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(W.router)
    return TestClient(app)


def post(client, **kw):
    return client.post(_PATH, json=payload(**kw))


_PATH = next(r.path for r in W.router.routes if "POST" in getattr(r, "methods", set()))


def test_incoming_message_pushes_once_to_the_designated_admin_only(client, out):
    assert post(client).status_code == 200
    assert len(out["push"]) == 1
    p = out["push"][0]
    assert p["token"] == "ADMIN-TOKEN"                                   # not the ordinary user's token
    assert p["title"] == "New WhatsApp Message"
    assert p["body"] == "New message from Asha Rao\nHello, I need more information about your store."
    assert p["data"]["type"] == "wa_message" and p["data"]["screen"] == "notifications" and p["data"]["received_at"] == "1762843200"
    assert p["collapse"].startswith("wa_m_")
    d = _DB[A.COLLECTION].find_one({})
    assert set(d) == {"_id", "fp", "created_at"} and d["fp"] == A._fingerprint("wamid.IN1")      # only a hash + time: no text, name, phone, status


def test_meta_retry_of_the_same_message_never_creates_a_second_notification(client, out):
    for _ in range(3):
        assert post(client).status_code == 200
    assert len(out["push"]) == 1
    # even a direct second call (a different worker / a restart) is stopped by the unique message-id ledger
    assert A.on_incoming_message(sender=SENDER, name="Asha", msg_type="text", text="x", msg_id="wamid.IN1", timestamp="1") == "duplicate"
    assert len(out["push"]) == 1 and _DB[A.COLLECTION].count_documents({}) == 1
    post(client, msg_id="wamid.IN2")
    assert len(out["push"]) == 2


def test_the_alert_sends_no_whatsapp_message_at_all(client, out, monkeypatch):
    post(client)
    with_alert = list(out["wa"])
    monkeypatch.setattr(W, "_MESSAGE_HANDLERS", [])
    post(client, msg_id="wamid.IN9")
    assert len(with_alert) == len(out["wa"]) - len(with_alert)           # identical outgoing behaviour with and without the alert
    import ast
    tree = ast.parse(open(A.__file__, encoding="utf-8").read())
    imported = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            imported |= {x.name for x in n.names}
        elif isinstance(n, ast.ImportFrom):
            imported |= {(n.module or "") + "." + x.name for x in n.names}
    assert not [i for i in imported if "whatsapp" in i.lower() or "webhook." in i.lower() and "diag" not in i or "wa_chat" in i], imported
    assert imported <= {"logging", "os", "datetime.datetime", "typing.List", "typing.Optional", "database.db", "routers.users._phone_variants",
                        "services.fcm_push", "services.wa_webhook_diag.msg_ref", "hashlib", "routers.webhook"}, imported
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    assert not [n for n in names if "send_whatsapp" in n or n in ("reply_to_sender", "_auto_reply")], names      # the senders are never referenced


def test_disabled_until_both_the_phone_and_the_explicit_enable_flag_are_set(client, out, monkeypatch):
    monkeypatch.delenv("WA_ADMIN_NOTIFY_ENABLED")                        # phone set, not approved yet
    assert post(client).status_code == 200
    assert out["push"] == [] and _DB[A.COLLECTION].count_documents({}) == 0
    monkeypatch.setenv("WA_ADMIN_NOTIFY_ENABLED", "yes")                 # only the literal "true" activates
    assert A.on_incoming_message(msg_id="m", sender=SENDER) == "disabled"
    monkeypatch.setenv("WA_ADMIN_NOTIFY_ENABLED", "true")
    monkeypatch.delenv("WA_ADMIN_NOTIFY_PHONES")                         # enabled, no phone
    assert A.on_incoming_message(msg_id="m", sender=SENDER) == "disabled"
    assert out["push"] == [] and _DB[A.COLLECTION].count_documents({}) == 0


def test_no_device_or_fcm_off_never_breaks_the_webhook_and_sends_nothing(client, out, monkeypatch):
    _DB.accounts.update_one({"phone": ADMIN_PHONE}, {"$unset": {"fcm_token": ""}})
    assert post(client).status_code == 200
    monkeypatch.setattr(F, "configured", lambda: False)
    assert post(client, msg_id="wamid.IN2").status_code == 200
    assert out["push"] == []


def test_push_failure_is_recorded_and_does_not_ask_meta_to_retry(client, out, monkeypatch):
    monkeypatch.setattr(F, "send_to_token", lambda *a, **k: {"ok": False, "error_class": "UNREGISTERED", "permanent": True})
    r = post(client)
    assert r.status_code == 200
    def boom(*a, **k): raise RuntimeError("fcm down")
    monkeypatch.setattr(F, "send_to_token", boom)
    assert post(client, msg_id="wamid.IN3").status_code == 200           # handler swallows it
    assert A.on_incoming_message(msg_id="wamid.IN4", sender=SENDER, msg_type="text", text="x") == "error"


def test_previews_for_media_unknown_names_and_long_text():
    assert A.preview("image", "") == "[Photo]" and A.preview("audio", "") == "[Voice message]" and A.preview("weird", "") == "[Message]"
    assert A.preview("text", "  a   b\n c ") == "a b c"
    assert A.preview("text", "x" * 300) == "x" * 90 + "..."
    assert A._who("", SENDER) == "+" + SENDER and A._who("Unknown", SENDER) == "+" + SENDER and A._who("Asha", SENDER) == "Asha"


def test_logs_never_contain_the_phone_number_name_or_message_text(client, out, caplog):
    caplog.set_level(logging.DEBUG)
    post(client, text="my secret order number 12345", name="Asha Rao")
    monkeypatch_text = caplog.text
    for secret in (SENDER, "Asha", "secret order", "12345", ADMIN_PHONE, "ADMIN-TOKEN"):
        assert secret not in monkeypatch_text, secret


def test_a_second_admin_phone_gets_its_own_push_but_users_without_a_token_are_skipped(client, out, monkeypatch):
    _DB.users.insert_one({"phone": "919000000002", "fcm_token": "ADMIN2-TOKEN"})
    monkeypatch.setenv("WA_ADMIN_NOTIFY_PHONES", ADMIN_PHONE + ", 919000000002, 919000000003")
    post(client)
    assert sorted(p["token"] for p in out["push"]) == ["ADMIN-TOKEN", "ADMIN2-TOKEN"]


def test_existing_webhook_is_untouched_and_the_handler_is_registered_through_its_extension_point(monkeypatch):
    src = open(W.__file__, encoding="utf-8").read()
    assert "wa_admin_alert" not in src                                      # routers/webhook.py is not modified by this feature
    monkeypatch.setattr(W, "_MESSAGE_HANDLERS", [])
    assert A.register() is True and A.register() is False                   # idempotent
    assert W._MESSAGE_HANDLERS == [A.on_incoming_message]
    server_src = open("server.py", encoding="utf-8").read()
    assert "_wa_admin_alert.register()" in server_src


def test_welcome_reply_and_live_chat_behave_exactly_as_without_the_alert(client, out, monkeypatch):
    post(client)
    with_alert = (list(out["wa"]), _DB.whatsapp_chats.count_documents({}))
    for n in ("whatsapp_chats",):
        _DB.drop_collection(n)
    out["wa"].clear()
    monkeypatch.setattr(W, "_MESSAGE_HANDLERS", [])
    for n in list(_DB.list_collection_names()):
        if n.startswith("wa_") and n != "wa_admin_alerts":
            _DB.drop_collection(n)
    post(client, msg_id="wamid.IN7")
    assert len(out["wa"]) == len(with_alert[0]) == 1 and _DB.whatsapp_chats.count_documents({}) == with_alert[1] == 1
    assert out["wa"][0][1].startswith("Hello Asha Rao! \U0001F44B Welcome to OffrO.")


def test_push_message_shape_shows_in_the_background(client, out):
    m = F.build_message("T", A.TITLE, "b", {"type": "wa_message"}, "wa_x")["message"]
    assert m["notification"] == {"title": "New WhatsApp Message", "body": "b"}          # OS-displayed notification, works with the app closed
    assert m["android"]["priority"] == "high" and m["android"]["notification"]["channel_id"] == "offro_high_importance"
