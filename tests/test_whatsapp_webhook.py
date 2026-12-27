from __future__ import annotations

import hashlib
import hmac
import json

from fastapi.testclient import TestClient

from app import outbound
from app.agent import dispatch_queued, start_conversation, upsert_shipment_from_ndr
from app.config import get_settings
from app.db import Conversation, TimelineEvent, WhatsAppDelivery
from app.main import app


def _sign(raw: bytes, secret: str) -> str:
    digest = hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _make_ndr(awb: str, phone: str = "9876543299") -> dict:
    return {
        "ndr_id": f"NDR_{awb}",
        "awb": awb,
        "brand": "Wakefit",
        "reason_code": "CUSTOMER_NOT_REACHABLE",
        "courier_remark": "Phone switched off",
        "attempt_no": 1,
        "payment_mode": "COD",
        "cod_amount": 799,
        "customer": {"name": "Webhook Customer", "phone": phone, "preferred_language": "en"},
        "address": {"line1": "24 MG Road", "city": "Bengaluru", "pincode": "560001"},
        "items": [{"sku": "SKU1", "name": "Earbuds", "qty": 1}],
    }


def _meta_payload(*, messages=None, statuses=None) -> dict:
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messages": messages or [],
                            "statuses": statuses or [],
                        },
                    }
                ]
            }
        ],
    }


def test_whatsapp_webhook_verify_handshake(isolated_db):
    settings = get_settings()
    orig = settings.WHATSAPP_VERIFY_TOKEN
    try:
        settings.WHATSAPP_VERIFY_TOKEN = ""
        with TestClient(app) as tc:
            assert tc.get("/api/webhooks/whatsapp").status_code == 503

        settings.WHATSAPP_VERIFY_TOKEN = "verify_secret_abc"
        with TestClient(app) as tc:
            bad = tc.get(
                "/api/webhooks/whatsapp",
                params={"hub.mode": "subscribe", "hub.verify_token": "wrong", "hub.challenge": "12345"},
            )
            assert bad.status_code == 403

            good = tc.get(
                "/api/webhooks/whatsapp",
                params={
                    "hub.mode": "subscribe",
                    "hub.verify_token": "verify_secret_abc",
                    "hub.challenge": "challenge_999",
                },
            )
            assert good.status_code == 200
            assert good.text == "challenge_999"
    finally:
        settings.WHATSAPP_VERIFY_TOKEN = orig


def test_whatsapp_webhook_enforces_signature_and_secret(isolated_db):
    settings = get_settings()
    orig_secret = settings.WHATSAPP_APP_SECRET
    orig_pw = settings.OPS_PASSWORD
    try:
        settings.OPS_PASSWORD = "console_password"
        settings.WHATSAPP_APP_SECRET = ""
        with TestClient(app) as tc:
            assert tc.post("/api/webhooks/whatsapp", json={}).status_code == 503

        settings.WHATSAPP_APP_SECRET = "meta_app_secret"
        with TestClient(app) as tc:
            # Missing or bad signature -> 401 (not blocked by OPS_PASSWORD)
            assert tc.post("/api/webhooks/whatsapp", json={}).status_code == 401
            bad_sig = tc.post(
                "/api/webhooks/whatsapp",
                content=b"{}",
                headers={"X-Hub-Signature-256": "sha256=deadbeef"},
            )
            assert bad_sig.status_code == 401

            # Invalid JSON with valid signature -> 400
            raw_bad = b"not-json"
            assert (
                tc.post(
                    "/api/webhooks/whatsapp",
                    content=raw_bad,
                    headers={"X-Hub-Signature-256": _sign(raw_bad, "meta_app_secret")},
                ).status_code
                == 400
            )
    finally:
        settings.WHATSAPP_APP_SECRET = orig_secret
        settings.OPS_PASSWORD = orig_pw


def test_whatsapp_webhook_status_progression_and_inbound_reply(isolated_db, monkeypatch):
    settings = get_settings()
    orig_secret = settings.WHATSAPP_APP_SECRET
    orig_dry = settings.DRY_RUN
    orig_tms = settings.TMS_API_KEY
    try:
        settings.WHATSAPP_APP_SECRET = "meta_app_secret"
        settings.DRY_RUN = False
        settings.TMS_API_KEY = ""
        monkeypatch.setattr(outbound, "in_quiet_hours", lambda *args, **kwargs: False)

        ship = upsert_shipment_from_ndr(isolated_db, _make_ndr("DLVWH_META1", "9876543299"), raw_source="tms_sync")
        conv, _ = start_conversation(isolated_db, ship, is_eval=False)
        assert dispatch_queued(isolated_db) == 1
        delivery = isolated_db.query(WhatsAppDelivery).filter_by(conversation_id=conv.id).one()
        delivery.status = "sent"
        delivery.provider_message_id = "wamid.out.1"
        conv.state = "awaiting_customer"
        isolated_db.commit()

        with TestClient(app) as tc:
            # 1. Status updates: delivered -> read -> out-of-order delivered (ignored) -> duplicate read
            st_payload = _meta_payload(
                statuses=[
                    {"id": "wamid.out.1", "status": "delivered"},
                    {"id": "wamid.out.1", "status": "read"},
                    {"id": "wamid.out.1", "status": "delivered"},
                    {"id": "wamid.out.1", "status": "read"},
                ]
            )
            raw_st = json.dumps(st_payload).encode("utf-8")
            r_st = tc.post(
                "/api/webhooks/whatsapp",
                content=raw_st,
                headers={"X-Hub-Signature-256": _sign(raw_st, "meta_app_secret")},
            )
            assert r_st.status_code == 200
            body_st = r_st.json()
            assert body_st["statuses_updated"] == 2
            assert body_st["statuses_ignored"] == 1
            assert body_st["statuses_duplicate"] == 1

            isolated_db.refresh(delivery)
            assert delivery.status == "read"

            # 2. Inbound customer reply -> processed, reply queued, duplicate ignored
            msg_payload = _meta_payload(
                messages=[
                    {
                        "id": "wamid.in.1",
                        "from": "919876543299",
                        "type": "text",
                        "text": {"body": "Tomorrow morning please"},
                    }
                ]
            )
            raw_msg = json.dumps(msg_payload).encode("utf-8")
            r1 = tc.post(
                "/api/webhooks/whatsapp",
                content=raw_msg,
                headers={"X-Hub-Signature-256": _sign(raw_msg, "meta_app_secret")},
            )
            assert r1.status_code == 200
            assert r1.json()["messages_processed"] == 1

            r2 = tc.post(
                "/api/webhooks/whatsapp",
                content=raw_msg,
                headers={"X-Hub-Signature-256": _sign(raw_msg, "meta_app_secret")},
            )
            assert r2.status_code == 200
            assert r2.json()["messages_duplicate"] == 1

            # Verify outbound reply was queued in whatsapp_deliveries
            outbound_rows = (
                isolated_db.query(WhatsAppDelivery)
                .filter_by(conversation_id=conv.id, direction="outbound")
                .all()
            )
            assert len(outbound_rows) == 2
            assert outbound_rows[1].status == "queued"

            # Verify inbound record linked to customer message
            inbound_row = (
                isolated_db.query(WhatsAppDelivery)
                .filter_by(provider_event_id="wamid.in.1", direction="inbound")
                .one()
            )
            assert inbound_row.message_id is not None

            # 3. Inbound STOP opts out the conversation and contact
            stop_payload = _meta_payload(
                messages=[
                    {
                        "id": "wamid.in.stop",
                        "from": "919876543299",
                        "type": "text",
                        "text": {"body": "STOP"},
                    }
                ]
            )
            raw_stop = json.dumps(stop_payload).encode("utf-8")
            r_stop = tc.post(
                "/api/webhooks/whatsapp",
                content=raw_stop,
                headers={"X-Hub-Signature-256": _sign(raw_stop, "meta_app_secret")},
            )
            assert r_stop.status_code == 200
            assert r_stop.json()["messages_processed"] == 1

            isolated_db.refresh(conv)
            assert conv.opted_out is True
            assert conv.state == "opted_out"
            assert isolated_db.get(outbound.Contact, ship.awb).opted_out is True
            assert (
                isolated_db.query(TimelineEvent)
                .filter_by(conversation_id=conv.id, event_type="WHATSAPP_STATUS_READ")
                .count()
                == 1
            )
    finally:
        settings.WHATSAPP_APP_SECRET = orig_secret
        settings.DRY_RUN = orig_dry
        settings.TMS_API_KEY = orig_tms
