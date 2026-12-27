"""Send controls for live (TMS-sourced) outreach, plus phone-level STOP suppression."""
from __future__ import annotations

import datetime as dt
import hashlib
import logging

from cryptography.fernet import Fernet, InvalidToken

from sqlalchemy import Boolean, String, and_, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.config import get_settings
from app.dates import IST
from app.db import Base, Conversation, EncryptedContact, Message, Shipment, WhatsAppDelivery

# Automated live ingestion sources governed by send controls (DRY_RUN, quiet hours, allowlist, rate limits).
# Interactive sandbox demos created via POST /api/demo/conversations use raw_source="tms_live" so they
# return the opening message immediately in the console while still participating in phone-level STOP protection.
LIVE_SOURCES = ("tms_sync", "webhook")
# Non-production sources isolated from live phone-level contact registration and suppression queries.
ISOLATED_SOURCES = ("eval", "pilot_seed")
_ACTIVE = ("awaiting_customer", "reminded", "awaiting_confirmation", "awaiting_address", "awaiting_pincode")
PENDING_DELIVERY_STATUSES = ("queued", "sending", "unknown")
logger = logging.getLogger("dellivery.outbound")


class Contact(Base):
    """AWB -> salted phone hash, so STOP follows the customer across shipments."""
    __tablename__ = "contacts"
    awb: Mapped[str] = mapped_column(String(64), primary_key=True)
    phone_hash: Mapped[str] = mapped_column(String(64), index=True)
    opted_out: Mapped[bool] = mapped_column(Boolean, default=False)


def remember_contact(db: Session, awb: str, phone: str | None) -> None:
    digits = "".join(ch for ch in str(phone or "") if ch.isdigit())[-10:]
    if not digits:
        return
    hashed = hashlib.sha256(f"{get_settings().PHONE_HASH_SALT}:{digits}".encode()).hexdigest()
    row = db.get(Contact, awb) or Contact(awb=awb, phone_hash=hashed, opted_out=False)
    row.phone_hash = hashed
    db.add(row)
    db.flush()



def remember_encrypted_contact(
    db: Session, awb: str, phone: str | None
) -> None:
    """Store a recoverable 10-digit phone number only as authenticated ciphertext."""
    digits = "".join(ch for ch in str(phone or "") if ch.isdigit())[-10:]
    if not digits:
        return
    if len(digits) != 10:
        logger.warning(
            "Skipping encrypted contact storage for awb=%s: phone does not contain 10 digits",
            awb,
        )
        return

    key = get_settings().WHATSAPP_PHONE_ENCRYPTION_KEY
    if not key:
        raise RuntimeError("WhatsApp phone encryption is not configured")

    try:
        cipher = Fernet(key.encode("ascii"))
        encrypted = cipher.encrypt(digits.encode("utf-8")).decode("ascii")
    except (ValueError, TypeError, UnicodeError):
        raise RuntimeError("WhatsApp phone encryption configuration is invalid") from None

    row = db.get(EncryptedContact, awb)
    if row is None:
        row = EncryptedContact(awb=awb, encrypted_phone=encrypted)
    else:
        row.encrypted_phone = encrypted

    db.add(row)
    db.flush()



def get_encrypted_contact_phone(db: Session, awb: str) -> str | None:
    """Decrypt a stored contact phone only when explicitly needed for delivery."""
    row = db.get(EncryptedContact, awb)
    if row is None:
        return None

    key = get_settings().WHATSAPP_PHONE_ENCRYPTION_KEY
    if not key:
        raise RuntimeError("WhatsApp phone encryption is not configured")

    try:
        cipher = Fernet(key.encode("ascii"))
        phone = cipher.decrypt(
            row.encrypted_phone.encode("ascii")
        ).decode("utf-8")
        if not phone.isdigit() or len(phone) != 10:
            raise RuntimeError("Stored WhatsApp phone is invalid")
        return phone
    except (InvalidToken, ValueError, TypeError, UnicodeError):
        raise RuntimeError(
            "WhatsApp contact decryption failed; delivery must be blocked"
        ) from None


def queue_whatsapp_message(
    db: Session, conv: Conversation, msg: Message
) -> WhatsAppDelivery | None:
    """Queue an eligible live WhatsApp message without contacting the provider."""
    if conv.is_eval or msg.role not in ("assistant", "human_agent"):
        return None
    if msg.channel != "whatsapp":
        return None

    shipment = db.get(Shipment, conv.awb)
    if shipment is None or shipment.raw_source not in LIVE_SOURCES:
        return None

    if msg.id is None:
        db.flush()

    existing = (
        db.query(WhatsAppDelivery)
        .filter(
            WhatsAppDelivery.message_id == msg.id,
            WhatsAppDelivery.direction == "outbound",
        )
        .first()
    )
    if existing is not None:
        return existing

    delivery = WhatsAppDelivery(
        provider="meta",
        message_id=msg.id,
        conversation_id=conv.id,
        direction="outbound",
        status="queued",
    )
    try:
        with db.begin_nested():
            db.add(delivery)
            db.flush()
    except IntegrityError:
        existing = (
            db.query(WhatsAppDelivery)
            .filter(
                WhatsAppDelivery.message_id == msg.id,
                WhatsAppDelivery.direction == "outbound",
            )
            .first()
        )
        if existing is not None:
            return existing
        raise
    return delivery


def has_pending_whatsapp_delivery(
    db: Session,
    conv: Conversation,
    *,
    intents: tuple[str, ...] = ("opening", "reminder"),
) -> bool:
    """Check whether selected outbound intents have unresolved delivery records."""
    return (
        db.query(WhatsAppDelivery.id)
        .join(Message, Message.id == WhatsAppDelivery.message_id)
        .filter(
            WhatsAppDelivery.conversation_id == conv.id,
            WhatsAppDelivery.direction == "outbound",
            WhatsAppDelivery.status.in_(PENDING_DELIVERY_STATUSES),
            Message.intent.in_(intents),
        )
        .first()
        is not None
    )


def stop_contact(db: Session, awb: str) -> None:
    row = db.get(Contact, awb)
    if row:
        row.opted_out = True


def is_suppressed(db: Session, awb: str, *, phone_level: bool = True) -> bool:
    """STOP on this shipment, or on any non-isolated shipment sharing its phone, whenever it was ingested."""
    shipment = db.get(Shipment, awb)
    if shipment is not None and shipment.opted_out:
        return True
    if not phone_level or (shipment is not None and shipment.raw_source in ISOLATED_SOURCES):
        return False
    row = db.get(Contact, awb)
    if row is None:
        return False
    return db.query(Contact.awb).outerjoin(Shipment, Shipment.awb == Contact.awb).filter(
        Contact.phone_hash == row.phone_hash,
        or_(Shipment.raw_source.is_(None), Shipment.raw_source.notin_(ISOLATED_SOURCES)),
        or_(Contact.opted_out == True, Shipment.opted_out == True),  # noqa: E712
    ).first() is not None


def in_quiet_hours(now: dt.datetime | None = None) -> bool:
    s = get_settings()
    hour = (now or dt.datetime.now(dt.timezone.utc)).astimezone(IST).hour
    start, end = s.QUIET_HOURS_START, s.QUIET_HOURS_END
    return start <= hour or hour < end if start > end else start <= hour < end


def block_reason(db: Session, conv: Conversation, *, opening: bool = False) -> str | None:
    """Why a proactive message must not be sent right now (None = send). Simulations are exempt."""
    if is_suppressed(db, conv.awb, phone_level=not conv.is_eval):
        return "opted_out"
    shipment = db.get(Shipment, conv.awb)
    if conv.is_eval or shipment is None or shipment.raw_source not in LIVE_SOURCES:
        return None
    s = get_settings()
    if db.get(Contact, conv.awb) is None:
        return "no_contact_record"  # fail closed until a poll supplies the phone
    if db.get(EncryptedContact, conv.awb) is None:
        return "no_encrypted_contact_record"  # fail closed until a valid encrypted phone exists
    if s.DRY_RUN:
        return "dry_run"
    allowed = {a.strip() for a in s.LIVE_ALLOWLIST.split(",") if a.strip()}
    if allowed and conv.awb not in allowed:
        return "not_allowlisted"
    if in_quiet_hours():
        return "quiet_hours"
    now = dt.datetime.now(dt.timezone.utc)
    live = (Conversation.is_eval == False, Shipment.raw_source.in_(LIVE_SOURCES))  # noqa: E712
    recent = db.query(Message).join(Conversation, Conversation.id == Message.conversation_id).join(
        Shipment, Shipment.awb == Conversation.awb
    ).filter(
        *live,
        Message.intent.in_(("opening", "reminder")), Message.created_at >= now - dt.timedelta(seconds=60)
    )
    if recent.count() >= s.MESSAGES_PER_MINUTE:
        return "global_rate_limit"
    if recent.filter(Conversation.brand == conv.brand).count() >= s.BRAND_QUOTAS.get(conv.brand, s.BRAND_MESSAGES_PER_MINUTE):
        return "brand_rate_limit"
    if opening:
        cutoff_24h = now - dt.timedelta(hours=24)
        pending_opening_conv_ids = (
            db.query(WhatsAppDelivery.conversation_id)
            .join(Message, Message.id == WhatsAppDelivery.message_id)
            .filter(
                WhatsAppDelivery.direction == "outbound",
                WhatsAppDelivery.status.in_(PENDING_DELIVERY_STATUSES),
                Message.intent == "opening",
                Message.created_at >= cutoff_24h,
            )
        )
        active = db.query(Conversation.id).join(Message, Conversation.id == Message.conversation_id).join(
            Shipment, Shipment.awb == Conversation.awb
        ).filter(
            *live,
            or_(
                Conversation.state.in_(_ACTIVE),
                and_(
                    Conversation.state == "queued",
                    Conversation.id.in_(pending_opening_conv_ids),
                ),
            ),
            Message.created_at >= cutoff_24h,
        ).distinct().count()
        if active >= s.MAX_ACTIVE_CONVERSATIONS:
            return "max_active"
    return None
