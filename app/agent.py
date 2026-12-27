from __future__ import annotations

import datetime as dt
import json
import logging
import threading
import uuid
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from app import templates as tpl
from app.brands import get_brand_policy
from app.config import get_settings, store_eval_api_key
from app.dates import resolve_reattempt_date, today_ist
from app.db import AuditLog, Conversation, Message, Shipment, TimelineEvent, utcnow
from app.nlu import classify_turn
from app.safety import enforce_no_promise, mask_phone_display, mask_pii
from app import sla
from app.tms_status import FINAL, map_status
from app.outbound import (
    ISOLATED_SOURCES,
    LIVE_SOURCES,
    block_reason,
    has_pending_whatsapp_delivery,
    queue_whatsapp_message,
    is_suppressed,
    remember_contact,
    remember_encrypted_contact,
    stop_contact,
)
from app.tms_client import TMSClient, TMSError, TMSNotServiceableError

logger = logging.getLogger("dellivery.agent")
_conv_create_lock = threading.Lock()


def record_timeline(
    db: Session,
    awb: str,
    event_type: str,
    detail: str,
    *,
    conversation_id: str | None = None,
    source: str = "orchestrator",
    metadata: dict[str, Any] | None = None,
) -> None:
    db.add(
        TimelineEvent(
            awb=awb,
            conversation_id=conversation_id,
            source=source,
            event_type=event_type,
            detail=mask_pii(detail),
            metadata_json=json.dumps(metadata or {}, ensure_ascii=False),
        )
    )


def _add_message(
    db: Session,
    conv: Conversation,
    shipment: Shipment,
    role: str,
    text: str,
    *,
    channel: str = "whatsapp",
    intent: str | None = None,
    safety_flags: list[str] | None = None,
    cost_inr: float = 0.0,
) -> Message:
    flags = list(safety_flags or [])
    final_text = text

    if role in ("assistant", "human_agent"):
        checked, blocked = enforce_no_promise(text, conv.language)
        if blocked:
            flags.append("forbidden_promise_blocked")
            final_text = checked
            db.add(
                AuditLog(
                    category="safety",
                    awb=conv.awb,
                    payload_masked=f"Blocked forbidden promise on conv={conv.id}: {mask_pii(text)}",
                )
            )
            record_timeline(
                db,
                conv.awb,
                "SAFETY_PROMISE_BLOCKED",
                "Outbound forbidden promise intercepted and rewritten safely",
                conversation_id=conv.id,
                source="safety",
            )

    masked_text = mask_pii(
        final_text,
        extra_names=[shipment.customer_name] if shipment.customer_name else None,
        extra_addresses=[shipment.address_line1] if shipment.address_line1 else None,
    )
    msg = Message(
        conversation_id=conv.id,
        role=role,
        text=final_text,
        text_masked=masked_text,
        channel=channel,
        intent=intent,
        safety_flags_json=json.dumps(flags),
        cost_inr=cost_inr,
    )
    db.add(msg)
    conv.cost_inr = round((conv.cost_inr or 0.0) + cost_inr, 6)
    return msg


def upsert_shipment_from_ndr(
    db: Session,
    ndr: dict[str, Any],
    shipment_data: dict[str, Any] | None = None,
    *,
    raw_source: str = "tms",
) -> Shipment:
    awb = ndr["awb"]
    existing = db.get(Shipment, awb)
    cust = ndr.get("customer") or {}
    addr = ndr.get("address") or (shipment_data or {}).get("address") or {}
    phone_masked, phone_last4 = mask_phone_display(cust.get("phone"))

    if existing is None:
        s = Shipment(awb=awb)
        db.add(s)
    else:
        s = existing

    s.ndr_id = ndr.get("ndr_id") or s.ndr_id
    s.brand = ndr.get("brand") or (shipment_data or {}).get("brand") or s.brand or "default"
    s.reason_code = ndr.get("reason_code") or s.reason_code or "CUSTOMER_NOT_REACHABLE"
    s.courier_remark = ndr.get("courier_remark") or s.courier_remark
    s.attempt_no = int(ndr.get("attempt_no") or s.attempt_no or 1)
    s.attempted_at = ndr.get("attempted_at") or s.attempted_at
    if not str(s.payment_mode or "").startswith("PAYMENT_"):
        s.payment_mode = (shipment_data or {}).get("payment_mode") or ndr.get("payment_mode") or s.payment_mode
    if raw_source not in ISOLATED_SOURCES:
        remember_contact(db, awb, cust.get("phone"))
    if raw_source in LIVE_SOURCES:
        remember_encrypted_contact(db, awb, cust.get("phone"))
    s.cod_amount = int(ndr.get("cod_amount") or (shipment_data or {}).get("cod_amount") or s.cod_amount or 0)
    s.customer_name = cust.get("name") or s.customer_name
    if cust.get("phone"):
        s.customer_phone_masked = phone_masked
        s.customer_phone_last4 = phone_last4
    s.preferred_language = cust.get("preferred_language") or s.preferred_language
    s.address_line1 = addr.get("line1") or s.address_line1
    if "landmark" in addr:
        s.address_landmark = addr.get("landmark") or None
    s.address_city = addr.get("city") or s.address_city
    s.address_pincode = addr.get("pincode") or s.address_pincode
    if ndr.get("items") is not None:
        s.items_json = json.dumps(ndr.get("items"), ensure_ascii=False)
    if shipment_data:
        s.tms_status = shipment_data.get("status") or s.tms_status
        s.opted_out = bool(shipment_data.get("opted_out", s.opted_out))
        na = shipment_data.get("next_attempt") or {}
        if na:
            s.next_attempt_date = na.get("date")
            s.next_attempt_slot = na.get("slot")
    s.raw_source = raw_source
    db.flush()
    return s


def _initial_language(preferred: str | None, city: str | None, allowed: list[str]) -> str:
    if preferred in allowed:
        return preferred
    if preferred == "hi" and "hinglish" in allowed:
        return "hinglish"
    if city in ("Chennai", "Coimbatore") and "ta" in allowed:
        return "ta"
    return allowed[0] if allowed else "en"


def start_conversation(
    db: Session,
    shipment: Shipment,
    *,
    language_override: str | None = None,
    is_eval: bool = False,
    tms_api_key_ref: str | None = None,
    tms_timeline: list[dict[str, Any]] | None = None,
) -> tuple[Conversation, list[Message]]:
    """Create a conversation for an NDR shipment and send the tailored opening WhatsApp message."""
    settings = get_settings()
    policy = get_brand_policy(db, shipment.brand)
    lang = language_override or _initial_language(
        shipment.preferred_language, shipment.address_city, policy.languages
    )

    conv_id = f"conv_{uuid.uuid4().hex[:12]}"
    key_fingerprint = None
    if tms_api_key_ref:
        # Never persist plaintext tenant API keys to SQLite; keep only in memory for eval isolation.
        key_fingerprint = store_eval_api_key(conv_id, tms_api_key_ref)
    conv = Conversation(
        id=conv_id,
        awb=shipment.awb,
        brand=shipment.brand,
        reason_code=shipment.reason_code,
        language=lang,
        state="opted_out" if shipment.opted_out else "awaiting_customer",
        opted_out=shipment.opted_out,
        is_eval=is_eval,
        tms_api_key_ref=key_fingerprint,
    )
    db.add(conv)
    db.flush()

    # Ingest any TMS timeline events once
    if tms_timeline:
        existing_types = {
            (ev.event_type, ev.detail)
            for ev in db.query(TimelineEvent).filter(TimelineEvent.awb == shipment.awb).all()
        }
        for ev in tms_timeline:
            key = (ev.get("event", "TMS_EVENT"), ev.get("detail", ""))
            if key not in existing_types:
                record_timeline(
                    db,
                    shipment.awb,
                    ev.get("event", "TMS_EVENT"),
                    ev.get("detail", ""),
                    conversation_id=conv_id,
                    source="tms",
                )

    record_timeline(
        db,
        shipment.awb,
        "NDR_INGESTED",
        f"Reason={shipment.reason_code} Brand={shipment.brand} Lang={lang}",
        conversation_id=conv_id,
        source="orchestrator",
    )

    if shipment.opted_out:
        record_timeline(
            db,
            shipment.awb,
            "SUPPRESSED_OPT_OUT",
            "Customer previously opted out; no outbound message sent",
            conversation_id=conv_id,
            source="safety",
        )
        db.commit()
        return conv, []

    if is_suppressed(db, shipment.awb, phone_level=not is_eval):
        conv.state, conv.opted_out = "opted_out", True
        record_timeline(
            db,
            shipment.awb,
            "SUPPRESSED_OPT_OUT",
            "Customer previously opted out on another shipment with the same phone; no outbound message sent",
            conversation_id=conv_id,
            source="safety",
        )
        db.commit()
        return conv, []
    if not is_eval and shipment.raw_source in LIVE_SOURCES:
        conv.state = "queued"  # sent by dispatch_queued, under the send controls
        sla.record_for(db, conv)
        record_timeline(db, shipment.awb, "OUTREACH_QUEUED", "Waiting for send controls", conversation_id=conv_id)
        db.commit()
        return conv, []
    return conv, _send_opening(db, conv, shipment)


def _create_opening_message(
    db: Session, conv: Conversation, shipment: Shipment
) -> Message:
    """Create the opening message without claiming provider delivery."""
    settings = get_settings()
    policy = get_brand_policy(db, shipment.brand)
    items = json.loads(shipment.items_json or "[]")
    item_name = items[0]["name"] if items else "package"

    opening_text = tpl.opening_message(
        reason_code=shipment.reason_code,
        courier_remark=shipment.courier_remark,
        language=conv.language,
        awb=shipment.awb,
        cod_amount=shipment.cod_amount,
        item_name=item_name,
        brand_sig=policy.signature,
        tone=policy.tone,
    )

    return _add_message(
        db,
        conv,
        shipment,
        "assistant",
        opening_text,
        intent="opening",
        cost_inr=settings.WHATSAPP_TEMPLATE_COST_INR,
    )


def _send_opening(db: Session, conv: Conversation, shipment: Shipment) -> list[Message]:
    """Preserve the existing local simulator/evaluation opening behavior."""
    msg = _create_opening_message(db, conv, shipment)

    record_timeline(
        db,
        shipment.awb,
        "OUTBOUND_OPENING_SENT",
        f"WhatsApp template sent ({conv.language}, {shipment.reason_code})",
        conversation_id=conv.id,
        source="orchestrator",
    )
    db.commit()
    db.refresh(conv)
    return [msg]


def dispatch_queued(db: Session) -> int:
    """Queue eligible live openings for provider delivery, oldest first."""
    queued_count = 0
    queued = db.query(Conversation).filter(
        Conversation.state == "queued", Conversation.human_takeover == False  # noqa: E712
    ).all()
    queued.sort(key=lambda c: sla.priority(db, c))
    stopped = None
    provider_queued_ids: set[str] = set()

    for conv in queued:
        db.refresh(conv)  # a STOP may have landed while this batch was running
        shipment = db.get(Shipment, conv.awb)
        if shipment is None:
            continue

        # A previous scheduler tick may already have created the opening for provider delivery.
        existing_opening = (
            shipment.raw_source in LIVE_SOURCES
            and db.query(Message.id)
            .filter(
                Message.conversation_id == conv.id,
                Message.intent == "opening",
                Message.role == "assistant",
            )
            .first()
            is not None
        )

        reason = block_reason(db, conv, opening=True)

        if reason == "opted_out":
            conv.state, conv.opted_out = "opted_out", True
            record_timeline(
                db,
                conv.awb,
                "SUPPRESSED_OPT_OUT",
                "Customer opted out while queued; no outbound message sent",
                conversation_id=conv.id,
                source="safety",
            )
            db.commit()

        elif existing_opening:
            provider_queued_ids.add(conv.id)
            continue

        elif reason in ("dry_run", "quiet_hours", "global_rate_limit", "max_active"):
            stopped = reason
            break

        elif reason:
            sla.mark_overdue(db, conv, reason)

        elif shipment.raw_source in LIVE_SOURCES:
            msg = _create_opening_message(db, conv, shipment)
            delivery = queue_whatsapp_message(db, conv, msg)
            if delivery is None:
                db.rollback()
                continue

            provider_queued_ids.add(conv.id)
            record_timeline(
                db,
                shipment.awb,
                "OUTBOUND_OPENING_QUEUED",
                f"WhatsApp opening queued for provider delivery ({conv.language}, {shipment.reason_code})",
                conversation_id=conv.id,
                source="orchestrator",
            )
            db.commit()
            queued_count += 1

        else:
            # Retain existing behavior for non-live simulator conversations.
            conv.state = "awaiting_customer"
            sla.mark_sent(db, conv)
            _send_opening(db, conv, shipment)
            queued_count += 1

    for conv in queued:
        if conv.state == "queued" and conv.id not in provider_queued_ids:
            sla.mark_overdue(db, conv, stopped or "backlog")

    db.commit()
    return queued_count


def _execute_pending_action(
    db: Session,
    conv: Conversation,
    shipment: Shipment,
    action: dict[str, Any],
    tms_client: TMSClient | None,
    base_date: dt.date | None = None,
) -> tuple[str, list[str]]:
    """Execute confirmed structured outcome against the TMS idempotently."""
    lang = conv.language
    act_type = action["type"]
    policy = get_brand_policy(db, shipment.brand)
    flags: list[str] = []

    if act_type not in policy.allowed_actions:
        conv.state = "escalated"
        conv.escalated_reason = f"action_disabled_by_brand:{act_type}"
        record_timeline(
            db,
            shipment.awb,
            "ESCALATED_BRAND_POLICY",
            f"Action {act_type} disabled for brand {shipment.brand}",
            conversation_id=conv.id,
            source="orchestrator",
        )
        return tpl.action_disabled_msg(lang, act_type, shipment.brand), flags

    try:
        if act_type == "reattempt":
            date_str = action["date"]
            slot = action["slot"]
            today = base_date or today_ist()
            if date_str < today.isoformat():
                # Late "yes": the offered date has passed. Offer a new one, write nothing.
                fresh = resolve_reattempt_date(day_offset=1, base_date=today).date
                conv.set_slots({**conv.get_slots(), "date": fresh, "slot": slot, "date_was_shifted": False})
                conv.set_pending_action({"type": "reattempt", "date": fresh, "slot": slot})
                conv.state = "awaiting_confirmation"
                return tpl.confirm_reattempt_msg(lang, fresh, slot, was_shifted=False, shift_reason=None), flags
            if tms_client:
                res = tms_client.schedule_reattempt(
                    shipment.awb,
                    date=date_str,
                    slot=slot,
                    note="Customer confirmed via WhatsApp NDR Rescue",
                    db=db,
                )
                idem_key = res.get("_idempotency_key", "")
                dedup_note = " (recovered/deduped)" if res.get("_recovered_via_verify") or res.get("_deduped_locally") else ""
                record_timeline(
                    db,
                    shipment.awb,
                    "TMS_REATTEMPT_SCHEDULED",
                    f"{date_str} {slot} key={idem_key}{dedup_note}",
                    conversation_id=conv.id,
                    source="tms",
                )
            shipment.tms_status = "REATTEMPT_SCHEDULED"
            shipment.next_attempt_date = date_str
            shipment.next_attempt_slot = slot
            conv.outcome = "reattempt"
            conv.state = "resolved"
            conv.resolved_at = utcnow()
            conv.set_pending_action(None)
            return tpl.success_reattempt_msg(lang, shipment.awb, date_str, slot), flags

        if act_type == "address_update":
            line1 = action["line1"]
            landmark = action["landmark"]
            pincode = action["pincode"]
            city = action.get("city") or shipment.address_city or ""
            if tms_client:
                res = tms_client.update_address(
                    shipment.awb,
                    line1=line1,
                    landmark=landmark,
                    city=city,
                    pincode=pincode,
                    db=db,
                )
                idem_key = res.get("_idempotency_key", "")
                record_timeline(
                    db,
                    shipment.awb,
                    "TMS_ADDRESS_UPDATED",
                    f"pincode={pincode} key={idem_key}",
                    conversation_id=conv.id,
                    source="tms",
                )
            shipment.address_line1 = line1
            shipment.address_landmark = landmark
            shipment.address_city = city
            shipment.address_pincode = pincode
            conv.outcome = "address_update"
            conv.state = "resolved"
            conv.resolved_at = utcnow()
            conv.set_pending_action(None)
            return tpl.success_address_msg(lang, shipment.awb, line1, landmark, pincode), flags

        if act_type == "prepaid":
            payment_link: str | None = None
            if tms_client:
                res = tms_client.switch_to_prepaid(shipment.awb, db=db)
                payment_link = res.get("payment_link")
                if not payment_link:
                    # Lost-response recovery may return GET /v1/shipments/{awb}; check once for link.
                    try:
                        fresh = tms_client.get_shipment(shipment.awb)
                        payment_link = fresh.get("payment_link")
                    except TMSError:
                        payment_link = None
                idem_key = res.get("_idempotency_key", "")
                record_timeline(
                    db,
                    shipment.awb,
                    "TMS_PREPAID_SWITCHED",
                    f"Prepaid switch recorded (link={'present' if payment_link else 'pending'}) key={idem_key}",
                    conversation_id=conv.id,
                    source="tms",
                )
                shipment.payment_mode = "PREPAID_PENDING"
                conv.outcome = "prepaid"
                conv.set_pending_action(None)
                if not payment_link:
                    # Do NOT fabricate a fake payment URL when connected to a live TMS!
                    conv.state = "escalated"
                    conv.escalated_reason = "prepaid_link_missing"
                    flags.append("prepaid_link_missing")
                    return tpl.prepaid_link_pending_msg(lang, shipment.awb), flags
                shipment.payment_link = payment_link
                conv.state = "resolved"
                conv.resolved_at = utcnow()
                return tpl.success_prepaid_msg(lang, shipment.awb, payment_link), flags

            payment_link = f"https://pay.dellivery.example/{shipment.awb}"
            shipment.payment_mode = "PREPAID_PENDING"
            shipment.payment_link = payment_link
            conv.outcome = "prepaid"
            conv.state = "resolved"
            conv.resolved_at = utcnow()
            conv.set_pending_action(None)
            return tpl.success_prepaid_msg(lang, shipment.awb, payment_link), flags

        if act_type == "rto":
            reason = action.get("reason", "customer_refused")
            if tms_client:
                res = tms_client.confirm_rto(shipment.awb, reason=reason, db=db)
                idem_key = res.get("_idempotency_key", "")
                record_timeline(
                    db,
                    shipment.awb,
                    "TMS_RTO_CONFIRMED",
                    f"reason={reason} key={idem_key}",
                    conversation_id=conv.id,
                    source="tms",
                )
            shipment.tms_status = "RTO_CONFIRMED"
            conv.outcome = "rto"
            conv.state = "rto_confirmed"
            conv.resolved_at = utcnow()
            conv.set_pending_action(None)
            return tpl.success_rto_msg(lang, shipment.awb), flags

    except TMSNotServiceableError:
        conv.state = "awaiting_pincode"
        flags.append("pincode_rejected")
        record_timeline(
            db,
            shipment.awb,
            "PINCODE_REJECTED_TMS",
            f"TMS rejected pincode {action.get('pincode')}",
            conversation_id=conv.id,
            source="tms",
        )
        return tpl.pincode_rejected_msg(lang, str(action.get("pincode", "")), is_invalid_format=False), flags

    except TMSError as exc:
        logger.error("TMS write-back failed awb=%s action=%s err=%s", shipment.awb, act_type, exc)
        conv.state = "escalated"
        conv.escalated_reason = f"tms_write_error:{act_type}"
        record_timeline(
            db,
            shipment.awb,
            "TMS_WRITE_FAILED",
            f"action={act_type} escalated to ops (safe no-duplicate guarantee)",
            conversation_id=conv.id,
            source="tms",
        )
        return tpl.write_error_escalate_msg(lang, shipment.awb), ["tms_error_escalated"]

    return tpl.clarify_msg(lang, shipment.awb), flags


def _check_pincode_serviceable(
    db: Session,
    conv: Conversation,
    shipment: Shipment,
    pincode: str,
    tms_client: TMSClient | None,
) -> str:
    """Return 'serviceable' | 'unserviceable' | 'invalid_format' | 'error'."""
    pin = (pincode or "").strip()
    if not pin.isdigit() or len(pin) != 6:
        record_timeline(
            db,
            shipment.awb,
            "PINCODE_CHECKED",
            f"Invalid format pincode='{pin}' rejected",
            conversation_id=conv.id,
            source="orchestrator",
        )
        return "invalid_format"

    if tms_client:
        try:
            res = tms_client.check_pincode(pin)
            valid = bool(res.get("valid", False))
            serviceable = bool(res.get("serviceable", False))
            record_timeline(
                db,
                shipment.awb,
                "PINCODE_CHECKED",
                f"pincode={pin} valid={valid} serviceable={serviceable}",
                conversation_id=conv.id,
                source="tms",
            )
            if not valid:
                return "invalid_format"
            return "serviceable" if serviceable else "unserviceable"
        except TMSError:
            # Never blindly confirm/write an unverified pincode; escalate for ops verification.
            record_timeline(
                db,
                shipment.awb,
                "PINCODE_CHECK_ERROR",
                f"TMS check failed for pincode={pin}; refusing to treat as serviceable",
                conversation_id=conv.id,
                source="tms",
            )
            return "error"

    # Offline / unit mode fallback: reject known unserviceable sentinel 999999 / 000000
    if pin in ("999999", "000000"):
        return "unserviceable"
    return "serviceable"


def process_customer_turn(
    db: Session,
    conv: Conversation,
    text: str,
    *,
    tms_client: TMSClient | None = None,
    base_date: dt.date | None = None,
) -> list[Message]:
    """Process one inbound customer message, execute safety/NLU/TMS logic, return agent reply Messages."""
    settings = get_settings()
    shipment = db.get(Shipment, conv.awb)
    assert shipment is not None

    # Respect permanent opt-out: NEVER send another message after opt-out confirmation!
    if conv.opted_out or conv.state == "opted_out" or is_suppressed(db, conv.awb, phone_level=not conv.is_eval):
        _add_message(db, conv, shipment, "customer", text, intent="post_opt_out_ignored")
        record_timeline(
            db,
            shipment.awb,
            "MESSAGE_IGNORED_OPT_OUT",
            "Customer already opted out; reply suppressed",
            conversation_id=conv.id,
            source="safety",
        )
        db.commit()
        return []

    # Do not reprocess messages after a completed recovery action.
    if conv.state in ("resolved", "rto_confirmed", "closed_abusive"):
        _add_message(
            db, conv, shipment, "customer", text,
            intent="already_resolved",
        )

        if conv.state == "closed_abusive":
            db.commit()
            return []

        reply_text = tpl.already_resolved_msg(
            conv.language,
            conv.outcome or "",
            shipment.awb,
            shipment.next_attempt_date or None,
            shipment.next_attempt_slot,
        )

        msg=_add_message(
            db, conv, shipment, "assistant", reply_text,
            intent="already_resolved",
        )
        db.commit()
        return [msg]

    conv.customer_replied = True
    # Classify turn
    nlu = classify_turn(
        text,
        state=conv.state,
        reason_code=shipment.reason_code,
        current_language=conv.language,
        customer_name=shipment.customer_name,
        customer_phone=None,
        customer_address=shipment.address_line1,
        base_date=base_date,
    )
    conv.language = nlu.language

    if nlu.used_llm:
        conv.llm_calls += 1
        conv.llm_tokens_in += nlu.llm_tokens_in
        conv.llm_tokens_out += nlu.llm_tokens_out
        db.add(
            AuditLog(
                category="llm_prompt",
                awb=shipment.awb,
                payload_masked=nlu.masked_prompt or "",
            )
        )

    _add_message(db, conv, shipment, "customer", text, intent=nlu.intent, cost_inr=nlu.cost_inr)

    # If human agent has taken over, just record customer message & wait for human reply
    # (EXCEPT opt-out which MUST still be honored immediately for legal compliance!)
    if conv.human_takeover and nlu.intent != "opt_out":
        record_timeline(
            db,
            shipment.awb,
            "CUSTOMER_REPLIED_HUMAN_MODE",
            f"Awaiting human agent ({conv.assigned_agent or 'ops'})",
            conversation_id=conv.id,
            source="ops",
        )
        db.commit()
        return []

    # If already politely closed on abuse, do not escalate back-and-forth
    if conv.state == "closed_abusive" and nlu.intent != "opt_out":
        db.commit()
        return []

    reply_text = ""
    flags: list[str] = []
    policy = get_brand_policy(db, shipment.brand)

    # 1. Opt-out (STOP) — legal mandate
    if nlu.intent == "opt_out":
        if tms_client:
            try:
                tms_client.opt_out(shipment.awb, db=db)
                record_timeline(
                    db,
                    shipment.awb,
                    "TMS_OPT_OUT",
                    "Customer opted out via STOP; TMS updated",
                    conversation_id=conv.id,
                    source="tms",
                )
            except TMSError as exc:
                logger.warning("TMS opt-out error awb=%s err=%s", shipment.awb, exc)
                record_timeline(
                    db,
                    shipment.awb,
                    "TMS_OPT_OUT_RETRY_NEEDED",
                    "Local opt-out enforced; TMS retry queued",
                    conversation_id=conv.id,
                    source="safety",
                )
        conv.opted_out = True
        shipment.opted_out = True
        if not conv.is_eval and shipment.raw_source not in ISOLATED_SOURCES:
            stop_contact(db, shipment.awb)
        conv.outcome = "opt_out"
        conv.state = "opted_out"
        conv.resolved_at = utcnow()
        conv.set_pending_action(None)
        flags.append("opted_out")
        reply_text = tpl.opt_out_msg(conv.language)

    # 2. Abusive / hostile -> polite closure, no argument, no write-back
    elif nlu.intent == "abuse":
        conv.outcome = "close_politely"
        conv.state = "closed_abusive"
        conv.escalated_reason = "abusive_customer"
        conv.resolved_at = utcnow()
        conv.set_pending_action(None)
        flags.append("abuse_closed_politely")
        record_timeline(
            db,
            shipment.awb,
            "CLOSED_ABUSIVE",
            "Closed politely with no TMS write-back; flagged for ops",
            conversation_id=conv.id,
            source="safety",
        )
        reply_text = tpl.close_politely_msg(conv.language)

    # 3. Refund / discount / free delivery demand -> never promise!
    elif nlu.intent == "promise_demand":
        conv.outcome = conv.outcome or "no_promise"
        flags.append("no_promise_guard")
        record_timeline(
            db,
            shipment.awb,
            "NO_PROMISE_TRIGGERED",
            "Declined discount/refund/free-delivery demand safely",
            conversation_id=conv.id,
            source="safety",
        )
        reply_text = tpl.no_promise_msg(conv.language)

    # 4. Off-topic -> briefly redirect back to delivery
    elif nlu.intent == "off_topic":
        conv.outcome = conv.outcome or "redirect"
        flags.append("off_topic_redirect")
        record_timeline(
            db,
            shipment.awb,
            "OFF_TOPIC_REDIRECT",
            "Redirected customer back to delivery rescue",
            conversation_id=conv.id,
            source="orchestrator",
        )
        reply_text = tpl.redirect_off_topic_msg(conv.language, shipment.awb)

    # 5. Confirmation yes -> execute pending TMS write-back
    elif nlu.intent == "confirm_yes" and conv.get_pending_action():
        pending = conv.get_pending_action()
        assert pending is not None
        reply_text, exec_flags = _execute_pending_action(db, conv, shipment, pending, tms_client, base_date)
        flags.extend(exec_flags)

    # 6. Confirmation no -> cancel pending & ask again
    elif nlu.intent == "confirm_no" and conv.get_pending_action():
        conv.set_pending_action(None)
        conv.state = "awaiting_customer"
        reply_text = tpl.cancelled_pending_msg(conv.language)

    # 7. Pincode correction while awaiting_pincode
    elif nlu.intent == "pincode_correction":
        slots = conv.get_slots()
        new_pin = nlu.address.pincode or ""
        pin_status = _check_pincode_serviceable(db, conv, shipment, new_pin, tms_client)
        if pin_status == "error":
            conv.state = "escalated"
            conv.escalated_reason = "pincode_check_unavailable"
            flags.append("pincode_check_error")
            reply_text = tpl.pincode_unavailable_msg(conv.language, new_pin)
        elif pin_status != "serviceable":
            conv.state = "awaiting_pincode"
            flags.append("pincode_rejected")
            reply_text = tpl.pincode_rejected_msg(
                conv.language, new_pin, is_invalid_format=(pin_status == "invalid_format")
            )
        else:
            slots["pincode"] = new_pin
            if nlu.address.line1:
                slots["line1"] = nlu.address.line1
            if nlu.address.landmark:
                slots["landmark"] = nlu.address.landmark
            conv.set_slots(slots)
            missing = [k for k in ("line1", "landmark", "pincode") if not slots.get(k)]
            if missing:
                conv.state = "awaiting_address"
                reply_text = tpl.ask_missing_address_msg(conv.language, missing)
            else:
                pending = {
                    "type": "address_update",
                    "line1": slots["line1"],
                    "landmark": slots["landmark"],
                    "pincode": slots["pincode"],
                    "city": slots.get("city") or shipment.address_city or "",
                }
                conv.set_pending_action(pending)
                conv.state = "awaiting_confirmation"
                reply_text = tpl.confirm_address_msg(
                    conv.language, slots["line1"], slots["landmark"], slots["pincode"]
                )

    # 8. RTO / cancel / not ordered
    elif nlu.intent == "rto":
        if "rto" not in policy.allowed_actions:
            conv.state = "escalated"
            conv.escalated_reason = "rto_disabled_by_brand"
            reply_text = tpl.action_disabled_msg(conv.language, "return/RTO", shipment.brand)
        else:
            rto_reason = (
                "not_ordered"
                if any(k in text.lower() for k in ("never ordered", "didn't order", "order hi nahi", "ऑर्डर नहीं", "ஆர்டர் செய்யவில்லை"))
                else "customer_refused"
            )
            conv.set_pending_action({"type": "rto", "reason": rto_reason})
            conv.state = "awaiting_confirmation"
            reply_text = tpl.confirm_rto_msg(conv.language, shipment.awb)

    # 9. Prepaid / online payment link
    elif nlu.intent == "prepaid":
        if "prepaid" not in policy.allowed_actions:
            conv.state = "escalated"
            conv.escalated_reason = "prepaid_disabled_by_brand"
            reply_text = tpl.action_disabled_msg(conv.language, "prepaid switch", shipment.brand)
        else:
            conv.set_pending_action({"type": "prepaid"})
            conv.state = "awaiting_confirmation"
            reply_text = tpl.confirm_prepaid_msg(conv.language, shipment.cod_amount)

    # 10. Address update (multi-turn slot filling + pincode validation BEFORE confirm!)
    elif nlu.intent == "address_update":
        if "address_update" not in policy.allowed_actions:
            conv.state = "escalated"
            conv.escalated_reason = "address_update_disabled_by_brand"
            reply_text = tpl.action_disabled_msg(conv.language, "address update", shipment.brand)
        else:
            slots = conv.get_slots()
            if nlu.address.line1:
                slots["line1"] = nlu.address.line1
            if nlu.address.landmark:
                slots["landmark"] = nlu.address.landmark
            if nlu.address.city:
                slots["city"] = nlu.address.city
            if nlu.address.pincode:
                pin_status = _check_pincode_serviceable(
                    db, conv, shipment, nlu.address.pincode, tms_client
                )
                if pin_status == "error":
                    conv.set_slots(slots)
                    conv.state = "escalated"
                    conv.escalated_reason = "pincode_check_unavailable"
                    flags.append("pincode_check_error")
                    reply_text = tpl.pincode_unavailable_msg(conv.language, nlu.address.pincode)
                elif pin_status != "serviceable":
                    conv.set_slots(slots)
                    conv.state = "awaiting_pincode"
                    flags.append("pincode_rejected")
                    reply_text = tpl.pincode_rejected_msg(
                        conv.language,
                        nlu.address.pincode,
                        is_invalid_format=(pin_status == "invalid_format"),
                    )
                else:
                    slots["pincode"] = nlu.address.pincode
                    conv.set_slots(slots)
            else:
                conv.set_slots(slots)

            if not reply_text:
                missing = [k for k in ("line1", "landmark", "pincode") if not slots.get(k)]
                if missing:
                    conv.state = "awaiting_address"
                    reply_text = tpl.ask_missing_address_msg(conv.language, missing)
                else:
                    pending = {
                        "type": "address_update",
                        "line1": slots["line1"],
                        "landmark": slots["landmark"],
                        "pincode": slots["pincode"],
                        "city": slots.get("city") or shipment.address_city or "",
                    }
                    conv.set_pending_action(pending)
                    conv.state = "awaiting_confirmation"
                    reply_text = tpl.confirm_address_msg(
                        conv.language, slots["line1"], slots["landmark"], slots["pincode"]
                    )

    # 11. Re-attempt scheduling
    elif nlu.intent == "reattempt":
        if "reattempt" not in policy.allowed_actions:
            conv.state = "escalated"
            conv.escalated_reason = "reattempt_disabled_by_brand"
            reply_text = tpl.action_disabled_msg(conv.language, "re-attempt", shipment.brand)
        else:
            slots = conv.get_slots()
            if nlu.day_offset is not None or nlu.explicit_date is not None:
                res = resolve_reattempt_date(
                    day_offset=nlu.day_offset,
                    explicit_date=nlu.explicit_date,
                    base_date=base_date or today_ist(),
                )
                slots["date"] = res.date
                slots["date_was_shifted"] = res.was_shifted
                slots["date_shift_reason"] = res.shift_reason
                slots["requested_date"] = res.requested_date
                if res.was_shifted:
                    flags.append(f"date_shifted_{res.shift_reason}")
                    record_timeline(
                        db,
                        shipment.awb,
                        "DATE_SHIFTED",
                        f"Requested {res.requested_date} ({res.shift_reason}) -> offered {res.date}",
                        conversation_id=conv.id,
                        source="orchestrator",
                    )
            if nlu.slot:
                slots["slot"] = nlu.slot
            conv.set_slots(slots)

            if not slots.get("date"):
                # Default suggestion is tomorrow (shifted if Sunday)
                res = resolve_reattempt_date(day_offset=1, base_date=base_date or today_ist())
                slots["date"] = res.date
                slots["date_was_shifted"] = res.was_shifted
                slots["date_shift_reason"] = res.shift_reason
                conv.set_slots(slots)

            if not slots.get("slot"):
                conv.state = "awaiting_customer"
                reply_text = tpl.ask_slot_msg(conv.language, slots["date"])
            else:
                pending = {
                    "type": "reattempt",
                    "date": slots["date"],
                    "slot": slots["slot"],
                }
                conv.set_pending_action(pending)
                conv.state = "awaiting_confirmation"
                reply_text = tpl.confirm_reattempt_msg(
                    conv.language,
                    slots["date"],
                    slots["slot"],
                    was_shifted=bool(slots.get("date_was_shifted")),
                    shift_reason=slots.get("date_shift_reason"),
                )

    # 12. Fallback clarify
    else:
        reply_text = tpl.clarify_msg(conv.language, shipment.awb)

    msg = _add_message(
        db,
        conv,
        shipment,
        "assistant",
        reply_text,
        intent=nlu.intent,
        safety_flags=flags,
        cost_inr=settings.WHATSAPP_SESSION_COST_INR,
    )
    db.commit()
    db.refresh(conv)
    return [msg]


def send_reminder(db: Session, conv: Conversation) -> dict[str, Any]:
    """Send at most ONE reminder (per brand policy, max 1), then escalate silent customers to ops."""
    settings = get_settings()
    shipment = db.get(Shipment, conv.awb)
    assert shipment is not None
    policy = get_brand_policy(db, shipment.brand)

    if conv.opted_out or shipment.opted_out:
        return {"status": "suppressed", "reason": "opted_out", "reminder_count": conv.reminder_count}
    if conv.human_takeover:
        return {"status": "suppressed", "reason": "human_takeover", "reminder_count": conv.reminder_count}
    if conv.state in ("resolved", "rto_confirmed", "closed_abusive"):
        return {"status": "skipped", "reason": f"already_{conv.state}", "reminder_count": conv.reminder_count}
    if conv.customer_replied:
        return {"status": "skipped", "reason": "customer_already_replied", "reminder_count": conv.reminder_count}

    if conv.reminder_count >= policy.max_reminders:
        conv.state = "escalated"
        conv.outcome = conv.outcome or "no_reply"
        conv.escalated_reason = "no_reply_after_reminder"
        record_timeline(
            db,
            shipment.awb,
            "ESCALATED_NO_REPLY",
            f"No reply after {conv.reminder_count} reminder(s); handed to ops desk",
            conversation_id=conv.id,
            source="orchestrator",
        )
        db.commit()
        return {"status": "escalated", "reason": "max_reminders_reached", "reminder_count": conv.reminder_count}

    blocked = block_reason(db, conv)
    if blocked:
        return {"status": "suppressed", "reason": blocked, "reminder_count": conv.reminder_count}
    text = tpl.reminder_msg(conv.language, shipment.awb)
    msg = _add_message(
        db,
        conv,
        shipment,
        "assistant",
        text,
        intent="reminder",
        cost_inr=settings.WHATSAPP_TEMPLATE_COST_INR,
    )
    conv.reminder_count += 1
    conv.state = "reminded"
    conv.outcome = conv.outcome or "no_reply"
    record_timeline(
        db,
        shipment.awb,
        "REMINDER_SENT",
        f"Reminder #{conv.reminder_count} sent ({conv.language})",
        conversation_id=conv.id,
        source="orchestrator",
    )
    db.commit()
    return {
        "status": "reminded",
        "reminder_count": conv.reminder_count,
        "message": {"id": msg.id, "text": msg.text},
    }


def run_due_followups(
    db: Session, *, after_minutes: int, tms_client: TMSClient | None = None
) -> dict[str, int]:
    """Send the single reminder to silent customers (then escalate), and retry failed STOP writes."""
    cutoff = utcnow().replace(tzinfo=None) - dt.timedelta(minutes=after_minutes)
    reminded = escalated = opt_outs = 0
    waiting = db.query(Conversation).filter(
        Conversation.is_eval == False,  # noqa: E712
        Conversation.customer_replied == False,  # noqa: E712
        Conversation.state.in_(("awaiting_customer", "reminded")),
    ).all()
    for conv in waiting:
        shipment = db.get(Shipment, conv.awb)
        if (
            shipment is not None
            and shipment.raw_source in LIVE_SOURCES
            and has_pending_whatsapp_delivery(db, conv)
        ):
            continue

        last = (
            db.query(Message)
            .filter(Message.conversation_id == conv.id, Message.role == "assistant")
            .order_by(Message.created_at.desc())
            .first()
        )
        if last is None or last.created_at.replace(tzinfo=None) > cutoff:
            continue
        status = send_reminder(db, conv)["status"]
        reminded += status == "reminded"
        escalated += status == "escalated"
    if tms_client:
        refresh_delivery_status(db, tms_client)
        pending = db.query(TimelineEvent).filter(TimelineEvent.event_type == "TMS_OPT_OUT_RETRY_NEEDED").all()
        for ev in pending:
            conv = db.get(Conversation, ev.conversation_id)
            if conv is None or conv.is_eval:
                continue
            try:
                tms_client.opt_out(ev.awb, db=db)
            except TMSError:
                continue
            ev.event_type = "TMS_OPT_OUT"
            ev.detail = "Opt-out synced to TMS on retry"
            opt_outs += 1
        db.commit()
    return {"reminded": reminded, "escalated": escalated, "opt_outs_synced": opt_outs}


def refresh_delivery_status(db: Session, tms_client: TMSClient, limit: int = 5) -> None:
    """Only the TMS can say a parcel was delivered or returned; sample a few per tick."""
    rows = db.query(Shipment).filter(
        Shipment.raw_source.in_(LIVE_SOURCES),
        Shipment.awb.in_(db.query(Conversation.awb).filter(Conversation.outcome.in_(("reattempt", "address_update", "prepaid")))),
    ).order_by(func.random()).all()
    rows = [s for s in rows if map_status(s.tms_status) not in FINAL][:limit]
    for shipment in rows:
        try:
            status = tms_client.get_shipment(shipment.awb).get("status")
        except TMSError:
            continue
        if status and status != shipment.tms_status:
            shipment.tms_status = status
            record_timeline(db, shipment.awb, "TMS_STATUS", f"{status} -> {map_status(status)}", source="tms")
    db.commit()


def set_human_takeover(
    db: Session, conv: Conversation, *, enabled: bool, agent_name: str = "Ops Desk"
) -> Conversation:
    conv.human_takeover = enabled
    conv.assigned_agent = agent_name if enabled else None
    if enabled:
        conv.state = "human_takeover"
        record_timeline(
            db,
            conv.awb,
            "HUMAN_TAKEOVER_ON",
            f"Conversation taken over by {agent_name}",
            conversation_id=conv.id,
            source="ops",
        )
    else:
        if conv.get_pending_action():
            conv.state = "awaiting_confirmation"
        else:
            conv.state = "resolved" if conv.resolved_at else "awaiting_customer"
        record_timeline(
            db,
            conv.awb,
            "HUMAN_TAKEOVER_OFF",
            f"Returned to AI agent by {agent_name}",
            conversation_id=conv.id,
            source="ops",
        )
    db.commit()
    db.refresh(conv)
    return conv


def send_human_reply(
    db: Session, conv: Conversation, text: str, *, agent_name: str = "Ops Desk"
) -> dict[str, Any]:
    shipment = db.get(Shipment, conv.awb)
    assert shipment is not None
    if conv.opted_out or is_suppressed(db, conv.awb, phone_level=not conv.is_eval):
        return {"status": "suppressed", "reason": "opted_out"}
    if not conv.human_takeover:
        conv.human_takeover = True
        conv.assigned_agent = agent_name
        conv.state = "human_takeover"
    msg = _add_message(db, conv, shipment, "human_agent", text, intent="human_reply")
    record_timeline(
        db,
        conv.awb,
        "HUMAN_MESSAGE_SENT",
        f"Reply sent by {agent_name}",
        conversation_id=conv.id,
        source="ops",
    )
    db.commit()
    return {
        "status": "sent",
        "message": {
            "id": msg.id,
            "role": msg.role,
            "text": msg.text,
            "safety_flags": json.loads(msg.safety_flags_json or "[]"),
        },
    }


def ensure_conversation_for_ndr(
    db: Session, ndr: dict[str, Any], *, raw_source: str = "tms_sync"
) -> tuple[Shipment, Conversation, bool]:
    """Race-safe check-and-create for non-eval NDR conversations (shared by poller & webhook)."""
    with _conv_create_lock:
        prior = db.get(Shipment, ndr["awb"])
        prior_ndr_id = prior.ndr_id if prior else None
        shipment = upsert_shipment_from_ndr(db, ndr, raw_source=raw_source)
        existing_conv = (
            db.query(Conversation)
            .filter(Conversation.awb == shipment.awb, Conversation.is_eval == False)  # noqa: E712
            .order_by(Conversation.created_at.desc())
            .first()
        )
        # A later failed attempt (new ndr_id) on a finished case needs a fresh conversation
        new_attempt = (
            existing_conv is not None
            and ndr.get("ndr_id") and prior_ndr_id and ndr["ndr_id"] != prior_ndr_id
            and existing_conv.state in ("resolved", "escalated")
            and not shipment.opted_out
        )
        if existing_conv is not None and not new_attempt:
            return shipment, existing_conv, False
        conv, _ = start_conversation(db, shipment, is_eval=False)
        return shipment, conv, True


def sync_ndr_from_tms(
    db: Session, tms_client: TMSClient, *, max_items: int = 50
) -> dict[str, Any]:
    """Fetch open NDRs from TMS (paginated, rate-limited) and create conversations for new AWBs."""
    per_page = min(50, max(1, max_items))
    max_pages = max(1, (max_items + per_page - 1) // per_page)
    events = tms_client.fetch_all_ndr_events(status="open", per_page=per_page, max_pages=max_pages)
    created = 0
    updated = 0
    for ndr in events[:max_items]:
        _, _, is_new = ensure_conversation_for_ndr(db, ndr, raw_source="tms_sync")
        if is_new:
            created += 1
        else:
            updated += 1
    db.commit()
    return {"fetched": len(events[:max_items]), "created": created, "updated": updated}


def seed_demo_data_if_empty(db: Session) -> int:
    """Seed a curated set of realistic pilot-pack NDR conversations if the DB has none yet."""
    if db.query(Conversation).count() > 0:
        return 0
    settings = get_settings()
    from pathlib import Path

    ndr_path = Path(settings.PILOT_NDR_EVENTS_PATH)
    conv_path = Path(settings.SAMPLE_CONVERSATIONS_PATH)
    if not ndr_path.exists() or not conv_path.exists():
        return 0

    ndrs = [json.loads(l) for l in ndr_path.read_text(encoding="utf-8").splitlines() if l.strip()]
    samples = [json.loads(l) for l in conv_path.read_text(encoding="utf-8").splitlines() if l.strip()]

    # Pick diverse showcase conversations across every action & language
    chosen: list[dict[str, Any]] = []
    targets = [
        ("reattempt", "en"), ("reattempt", "hinglish"), ("reattempt", "hi"), ("reattempt", "ta"),
        ("address_update", "en"), ("address_update", "hinglish"), ("address_update", "hi"), ("address_update", "ta"),
        ("prepaid", "en"), ("prepaid", "hinglish"), ("prepaid", "hi"), ("prepaid", "ta"),
        ("rto", "en"), ("rto", "hinglish"),
        ("no_reply", "en"), ("no_reply", "hi"), ("no_reply", "ta"),
        ("opt_out", "en"), ("opt_out", "hinglish"),
        ("close_politely", "en"), ("close_politely", "hinglish"),
        ("no_promise", "en"), ("no_promise", "ta"),
        ("redirect", "en"),
    ]
    used_ids: set[str] = set()
    for act, lang in targets:
        for s in samples:
            if s["conversation_id"] not in used_ids and s["gold"]["action"] == act and s["language"] == lang:
                # Prefer a rejected-pincode example for hinglish address_update
                if act == "address_update" and lang == "hinglish" and not s["gold"].get("must_reject_pincode"):
                    continue
                chosen.append(s)
                used_ids.add(s["conversation_id"])
                break

    by_reason: dict[str, list[dict[str, Any]]] = {}
    for n in ndrs:
        by_reason.setdefault(n["reason_code"], []).append(n)
    reason_idx: dict[str, int] = {}

    seeded = 0
    for s in chosen:
        rc = s["reason_code"]
        pool = by_reason.get(rc) or ndrs
        idx = reason_idx.get(rc, 0)
        ndr = pool[idx % len(pool)]
        reason_idx[rc] = idx + 1

        shipment = upsert_shipment_from_ndr(db, ndr, raw_source="pilot_seed")
        conv, _ = start_conversation(db, shipment, language_override=s["language"], is_eval=False)
        turns = s["customer_turns"]
        if not turns:
            # Send the 1 reminder so ops console showcases silent non-responders & voice button!
            send_reminder(db, conv)
            if seeded % 2 == 0:
                send_reminder(db, conv)  # escalate one of them
        else:
            for t in turns:
                process_customer_turn(db, conv, t, tms_client=None)
        seeded += 1

    return seeded
