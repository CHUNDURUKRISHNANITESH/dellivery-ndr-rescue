"""Outbound Meta WhatsApp Cloud API delivery worker for queued live messages."""
from __future__ import annotations

import logging
from typing import Any

import httpx
from sqlalchemy.orm import Session

from app import sla
from app.agent import record_timeline
from app.config import get_settings
from app.db import Conversation, Message, Shipment, WhatsAppDelivery
from app.outbound import (
    LIVE_SOURCES,
    get_encrypted_contact_phone,
    in_quiet_hours,
    is_suppressed,
)

logger = logging.getLogger("dellivery.whatsapp")
META_GRAPH_API_VERSION = "v21.0"
META_TIMEOUT_SECONDS = 12.0


def meta_whatsapp_configured() -> bool:
    """Return True when Meta Cloud API credentials are configured."""
    s = get_settings()
    return bool(s.WHATSAPP_ACCESS_TOKEN.strip() and s.WHATSAPP_PHONE_NUMBER_ID.strip())


def _extract_meta_error_code(resp: httpx.Response) -> str:
    try:
        body = resp.json()
        if isinstance(body, dict):
            err = body.get("error")
            if isinstance(err, dict) and err.get("code") is not None:
                return f"meta_{err['code']}"[:64]
    except Exception:
        pass
    return f"meta_{resp.status_code}"[:64]


def _format_meta_recipient(phone_10: str) -> str:
    """Convert a validated 10-digit Indian mobile number to Meta E.164 digits."""
    return f"91{phone_10}"


def _sanitize_template_param(text: str) -> str:
    """Meta template body params cannot contain newlines, tabs, or >4 consecutive spaces."""
    return " ".join((text or "").split())


def _post_meta_message(
    client: httpx.Client,
    *,
    phone_number_id: str,
    access_token: str,
    recipient_phone_10: str,
    body_text: str,
    template_name: str | None = None,
    template_language: str = "en_US",
    api_version: str = META_GRAPH_API_VERSION,
) -> tuple[str, str | None, str | None]:
    """Send one text or approved template message via Meta Cloud API.

    Returns (status, provider_message_id, error_code) where status is one of:
    - "sent": confirmed 2xx with a provider message id
    - "failed": definite 4xx rejection by Meta
    - "unknown": ambiguous outcome (timeout, transport error, 5xx, or missing message id); never auto-retry
    """
    url = f"https://graph.facebook.com/{api_version}/{phone_number_id}/messages"
    if template_name:
        payload: dict[str, Any] = {
            "messaging_product": "whatsapp",
            "to": _format_meta_recipient(recipient_phone_10),
            "type": "template",
            "template": {
                "name": template_name,
                "language": {"code": template_language or "en_US"},
                "components": [
                    {
                        "type": "body",
                        "parameters": [
                            {"type": "text", "text": _sanitize_template_param(body_text)}
                        ],
                    }
                ],
            },
        }
    else:
        payload = {
            "messaging_product": "whatsapp",
            "to": _format_meta_recipient(recipient_phone_10),
            "type": "text",
            "text": {"body": body_text},
        }
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
    }
    try:
        resp = client.post(url, json=payload, headers=headers, timeout=META_TIMEOUT_SECONDS)
    except httpx.TimeoutException:
        return "unknown", None, "timeout"
    except httpx.TransportError:
        return "unknown", None, "transport_error"

    if resp.status_code >= 500:
        return "unknown", None, _extract_meta_error_code(resp)
    if resp.status_code >= 400:
        return "failed", None, _extract_meta_error_code(resp)

    try:
        data = resp.json()
        messages = data.get("messages") if isinstance(data, dict) else None
        provider_id = (
            messages[0].get("id")
            if isinstance(messages, list) and messages and isinstance(messages[0], dict)
            else None
        )
    except Exception:
        return "unknown", None, "invalid_response_json"

    if not provider_id:
        return "unknown", None, "missing_provider_message_id"
    return "sent", str(provider_id), None


def send_pending_whatsapp_deliveries(
    db: Session,
    *,
    http_client: httpx.Client | None = None,
    limit: int = 25,
) -> dict[str, int]:
    """Process queued outbound Meta WhatsApp deliveries once, fail-closed on safety checks."""
    stats = {"sent": 0, "failed": 0, "unknown": 0, "suppressed": 0, "skipped": 0}
    s = get_settings()
    if s.DRY_RUN or not meta_whatsapp_configured():
        return stats

    access_token = s.WHATSAPP_ACCESS_TOKEN.strip()
    phone_number_id = s.WHATSAPP_PHONE_NUMBER_ID.strip()
    allowed = {a.strip() for a in s.LIVE_ALLOWLIST.split(",") if a.strip()}

    queued = (
        db.query(WhatsAppDelivery)
        .filter(
            WhatsAppDelivery.provider == "meta",
            WhatsAppDelivery.direction == "outbound",
            WhatsAppDelivery.status == "queued",
        )
        .order_by(WhatsAppDelivery.id.asc())
        .limit(max(1, limit))
        .all()
    )
    if not queued:
        return stats

    owns_client = http_client is None
    client = http_client or httpx.Client(timeout=META_TIMEOUT_SECONDS)
    try:
        for delivery in queued:
            conv = db.get(Conversation, delivery.conversation_id)
            msg = db.get(Message, delivery.message_id) if delivery.message_id is not None else None
            shipment = db.get(Shipment, conv.awb) if conv is not None else None

            if (
                conv is None
                or msg is None
                or shipment is None
                or conv.is_eval
                or msg.channel != "whatsapp"
                or msg.role not in ("assistant", "human_agent")
                or shipment.raw_source not in LIVE_SOURCES
            ):
                delivery.status = "failed"
                delivery.error_code = "ineligible_message"
                db.commit()
                stats["failed"] += 1
                continue

            if conv.opted_out or conv.state == "opted_out" or is_suppressed(db, conv.awb, phone_level=True):
                delivery.status = "failed"
                delivery.error_code = "opted_out"
                if conv.state != "opted_out" or not conv.opted_out:
                    conv.state = "opted_out"
                    conv.opted_out = True
                    record_timeline(
                        db,
                        conv.awb,
                        "SUPPRESSED_OPT_OUT",
                        "Customer opted out before WhatsApp dispatch; delivery cancelled",
                        conversation_id=conv.id,
                        source="safety",
                    )
                db.commit()
                stats["suppressed"] += 1
                continue

            if conv.human_takeover and msg.role == "assistant":
                stats["skipped"] += 1
                continue

            if msg.intent in ("opening", "reminder"):
                if allowed and conv.awb not in allowed:
                    stats["skipped"] += 1
                    continue
                if in_quiet_hours():
                    stats["skipped"] += 1
                    break

            try:
                phone_10 = get_encrypted_contact_phone(db, conv.awb)
            except RuntimeError:
                delivery.status = "failed"
                delivery.error_code = "contact_decryption_failed"
                record_timeline(
                    db,
                    conv.awb,
                    "WHATSAPP_DELIVERY_FAILED",
                    "Contact phone decryption failed; delivery blocked",
                    conversation_id=conv.id,
                    source="safety",
                )
                db.commit()
                stats["failed"] += 1
                continue

            if not phone_10:
                delivery.status = "failed"
                delivery.error_code = "no_encrypted_contact"
                record_timeline(
                    db,
                    conv.awb,
                    "WHATSAPP_DELIVERY_FAILED",
                    "Encrypted contact phone missing; delivery blocked",
                    conversation_id=conv.id,
                    source="safety",
                )
                db.commit()
                stats["failed"] += 1
                continue

            # Atomic claim: only one worker may transition queued -> sending.
            claimed = (
                db.query(WhatsAppDelivery)
                .filter(
                    WhatsAppDelivery.id == delivery.id,
                    WhatsAppDelivery.status == "queued",
                )
                .update({"status": "sending"}, synchronize_session=False)
            )
            db.commit()
            if claimed != 1:
                stats["skipped"] += 1
                continue

            db.refresh(delivery)
            template_name: str | None = None
            if msg.intent == "opening":
                template_name = (getattr(s, "WHATSAPP_OPENING_TEMPLATE_NAME", "") or "").strip() or None
            elif msg.intent == "reminder":
                template_name = (getattr(s, "WHATSAPP_REMINDER_TEMPLATE_NAME", "") or "").strip() or None
            template_language = (getattr(s, "WHATSAPP_TEMPLATE_LANGUAGE", "en_US") or "en_US").strip()

            status, provider_msg_id, error_code = _post_meta_message(
                client,
                phone_number_id=phone_number_id,
                access_token=access_token,
                recipient_phone_10=phone_10,
                body_text=msg.text,
                template_name=template_name,
                template_language=template_language,
            )

            delivery.status = status
            delivery.error_code = error_code
            if status == "sent":
                delivery.provider_message_id = provider_msg_id
                if msg.intent == "opening" and conv.state == "queued":
                    conv.state = "awaiting_customer"
                    sla.mark_sent(db, conv)
                    record_timeline(
                        db,
                        conv.awb,
                        "OUTBOUND_OPENING_SENT",
                        f"WhatsApp opening sent via Meta ({conv.language}, {shipment.reason_code})",
                        conversation_id=conv.id,
                        source="whatsapp",
                    )
                else:
                    record_timeline(
                        db,
                        conv.awb,
                        "WHATSAPP_MESSAGE_SENT",
                        f"WhatsApp {msg.intent or msg.role} sent via Meta",
                        conversation_id=conv.id,
                        source="whatsapp",
                    )
                stats["sent"] += 1
            elif status == "unknown":
                record_timeline(
                    db,
                    conv.awb,
                    "WHATSAPP_DELIVERY_UNKNOWN",
                    f"Meta WhatsApp outcome ambiguous ({error_code}); not auto-retried",
                    conversation_id=conv.id,
                    source="whatsapp",
                )
                logger.warning(
                    "WhatsApp delivery outcome unknown awb=%s delivery_id=%d err=%s",
                    conv.awb,
                    delivery.id,
                    error_code,
                )
                stats["unknown"] += 1
            else:
                record_timeline(
                    db,
                    conv.awb,
                    "WHATSAPP_DELIVERY_FAILED",
                    f"Meta WhatsApp rejected message ({error_code})",
                    conversation_id=conv.id,
                    source="whatsapp",
                )
                logger.warning(
                    "WhatsApp delivery failed awb=%s delivery_id=%d err=%s",
                    conv.awb,
                    delivery.id,
                    error_code,
                )
                stats["failed"] += 1

            db.commit()
    finally:
        if owns_client:
            client.close()

    return stats
