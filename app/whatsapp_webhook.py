"""Inbound Meta WhatsApp Cloud API webhook verification and event handling."""
from __future__ import annotations

import hashlib
import hmac
import logging
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.agent import process_customer_turn, record_timeline
from app.config import get_settings
from app.db import Conversation, Message, Shipment, WhatsAppDelivery
from app.outbound import Contact, LIVE_SOURCES, queue_whatsapp_message
from app.tms_client import TMSClient

logger = logging.getLogger("dellivery.whatsapp.webhook")

_STATUS_RANK = {
    "queued": 0,
    "sending": 1,
    "unknown": 1,
    "sent": 2,
    "failed": 2,
    "delivered": 3,
    "read": 4,
}


def verify_meta_signature(raw_body: bytes, signature_header: str | None, app_secret: str) -> bool:
    """Verify Meta's X-Hub-Signature-256 HMAC-SHA256 header."""
    if not app_secret or not signature_header or not signature_header.startswith("sha256="):
        return False
    provided = signature_header[len("sha256="):].strip()
    if not provided:
        return False
    expected = hmac.new(app_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(provided, expected)


def _hash_phone(phone: str | None) -> str | None:
    digits = "".join(ch for ch in str(phone or "") if ch.isdigit())[-10:]
    if len(digits) != 10:
        return None
    return hashlib.sha256(f"{get_settings().PHONE_HASH_SALT}:{digits}".encode()).hexdigest()


def _extract_message_text(item: dict[str, Any]) -> str | None:
    msg_type = item.get("type")
    if msg_type == "text":
        body = (item.get("text") or {}).get("body")
        return str(body).strip() if body else None
    if msg_type == "button":
        txt = (item.get("button") or {}).get("text")
        return str(txt).strip() if txt else None
    if msg_type == "interactive":
        inter = item.get("interactive") or {}
        reply = inter.get("button_reply") or inter.get("list_reply") or {}
        title = reply.get("title")
        return str(title).strip() if title else None
    return None


def _handle_status_event(db: Session, item: dict[str, Any], stats: dict[str, int]) -> None:
    provider_msg_id = item.get("id")
    new_status = str(item.get("status") or "").lower()
    if not provider_msg_id or new_status not in ("sent", "delivered", "read", "failed"):
        stats["statuses_ignored"] += 1
        return

    delivery = (
        db.query(WhatsAppDelivery)
        .filter(
            WhatsAppDelivery.provider_message_id == str(provider_msg_id),
            WhatsAppDelivery.direction == "outbound",
        )
        .first()
    )
    if delivery is None:
        stats["statuses_unmatched"] += 1
        return

    cur_status = (delivery.status or "").lower()
    if cur_status == new_status:
        stats["statuses_duplicate"] += 1
        return
    if cur_status in _STATUS_RANK and _STATUS_RANK[new_status] < _STATUS_RANK[cur_status]:
        stats["statuses_ignored"] += 1
        return
    if cur_status == "failed" and new_status == "sent":
        stats["statuses_ignored"] += 1
        return

    delivery.status = new_status
    if new_status == "failed":
        errors = item.get("errors") or []
        code = errors[0].get("code") if errors and isinstance(errors[0], dict) else None
        delivery.error_code = f"meta_{code}"[:64] if code is not None else "meta_delivery_failed"
    else:
        delivery.error_code = None

    conv = db.get(Conversation, delivery.conversation_id)
    if conv is not None:
        record_timeline(
            db,
            conv.awb,
            f"WHATSAPP_STATUS_{new_status.upper()}",
            f"Meta status update: {new_status}" + (f" ({delivery.error_code})" if delivery.error_code else ""),
            conversation_id=conv.id,
            source="whatsapp",
        )
    db.commit()
    stats["statuses_updated"] += 1


def _handle_inbound_message(
    db: Session,
    item: dict[str, Any],
    tms_client: TMSClient | None,
    stats: dict[str, int],
) -> None:
    provider_msg_id = str(item.get("id") or "").strip()
    text = _extract_message_text(item)
    if not provider_msg_id or not text:
        stats["messages_ignored"] += 1
        return

    existing = (
        db.query(WhatsAppDelivery.id)
        .filter(WhatsAppDelivery.provider_event_id == provider_msg_id)
        .first()
    )
    if existing is not None:
        stats["messages_duplicate"] += 1
        return

    phone_hash = _hash_phone(item.get("from"))
    if not phone_hash:
        stats["messages_unmatched"] += 1
        return

    conv = (
        db.query(Conversation)
        .join(Shipment, Shipment.awb == Conversation.awb)
        .join(Contact, Contact.awb == Conversation.awb)
        .filter(
            Contact.phone_hash == phone_hash,
            Conversation.is_eval == False,  # noqa: E712
            Shipment.raw_source.in_(LIVE_SOURCES),
        )
        .order_by(Conversation.updated_at.desc(), Conversation.created_at.desc())
        .first()
    )
    if conv is None:
        stats["messages_unmatched"] += 1
        return

    inbound_delivery = WhatsAppDelivery(
        provider="meta",
        conversation_id=conv.id,
        direction="inbound",
        provider_message_id=provider_msg_id,
        provider_event_id=provider_msg_id,
        status="received",
    )
    try:
        with db.begin_nested():
            db.add(inbound_delivery)
            db.flush()
    except IntegrityError:
        stats["messages_duplicate"] += 1
        return

    prior_last_msg = (
        db.query(Message.id)
        .filter(Message.conversation_id == conv.id)
        .order_by(Message.id.desc())
        .first()
    )
    prior_max_id = prior_last_msg[0] if prior_last_msg else 0

    replies = process_customer_turn(db, conv, text, tms_client=tms_client)

    customer_msg = (
        db.query(Message)
        .filter(
            Message.conversation_id == conv.id,
            Message.role == "customer",
            Message.id > prior_max_id,
        )
        .order_by(Message.id.asc())
        .first()
    )
    if customer_msg is not None:
        inbound_delivery.message_id = customer_msg.id

    for reply_msg in replies:
        queue_whatsapp_message(db, conv, reply_msg)

    db.commit()
    stats["messages_processed"] += 1


def handle_meta_webhook_payload(
    db: Session,
    payload: dict[str, Any],
    *,
    tms_client: TMSClient | None = None,
) -> dict[str, int]:
    """Process a verified Meta WhatsApp webhook payload idempotently."""
    stats = {
        "messages_processed": 0,
        "messages_duplicate": 0,
        "messages_unmatched": 0,
        "messages_ignored": 0,
        "statuses_updated": 0,
        "statuses_duplicate": 0,
        "statuses_unmatched": 0,
        "statuses_ignored": 0,
    }
    if payload.get("object") not in (None, "whatsapp_business_account"):
        return stats

    for entry in payload.get("entry") or []:
        if not isinstance(entry, dict):
            continue
        for change in entry.get("changes") or []:
            if not isinstance(change, dict) or change.get("field") != "messages":
                continue
            value = change.get("value") or {}
            if not isinstance(value, dict):
                continue
            for st in value.get("statuses") or []:
                if isinstance(st, dict):
                    _handle_status_event(db, st, stats)
            for msg in value.get("messages") or []:
                if isinstance(msg, dict):
                    _handle_inbound_message(db, msg, tms_client, stats)
    return stats
