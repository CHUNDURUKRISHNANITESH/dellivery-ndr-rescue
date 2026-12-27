from __future__ import annotations

import datetime as dt
import json
from typing import Any

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    event,
    inspect,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, sessionmaker

from app.config import get_settings


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


class Base(DeclarativeBase):
    pass


class Shipment(Base):
    __tablename__ = "shipments"

    awb: Mapped[str] = mapped_column(String(64), primary_key=True)
    ndr_id: Mapped[str | None] = mapped_column(String(64), index=True)
    brand: Mapped[str] = mapped_column(String(128), default="default", index=True)
    reason_code: Mapped[str] = mapped_column(String(64), index=True)
    courier_remark: Mapped[str | None] = mapped_column(String(256))
    attempt_no: Mapped[int] = mapped_column(Integer, default=1)
    attempted_at: Mapped[str | None] = mapped_column(String(64))
    payment_mode: Mapped[str] = mapped_column(String(32), default="COD")
    cod_amount: Mapped[int] = mapped_column(Integer, default=0)

    customer_name: Mapped[str | None] = mapped_column(String(128))
    customer_phone_masked: Mapped[str | None] = mapped_column(String(32))
    customer_phone_last4: Mapped[str | None] = mapped_column(String(8))
    preferred_language: Mapped[str | None] = mapped_column(String(16))

    address_line1: Mapped[str | None] = mapped_column(String(256))
    address_landmark: Mapped[str | None] = mapped_column(String(128))
    address_city: Mapped[str | None] = mapped_column(String(64))
    address_pincode: Mapped[str | None] = mapped_column(String(16))
    items_json: Mapped[str] = mapped_column(Text, default="[]")

    tms_status: Mapped[str] = mapped_column(String(64), default="NDR", index=True)
    next_attempt_date: Mapped[str | None] = mapped_column(String(16))
    next_attempt_slot: Mapped[str | None] = mapped_column(String(16))
    payment_link: Mapped[str | None] = mapped_column(String(256))
    opted_out: Mapped[bool] = mapped_column(Boolean, default=False, index=True)

    raw_source: Mapped[str] = mapped_column(String(32), default="tms")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    conversations: Mapped[list["Conversation"]] = relationship(back_populates="shipment")


class EncryptedContact(Base):
    """Encrypted customer phone storage for authorized outbound delivery."""
    __tablename__ = "encrypted_contacts"

    awb: Mapped[str] = mapped_column(
        String(64), ForeignKey("shipments.awb"), primary_key=True
    )
    encrypted_phone: Mapped[str] = mapped_column(Text)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class Conversation(Base):
    __tablename__ = "conversations"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    awb: Mapped[str] = mapped_column(String(64), ForeignKey("shipments.awb"), index=True)
    brand: Mapped[str] = mapped_column(String(128), default="default", index=True)
    reason_code: Mapped[str] = mapped_column(String(64), index=True)
    language: Mapped[str] = mapped_column(String(16), default="en", index=True)
    # States: awaiting_customer | awaiting_confirmation | awaiting_pincode |
    #         reminded | resolved | rto_confirmed | opted_out | closed_abusive | escalated | human_takeover
    state: Mapped[str] = mapped_column(String(32), default="awaiting_customer", index=True)
    outcome: Mapped[str | None] = mapped_column(String(32), index=True)
    pending_action_json: Mapped[str | None] = mapped_column(Text)
    slots_json: Mapped[str] = mapped_column(Text, default="{}")

    reminder_count: Mapped[int] = mapped_column(Integer, default=0)
    human_takeover: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    assigned_agent: Mapped[str | None] = mapped_column(String(64))
    escalated_reason: Mapped[str | None] = mapped_column(String(128))
    opted_out: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    is_eval: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    # Stored only in memory/DB for eval tenant isolation; never returned in API payloads or logs
    tms_api_key_ref: Mapped[str | None] = mapped_column(String(128))

    # Metrics & cost
    llm_calls: Mapped[int] = mapped_column(Integer, default=0)
    llm_tokens_in: Mapped[int] = mapped_column(Integer, default=0)
    llm_tokens_out: Mapped[int] = mapped_column(Integer, default=0)
    cost_inr: Mapped[float] = mapped_column(Float, default=0.0)
    customer_replied: Mapped[bool] = mapped_column(Boolean, default=False)

    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )
    resolved_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))

    shipment: Mapped[Shipment] = relationship(back_populates="conversations")
    messages: Mapped[list["Message"]] = relationship(
        back_populates="conversation", order_by="Message.created_at, Message.id"
    )

    def get_slots(self) -> dict[str, Any]:
        return json.loads(self.slots_json or "{}")

    def set_slots(self, slots: dict[str, Any]) -> None:
        self.slots_json = json.dumps(slots, ensure_ascii=False)

    def get_pending_action(self) -> dict[str, Any] | None:
        return json.loads(self.pending_action_json) if self.pending_action_json else None

    def set_pending_action(self, action: dict[str, Any] | None) -> None:
        self.pending_action_json = json.dumps(action, ensure_ascii=False) if action else None


class Message(Base):
    __tablename__ = "messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    conversation_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("conversations.id"), index=True
    )
    role: Mapped[str] = mapped_column(String(16))  # assistant | customer | human_agent | system
    text: Mapped[str] = mapped_column(Text)
    text_masked: Mapped[str] = mapped_column(Text)
    channel: Mapped[str] = mapped_column(String(16), default="whatsapp")  # whatsapp | voice
    intent: Mapped[str | None] = mapped_column(String(64))
    safety_flags_json: Mapped[str] = mapped_column(Text, default="[]")
    cost_inr: Mapped[float] = mapped_column(Float, default=0.0)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    conversation: Mapped[Conversation] = relationship(back_populates="messages")


class WhatsAppDelivery(Base):
    """Track WhatsApp messages and deduplicate provider webhook events."""
    __tablename__ = "whatsapp_deliveries"
    __table_args__ = (
        UniqueConstraint(
            "message_id",
            "direction",
            name="uq_whatsapp_deliveries_message_direction",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    provider: Mapped[str] = mapped_column(String(32), default="meta", index=True)
    message_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("messages.id"), nullable=True, index=True
    )
    conversation_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("conversations.id"), index=True
    )
    direction: Mapped[str] = mapped_column(String(16))  # outbound | inbound
    provider_message_id: Mapped[str | None] = mapped_column(
        String(128), unique=True, nullable=True
    )
    provider_event_id: Mapped[str | None] = mapped_column(
        String(128), unique=True, nullable=True
    )
    status: Mapped[str] = mapped_column(
        String(24), default="queued", index=True
    )  # queued | sending | unknown | sent | delivered | read | failed | received
    error_code: Mapped[str | None] = mapped_column(String(64))

    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class TimelineEvent(Base):
    __tablename__ = "timeline_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    awb: Mapped[str] = mapped_column(String(64), index=True)
    conversation_id: Mapped[str | None] = mapped_column(String(64), index=True)
    source: Mapped[str] = mapped_column(String(32), default="orchestrator")  # tms | orchestrator | safety | ops | voice
    event_type: Mapped[str] = mapped_column(String(64), index=True)
    detail: Mapped[str] = mapped_column(Text)  # Always PII-masked!
    metadata_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class IdempotencyRecord(Base):
    __tablename__ = "idempotency_records"

    idempotency_key: Mapped[str] = mapped_column(String(128), primary_key=True)
    awb: Mapped[str] = mapped_column(String(64), index=True)
    action: Mapped[str] = mapped_column(String(64))
    payload_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(32), default="pending")  # pending | succeeded | failed
    response_json: Mapped[str | None] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class BrandConfigModel(Base):
    __tablename__ = "brand_configs"

    brand: Mapped[str] = mapped_column(String(128), primary_key=True)
    tone: Mapped[str] = mapped_column(String(32), default="friendly")
    allowed_actions_json: Mapped[str] = mapped_column(
        Text, default='["reattempt","address_update","prepaid","rto"]'
    )
    languages_json: Mapped[str] = mapped_column(Text, default='["en","hinglish","hi","ta"]')
    max_reminders: Mapped[int] = mapped_column(Integer, default=1)
    allow_voice_fallback: Mapped[bool] = mapped_column(Boolean, default=True)
    escalation_sla_minutes: Mapped[int] = mapped_column(Integer, default=120)
    signature: Mapped[str] = mapped_column(String(128), default="Dellivery Care")
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class VoiceCall(Base):
    __tablename__ = "voice_calls"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(String(64), index=True)
    awb: Mapped[str] = mapped_column(String(64), index=True)
    language: Mapped[str] = mapped_column(String(16), default="en")
    phone_masked: Mapped[str] = mapped_column(String(32), default="[PHONE_MASKED]")
    provider: Mapped[str] = mapped_column(String(32), default="simulator")  # simulator | twilio
    status: Mapped[str] = mapped_column(String(32), default="queued")
    script_text: Mapped[str] = mapped_column(Text)
    dtmf_input: Mapped[str | None] = mapped_column(String(16))
    captured_outcome: Mapped[str | None] = mapped_column(String(64))
    cost_inr: Mapped[float] = mapped_column(Float, default=2.50)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    completed_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    category: Mapped[str] = mapped_column(String(32), index=True)  # llm_prompt | safety | tms_write | webhook
    awb: Mapped[str | None] = mapped_column(String(64), index=True)
    payload_masked: Mapped[str] = mapped_column(Text)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


_engine = None
_SessionLocal = None


def get_engine():
    global _engine
    if _engine is None:
        settings = get_settings()
        connect_args = {"check_same_thread": False} if settings.DATABASE_URL.startswith("sqlite") else {}
        _engine = create_engine(settings.DATABASE_URL, connect_args=connect_args, future=True)
        if settings.DATABASE_URL.startswith("sqlite"):
            @event.listens_for(_engine, "connect")
            def _set_sqlite_pragma(dbapi_conn, _conn_record):
                cur = dbapi_conn.cursor()
                cur.execute("PRAGMA journal_mode=WAL;")
                cur.execute("PRAGMA busy_timeout=5000;")
                cur.execute("PRAGMA foreign_keys=ON;")
                cur.close()
    return _engine


def get_session_factory():
    global _SessionLocal
    if _SessionLocal is None:
        _SessionLocal = sessionmaker(bind=get_engine(), autoflush=False, autocommit=False, expire_on_commit=False)
    return _SessionLocal


def reset_db_engine(database_url: str | None = None) -> None:
    """Used by tests to bind a fresh isolated SQLite DB."""
    global _engine, _SessionLocal
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _SessionLocal = None
    if database_url is not None:
        settings = get_settings()
        settings.DATABASE_URL = database_url
    init_db()


def init_db() -> None:
    engine = get_engine()
    Base.metadata.create_all(bind=engine)
    inspector = inspect(engine)
    if "whatsapp_deliveries" in inspector.get_table_names():
        existing_cols = {
            tuple(c.get("column_names") or ())
            for c in inspector.get_unique_constraints("whatsapp_deliveries")
        }
        existing_cols |= {
            tuple(idx.get("column_names") or ())
            for idx in inspector.get_indexes("whatsapp_deliveries")
            if idx.get("unique")
        }
        if ("message_id", "direction") not in existing_cols:
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "CREATE UNIQUE INDEX IF NOT EXISTS "
                        "uq_whatsapp_deliveries_message_direction "
                        "ON whatsapp_deliveries (message_id, direction)"
                    )
                )


def get_db():
    session = get_session_factory()()
    try:
        yield session
    finally:
        session.close()
