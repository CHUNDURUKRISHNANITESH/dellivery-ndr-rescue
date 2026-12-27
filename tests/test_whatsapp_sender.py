from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
from cryptography.fernet import Fernet

from app import outbound, whatsapp_sender
from app.agent import dispatch_queued, start_conversation, upsert_shipment_from_ndr
from app.db import EncryptedContact, TimelineEvent, WhatsAppDelivery
from app.sla import SlaRecord


def _make_ndr(awb: str, phone: str = "9876543210") -> dict:
    return {
        "ndr_id": f"NDR_{awb}",
        "awb": awb,
        "brand": "Wakefit",
        "reason_code": "CUSTOMER_NOT_REACHABLE",
        "courier_remark": "Phone switched off",
        "attempt_no": 1,
        "payment_mode": "COD",
        "cod_amount": 799,
        "customer": {"name": "Test Customer", "phone": phone, "preferred_language": "en"},
        "address": {"line1": "24 MG Road", "city": "Bengaluru", "pincode": "560001"},
        "items": [{"sku": "SKU1", "name": "Earbuds", "qty": 1}],
    }


def _configure(monkeypatch, *, dry_run: bool = False, token: str = "tok_test", phone_id: str = "123456789", allowlist: str = ""):
    key = Fernet.generate_key().decode("ascii")
    settings = SimpleNamespace(
        PHONE_HASH_SALT="test-salt",
        WHATSAPP_PHONE_ENCRYPTION_KEY=key,
        WHATSAPP_ACCESS_TOKEN=token,
        WHATSAPP_PHONE_NUMBER_ID=phone_id,
        DRY_RUN=dry_run,
        LIVE_ALLOWLIST=allowlist,
        QUIET_HOURS_START=21,
        QUIET_HOURS_END=9,
        MESSAGES_PER_MINUTE=100,
        BRAND_MESSAGES_PER_MINUTE=40,
        BRAND_QUOTAS={},
        MAX_ACTIVE_CONVERSATIONS=2000,
        SLA_MINUTES=30,
    )
    monkeypatch.setattr(outbound, "get_settings", lambda: settings)
    monkeypatch.setattr(whatsapp_sender, "get_settings", lambda: settings)
    monkeypatch.setattr(outbound, "in_quiet_hours", lambda *args, **kwargs: False)
    monkeypatch.setattr(whatsapp_sender, "in_quiet_hours", lambda *args, **kwargs: False)
    return settings


def _queue_live_opening(db, awb: str, phone: str = "9876543210"):
    ship = upsert_shipment_from_ndr(db, _make_ndr(awb, phone), raw_source="tms_sync")
    conv, _ = start_conversation(db, ship, is_eval=False)
    assert dispatch_queued(db) == 1
    delivery = db.query(WhatsAppDelivery).filter_by(conversation_id=conv.id).one()
    return ship, conv, delivery


def test_noop_when_dry_run_or_missing_credentials(isolated_db, monkeypatch):
    _configure(monkeypatch, dry_run=False)
    _, _, delivery = _queue_live_opening(isolated_db, "DLVWA_NOOP1")

    calls = []
    client = httpx.Client(transport=httpx.MockTransport(lambda req: calls.append(req) or httpx.Response(200)))

    # DRY_RUN=True blocks send
    _configure(monkeypatch, dry_run=True)
    res_dry = whatsapp_sender.send_pending_whatsapp_deliveries(isolated_db, http_client=client)
    assert res_dry == {"sent": 0, "failed": 0, "unknown": 0, "suppressed": 0, "skipped": 0}
    assert calls == []

    # Missing Meta credentials blocks send
    _configure(monkeypatch, dry_run=False, token="", phone_id="")
    res_nocreds = whatsapp_sender.send_pending_whatsapp_deliveries(isolated_db, http_client=client)
    assert res_nocreds == {"sent": 0, "failed": 0, "unknown": 0, "suppressed": 0, "skipped": 0}
    assert calls == []

    isolated_db.refresh(delivery)
    assert delivery.status == "queued"
    client.close()


def test_sends_queued_opening_via_meta_and_marks_sent_and_sla(isolated_db, monkeypatch):
    _configure(monkeypatch, dry_run=False)
    ship, conv, delivery = _queue_live_opening(isolated_db, "DLVWA_SENT1", "9876543210")

    captured = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"messaging_product": "whatsapp", "messages": [{"id": "wamid.test.001"}]})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        res1 = whatsapp_sender.send_pending_whatsapp_deliveries(isolated_db, http_client=client)
        res2 = whatsapp_sender.send_pending_whatsapp_deliveries(isolated_db, http_client=client)

    assert res1["sent"] == 1
    assert res2["sent"] == 0
    assert len(captured) == 1

    req = captured[0]
    assert str(req.url) == "https://graph.facebook.com/v21.0/123456789/messages"
    assert req.headers["Authorization"] == "Bearer tok_test"
    body = json.loads(req.content.decode())
    assert body["messaging_product"] == "whatsapp"
    assert body["to"] == "919876543210"
    assert body["type"] == "text"
    assert ship.awb in body["text"]["body"]

    isolated_db.refresh(delivery)
    isolated_db.refresh(conv)
    assert delivery.status == "sent"
    assert delivery.provider_message_id == "wamid.test.001"
    assert conv.state == "awaiting_customer"
    assert isolated_db.get(SlaRecord, conv.id).met is not None
    assert (
        isolated_db.query(TimelineEvent)
        .filter_by(conversation_id=conv.id, event_type="OUTBOUND_OPENING_SENT")
        .count()
        == 1
    )


def test_timeout_and_5xx_mark_unknown_and_never_auto_retry(isolated_db, monkeypatch):
    _configure(monkeypatch, dry_run=False)
    _, _, d_timeout = _queue_live_opening(isolated_db, "DLVWA_TO1", "9876543211")
    _, _, d_502 = _queue_live_opening(isolated_db, "DLVWA_502", "9876543212")

    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ReadTimeout("timeout", request=request)
        return httpx.Response(502, json={"error": {"message": "bad gateway"}})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        res1 = whatsapp_sender.send_pending_whatsapp_deliveries(isolated_db, http_client=client)
        res2 = whatsapp_sender.send_pending_whatsapp_deliveries(isolated_db, http_client=client)

    assert res1["unknown"] == 2
    assert res2 == {"sent": 0, "failed": 0, "unknown": 0, "suppressed": 0, "skipped": 0}
    assert calls == 2

    isolated_db.refresh(d_timeout)
    isolated_db.refresh(d_502)
    assert d_timeout.status == "unknown" and d_timeout.error_code == "timeout"
    assert d_502.status == "unknown" and d_502.error_code == "meta_502"


def test_4xx_marks_failed_with_meta_error_code(isolated_db, monkeypatch):
    _configure(monkeypatch, dry_run=False)
    _, conv, delivery = _queue_live_opening(isolated_db, "DLVWA_4XX", "9876543213")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": {"code": 131030, "message": "Recipient not allowed"}})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        res = whatsapp_sender.send_pending_whatsapp_deliveries(isolated_db, http_client=client)

    assert res["failed"] == 1
    isolated_db.refresh(delivery)
    assert delivery.status == "failed"
    assert delivery.error_code == "meta_131030"
    assert (
        isolated_db.query(TimelineEvent)
        .filter_by(conversation_id=conv.id, event_type="WHATSAPP_DELIVERY_FAILED")
        .count()
        == 1
    )


def test_opt_out_before_send_cancels_delivery_without_http_call(isolated_db, monkeypatch):
    _configure(monkeypatch, dry_run=False)
    ship_a, conv, delivery = _queue_live_opening(isolated_db, "DLVWA_OPTA", "9876543214")
    ship_b = upsert_shipment_from_ndr(isolated_db, _make_ndr("DLVWA_OPTB", "9876543214"), raw_source="tms_sync")
    ship_b.opted_out = True
    outbound.stop_contact(isolated_db, ship_b.awb)
    isolated_db.commit()

    calls = []
    with httpx.Client(transport=httpx.MockTransport(lambda req: calls.append(req) or httpx.Response(200))) as client:
        res = whatsapp_sender.send_pending_whatsapp_deliveries(isolated_db, http_client=client)

    assert res["suppressed"] == 1
    assert calls == []
    isolated_db.refresh(delivery)
    isolated_db.refresh(conv)
    assert delivery.status == "failed" and delivery.error_code == "opted_out"
    assert conv.state == "opted_out" and conv.opted_out is True
    assert (
        isolated_db.query(TimelineEvent)
        .filter_by(conversation_id=conv.id, event_type="SUPPRESSED_OPT_OUT")
        .count()
        == 1
    )


def test_corrupt_encrypted_phone_fails_closed_without_http_call(isolated_db, monkeypatch):
    _configure(monkeypatch, dry_run=False)
    ship, conv, delivery = _queue_live_opening(isolated_db, "DLVWA_BADENC", "9876543215")
    enc = isolated_db.get(EncryptedContact, ship.awb)
    enc.encrypted_phone = "not-valid-fernet"
    isolated_db.commit()

    calls = []
    with httpx.Client(transport=httpx.MockTransport(lambda req: calls.append(req) or httpx.Response(200))) as client:
        res = whatsapp_sender.send_pending_whatsapp_deliveries(isolated_db, http_client=client)

    assert res["failed"] == 1
    assert calls == []
    isolated_db.refresh(delivery)
    assert delivery.status == "failed"
    assert delivery.error_code == "contact_decryption_failed"


def test_respects_allowlist_and_quiet_hours(isolated_db, monkeypatch):
    _configure(monkeypatch, dry_run=False)
    _, _, delivery = _queue_live_opening(isolated_db, "DLVWA_GATE", "9876543216")

    calls = []
    with httpx.Client(transport=httpx.MockTransport(lambda req: calls.append(req) or httpx.Response(200))) as client:
        # Not allowlisted
        _configure(monkeypatch, dry_run=False, allowlist="OTHER_AWB")
        res1 = whatsapp_sender.send_pending_whatsapp_deliveries(isolated_db, http_client=client)
        assert res1["skipped"] == 1

        # Quiet hours
        _configure(monkeypatch, dry_run=False, allowlist="")
        monkeypatch.setattr(whatsapp_sender, "in_quiet_hours", lambda *args, **kwargs: True)
        res2 = whatsapp_sender.send_pending_whatsapp_deliveries(isolated_db, http_client=client)
        assert res2["skipped"] == 1

    assert calls == []
    isolated_db.refresh(delivery)
    assert delivery.status == "queued"


def test_sends_approved_template_for_opening_and_reminder(isolated_db, monkeypatch):
    settings = _configure(monkeypatch, dry_run=False)
    settings.WHATSAPP_OPENING_TEMPLATE_NAME = "ndr_opening_v1"
    settings.WHATSAPP_REMINDER_TEMPLATE_NAME = "ndr_reminder_v1"
    settings.WHATSAPP_TEMPLATE_LANGUAGE = "en_US"

    _, conv, delivery = _queue_live_opening(isolated_db, "DLVWA_TPL1", "9876543217")
    captured = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode()))
        return httpx.Response(200, json={"messages": [{"id": "wamid.tpl.001"}]})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        res = whatsapp_sender.send_pending_whatsapp_deliveries(isolated_db, http_client=client)

    assert res["sent"] == 1
    assert len(captured) == 1
    body = captured[0]
    assert body["type"] == "template"
    assert body["template"]["name"] == "ndr_opening_v1"
    assert body["template"]["language"] == {"code": "en_US"}
    param_text = body["template"]["components"][0]["parameters"][0]["text"]
    assert "\n" not in param_text
    assert "DLVWA_TPL1" in param_text

    # In-session reply (non-opening/non-reminder) still uses type="text"
    from app.agent import _add_message
    from app.db import Shipment

    ship = isolated_db.get(Shipment, "DLVWA_TPL1")
    reply_msg = _add_message(
        isolated_db, conv, ship, "assistant", "Got it! Please confirm tomorrow morning.", intent="reattempt"
    )
    outbound.queue_whatsapp_message(isolated_db, conv, reply_msg)
    isolated_db.commit()

    def handler2(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode()))
        return httpx.Response(200, json={"messages": [{"id": "wamid.txt.002"}]})

    with httpx.Client(transport=httpx.MockTransport(handler2)) as client:
        res2 = whatsapp_sender.send_pending_whatsapp_deliveries(isolated_db, http_client=client)

    assert res2["sent"] == 1
    assert captured[1]["type"] == "text"
