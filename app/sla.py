"""30-minute first-contact SLA: deadline, queue order, breach log and metric."""
from __future__ import annotations

import datetime as dt

from sqlalchemy import Boolean, DateTime, String
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.config import get_settings
from app.db import Base, Conversation, Shipment


class SlaRecord(Base):
    __tablename__ = "sla_records"
    conversation_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    deadline: Mapped[dt.datetime] = mapped_column(DateTime)
    met: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    breach_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


def record_for(db: Session, conv: Conversation) -> SlaRecord:
    row = db.get(SlaRecord, conv.id)
    if row is None:
        raw = db.get(Shipment, conv.awb).attempted_at
        try:
            start = dt.datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            if start.tzinfo:
                start = start.astimezone(dt.timezone.utc).replace(tzinfo=None)
        except ValueError:
            start = _now()
        row = SlaRecord(conversation_id=conv.id, deadline=start + dt.timedelta(minutes=get_settings().SLA_MINUTES))
        db.add(row)
        db.flush()
    return row


def priority(db: Session, conv: Conversation) -> tuple[bool, dt.datetime]:
    """Still saveable first; oldest deadline first within each group."""
    deadline = record_for(db, conv).deadline
    return (deadline < _now(), deadline)


def mark_sent(db: Session, conv: Conversation) -> None:
    row = record_for(db, conv)
    row.met = _now() <= row.deadline
    if not row.met and not row.breach_reason:
        row.breach_reason = "late_ingestion_or_backlog"


def mark_overdue(db: Session, conv: Conversation, reason: str) -> None:
    row = record_for(db, conv)
    if row.met is None and row.deadline < _now():
        row.met, row.breach_reason = False, reason


def summary(db: Session) -> dict:
    rows = db.query(SlaRecord).filter(SlaRecord.met.isnot(None)).all()
    reasons: dict[str, int] = {}
    for r in rows:
        if not r.met:
            reasons[r.breach_reason or "unknown"] = reasons.get(r.breach_reason or "unknown", 0) + 1
    met = sum(1 for r in rows if r.met)
    return {"contacted_within_sla_pct": round(met / len(rows) * 100, 1) if rows else None,
            "sla_breaches": reasons}
