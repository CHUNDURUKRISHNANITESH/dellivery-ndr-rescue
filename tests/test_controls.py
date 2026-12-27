import datetime as dt
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet

from app import outbound
from app.agent import _add_message, dispatch_queued, process_customer_turn, run_due_followups, start_conversation, upsert_shipment_from_ndr
from app.config import get_settings
from app.db import Message, TimelineEvent, WhatsAppDelivery
from app.sla import SlaRecord
from sqlalchemy.exc import IntegrityError


def _make_ndr(awb: str, phone: str, *, brand: str = "Wakefit") -> dict:
    return {
        "ndr_id": f"NDR_{awb}",
        "awb": awb,
        "brand": brand,
        "reason_code": "CUSTOMER_NOT_REACHABLE",
        "courier_remark": "Phone switched off",
        "attempt_no": 1,
        "payment_mode": "COD",
        "cod_amount": 799,
        "customer": {"name": "Test Customer", "phone": phone, "preferred_language": "en"},
        "address": {"line1": "24 MG Road", "city": "Bengaluru", "pincode": "560001"},
        "items": [{"sku": "SKU1", "name": "Earbuds", "qty": 1}],
    }


def test_quiet_hours_ist():
    at = lambda h: dt.datetime(2026, 12, 28, h, tzinfo=outbound.IST)
    assert outbound.in_quiet_hours(at(22)) and outbound.in_quiet_hours(at(8))
    assert not outbound.in_quiet_hours(at(9)) and not outbound.in_quiet_hours(at(20))


def test_dry_run_is_default():
    assert type(get_settings()).model_fields["DRY_RUN"].default is True


def test_eval_stop_does_not_block_live_shipment_same_phone(isolated_db):
    shared_phone = "9167021521"
    # New eval shipments must not register contacts or poison live shipments
    eval_ship = upsert_shipment_from_ndr(isolated_db, _make_ndr("DLVEVAL1", shared_phone), raw_source="eval")
    assert isolated_db.get(outbound.Contact, "DLVEVAL1") is None
    eval_conv, eval_msgs = start_conversation(isolated_db, eval_ship, is_eval=True)
    assert len(eval_msgs) == 1
    process_customer_turn(isolated_db, eval_conv, "STOP", tms_client=None)
    assert eval_conv.opted_out is True
    assert eval_ship.opted_out is True

    # Also simulate a legacy DB record where an eval shipment already had a Contact row
    outbound.remember_contact(isolated_db, "DLVEVAL1", shared_phone)
    isolated_db.commit()

    live_ship = upsert_shipment_from_ndr(isolated_db, _make_ndr("DLVLIVE1", shared_phone), raw_source="tms_live")
    live_conv, live_msgs = start_conversation(isolated_db, live_ship, is_eval=False)
    assert live_conv.state == "awaiting_customer"
    assert live_conv.opted_out is False
    assert len(live_msgs) == 1


def test_pilot_seed_stop_does_not_block_live_shipment_same_phone(isolated_db):
    shared_phone = "9167021522"
    seed_ship = upsert_shipment_from_ndr(isolated_db, _make_ndr("DLVSEED1", shared_phone), raw_source="pilot_seed")
    assert isolated_db.get(outbound.Contact, "DLVSEED1") is None
    seed_conv, _ = start_conversation(isolated_db, seed_ship, is_eval=False)
    process_customer_turn(isolated_db, seed_conv, "STOP", tms_client=None)
    assert seed_ship.opted_out is True

    # Simulate a legacy Contact row on the pilot_seed shipment with opted_out=True
    outbound.remember_contact(isolated_db, "DLVSEED1", shared_phone)
    outbound.stop_contact(isolated_db, "DLVSEED1")
    isolated_db.commit()

    live_ship = upsert_shipment_from_ndr(isolated_db, _make_ndr("DLVLIVE2", shared_phone), raw_source="tms_sync")
    assert outbound.is_suppressed(isolated_db, "DLVLIVE2", phone_level=True) is False
    live_conv, _ = start_conversation(isolated_db, live_ship, is_eval=False)
    assert live_conv.state == "queued"
    assert live_conv.opted_out is False


def test_live_stop_blocks_other_live_shipment_and_logs_timeline(isolated_db):
    shared_phone = "9876543210"
    ship_a = upsert_shipment_from_ndr(isolated_db, _make_ndr("DLVLIVEA", shared_phone), raw_source="tms_live")
    conv_a, msgs_a = start_conversation(isolated_db, ship_a, is_eval=False)
    assert len(msgs_a) == 1

    process_customer_turn(isolated_db, conv_a, "STOP", tms_client=None)
    assert conv_a.opted_out is True
    assert ship_a.opted_out is True
    assert isolated_db.get(outbound.Contact, "DLVLIVEA").opted_out is True

    ship_b = upsert_shipment_from_ndr(isolated_db, _make_ndr("DLVLIVEB", shared_phone), raw_source="tms_live")
    conv_b, msgs_b = start_conversation(isolated_db, ship_b, is_eval=False)
    assert conv_b.state == "opted_out"
    assert conv_b.opted_out is True
    assert msgs_b == []

    events_b = (
        isolated_db.query(TimelineEvent)
        .filter(TimelineEvent.awb == "DLVLIVEB", TimelineEvent.event_type == "SUPPRESSED_OPT_OUT")
        .all()
    )
    assert len(events_b) == 1
    assert events_b[0].conversation_id == conv_b.id
    assert events_b[0].source == "safety"

    # Also verify tms_sync shipments are suppressed immediately and logged
    ship_c = upsert_shipment_from_ndr(isolated_db, _make_ndr("DLVLIVEC", shared_phone), raw_source="tms_sync")
    conv_c, msgs_c = start_conversation(isolated_db, ship_c, is_eval=False)
    assert conv_c.state == "opted_out"
    assert conv_c.opted_out is True
    assert msgs_c == []
    events_c = (
        isolated_db.query(TimelineEvent)
        .filter(TimelineEvent.awb == "DLVLIVEC", TimelineEvent.event_type == "SUPPRESSED_OPT_OUT")
        .all()
    )
    assert len(events_c) == 1


def test_eval_conversation_still_respects_own_stop(isolated_db):
    eval_ship = upsert_shipment_from_ndr(isolated_db, _make_ndr("DLVEVALOWN", "9988776655"), raw_source="eval")
    conv, msgs = start_conversation(isolated_db, eval_ship, is_eval=True)
    assert len(msgs) == 1

    stop_replies = process_customer_turn(isolated_db, conv, "STOP", tms_client=None)
    assert len(stop_replies) == 1
    assert conv.state == "opted_out"
    assert conv.opted_out is True
    assert eval_ship.opted_out is True

    # Follow-up message after STOP must produce no reply
    followup_replies = process_customer_turn(isolated_db, conv, "Deliver tomorrow morning", tms_client=None)
    assert followup_replies == []

    # Starting another eval conversation for the same opted-out AWB stays suppressed and logs timeline
    conv2, msgs2 = start_conversation(isolated_db, eval_ship, is_eval=True)
    assert conv2.state == "opted_out"
    assert conv2.opted_out is True
    assert msgs2 == []
    events = (
        isolated_db.query(TimelineEvent)
        .filter(
            TimelineEvent.awb == "DLVEVALOWN",
            TimelineEvent.conversation_id == conv2.id,
            TimelineEvent.event_type == "SUPPRESSED_OPT_OUT",
        )
        .all()
    )
    assert len(events) == 1


def test_queued_dispatch_logs_suppressed_opt_out(isolated_db):
    shared_phone = "9123456789"
    ship_a = upsert_shipment_from_ndr(isolated_db, _make_ndr("DLVQ1", shared_phone), raw_source="tms_sync")
    ship_b = upsert_shipment_from_ndr(isolated_db, _make_ndr("DLVQ2", shared_phone), raw_source="tms_sync")
    start_conversation(isolated_db, ship_a, is_eval=False)
    conv_b, _ = start_conversation(isolated_db, ship_b, is_eval=False)
    assert conv_b.state == "queued"

    ship_a.opted_out = True
    outbound.stop_contact(isolated_db, "DLVQ1")
    isolated_db.commit()

    dispatch_queued(isolated_db)
    isolated_db.refresh(conv_b)
    assert conv_b.state == "opted_out"
    assert conv_b.opted_out is True
    events = (
        isolated_db.query(TimelineEvent)
        .filter(TimelineEvent.awb == "DLVQ2", TimelineEvent.event_type == "SUPPRESSED_OPT_OUT")
        .all()
    )
    assert len(events) == 1


def test_orphan_opted_out_contact_fails_closed(isolated_db):
    shared_phone = "9000001111"
    outbound.remember_contact(isolated_db, "DLVORPHAN", shared_phone)
    outbound.stop_contact(isolated_db, "DLVORPHAN")
    isolated_db.commit()

    upsert_shipment_from_ndr(isolated_db, _make_ndr("DLVLIVEORPH", shared_phone), raw_source="tms_sync")
    assert outbound.is_suppressed(isolated_db, "DLVLIVEORPH", phone_level=True) is True


def test_live_ingestion_encrypts_contact_and_can_decrypt(isolated_db, monkeypatch):
    key = Fernet.generate_key().decode("ascii")
    monkeypatch.setattr(
        outbound,
        "get_settings",
        lambda: SimpleNamespace(
            PHONE_HASH_SALT="test-salt",
            WHATSAPP_PHONE_ENCRYPTION_KEY=key,
        ),
    )

    ship = upsert_shipment_from_ndr(
        isolated_db,
        _make_ndr("DLVCRYPT1", "+91 9876543210"),
        raw_source="tms_sync",
    )

    encrypted_row = isolated_db.get(outbound.EncryptedContact, ship.awb)
    assert encrypted_row is not None
    assert "9876543210" not in encrypted_row.encrypted_phone
    assert outbound.get_encrypted_contact_phone(isolated_db, ship.awb) == "9876543210"


def test_simulator_source_does_not_store_encrypted_contact(isolated_db):
    ship = upsert_shipment_from_ndr(
        isolated_db,
        _make_ndr("DLVSIMCRYPT", "9876543210"),
        raw_source="tms_live",
    )

    assert isolated_db.get(outbound.EncryptedContact, ship.awb) is None


def test_encrypted_contact_decryption_fails_closed(isolated_db, monkeypatch):
    key = Fernet.generate_key().decode("ascii")
    monkeypatch.setattr(
        outbound,
        "get_settings",
        lambda: SimpleNamespace(
            PHONE_HASH_SALT="test-salt",
            WHATSAPP_PHONE_ENCRYPTION_KEY=key,
        ),
    )

    ship = upsert_shipment_from_ndr(
        isolated_db,
        _make_ndr("DLVCRYPT2", "9876543210"),
        raw_source="tms_sync",
    )

    encrypted_row = isolated_db.get(outbound.EncryptedContact, ship.awb)
    encrypted_row.encrypted_phone = "invalid-ciphertext"
    isolated_db.flush()

    with pytest.raises(RuntimeError, match="decryption failed"):
        outbound.get_encrypted_contact_phone(isolated_db, ship.awb)


def test_encrypted_contact_requires_encryption_key(isolated_db, monkeypatch):
    monkeypatch.setattr(
        outbound,
        "get_settings",
        lambda: SimpleNamespace(
            PHONE_HASH_SALT="test-salt",
            WHATSAPP_PHONE_ENCRYPTION_KEY="",
        ),
    )

    with pytest.raises(RuntimeError, match="not configured"):
        outbound.remember_encrypted_contact(
            isolated_db, "DLVNOCRYPTKEY", "9876543210"
        )


def test_encrypted_contact_rejects_invalid_decrypted_phone(isolated_db, monkeypatch):
    key = Fernet.generate_key().decode("ascii")
    monkeypatch.setattr(
        outbound,
        "get_settings",
        lambda: SimpleNamespace(
            PHONE_HASH_SALT="test-salt",
            WHATSAPP_PHONE_ENCRYPTION_KEY=key,
        ),
    )

    ship = upsert_shipment_from_ndr(
        isolated_db,
        _make_ndr("DLVCRYPTINVALID", "9876543210"),
        raw_source="tms_sync",
    )

    encrypted_row = isolated_db.get(outbound.EncryptedContact, ship.awb)
    encrypted_row.encrypted_phone = (
        Fernet(key.encode("ascii")).encrypt(b"12345").decode("ascii")
    )
    isolated_db.flush()

    with pytest.raises(RuntimeError, match="Stored WhatsApp phone is invalid"):
        outbound.get_encrypted_contact_phone(isolated_db, ship.awb)


def test_whatsapp_delivery_record_creation(isolated_db):
    shipment = upsert_shipment_from_ndr(
        isolated_db,
        _make_ndr("DLVWATEST1", "9876543210"),
        raw_source="tms_live",
    )
    conversation, messages = start_conversation(
        isolated_db, shipment, is_eval=False
    )
    isolated_db.flush()

    delivery = WhatsAppDelivery(
        message_id=messages[0].id,
        conversation_id=conversation.id,
        direction="outbound",
        provider_message_id="wamid.test.creation",
        status="sent",
    )
    isolated_db.add(delivery)
    isolated_db.commit()

    saved = isolated_db.query(WhatsAppDelivery).filter_by(
        provider_message_id="wamid.test.creation"
    ).one()

    assert saved.conversation_id == conversation.id
    assert saved.message_id == messages[0].id
    assert saved.provider == "meta"
    assert saved.direction == "outbound"
    assert saved.status == "sent"


def test_whatsapp_delivery_rejects_duplicate_provider_message_id(isolated_db):
    shipment = upsert_shipment_from_ndr(
        isolated_db,
        _make_ndr("DLVWATEST2", "9876543211"),
        raw_source="tms_live",
    )
    conversation, _ = start_conversation(
        isolated_db, shipment, is_eval=False
    )

    isolated_db.add(WhatsAppDelivery(
        conversation_id=conversation.id,
        direction="outbound",
        provider_message_id="wamid.test.duplicate",
    ))
    isolated_db.commit()

    isolated_db.add(WhatsAppDelivery(
        conversation_id=conversation.id,
        direction="outbound",
        provider_message_id="wamid.test.duplicate",
    ))

    with pytest.raises(IntegrityError):
        isolated_db.commit()

    isolated_db.rollback()


def test_whatsapp_delivery_rejects_duplicate_provider_event_id(isolated_db):
    shipment = upsert_shipment_from_ndr(
        isolated_db,
        _make_ndr("DLVWATEST3", "9876543212"),
        raw_source="tms_live",
    )
    conversation, _ = start_conversation(
        isolated_db, shipment, is_eval=False
    )

    isolated_db.add(WhatsAppDelivery(
        conversation_id=conversation.id,
        direction="inbound",
        provider_event_id="event.test.duplicate",
        status="received",
    ))
    isolated_db.commit()

    isolated_db.add(WhatsAppDelivery(
        conversation_id=conversation.id,
        direction="inbound",
        provider_event_id="event.test.duplicate",
        status="received",
    ))

    with pytest.raises(IntegrityError):
        isolated_db.commit()

    isolated_db.rollback()


def test_whatsapp_delivery_rejects_unknown_conversation(isolated_db):
    isolated_db.add(WhatsAppDelivery(
        conversation_id="conversation-does-not-exist",
        direction="inbound",
        status="received",
    ))

    with pytest.raises(IntegrityError):
        isolated_db.commit()

    isolated_db.rollback()


def test_whatsapp_delivery_rejects_unknown_message(isolated_db):
    shipment = upsert_shipment_from_ndr(
        isolated_db,
        _make_ndr("DLVWATEST4", "9876543213"),
        raw_source="tms_live",
    )
    conversation, _ = start_conversation(
        isolated_db, shipment, is_eval=False
    )

    isolated_db.add(WhatsAppDelivery(
        message_id=999999999,
        conversation_id=conversation.id,
        direction="outbound",
    ))

    with pytest.raises(IntegrityError):
        isolated_db.commit()

    isolated_db.rollback()



def test_queue_whatsapp_message_for_live_assistant_reply(isolated_db):
    shipment = upsert_shipment_from_ndr(
        isolated_db,
        _make_ndr("DLVQUEUE1", "9876543220"),
        raw_source="tms_sync",
    )
    conversation, _ = start_conversation(
        isolated_db, shipment, is_eval=False
    )

    message = _add_message(
        isolated_db,
        conversation,
        shipment,
        "assistant",
        "Your delivery has been scheduled.",
        intent="delivery_update",
    )
    isolated_db.flush()

    first = outbound.queue_whatsapp_message(
        isolated_db, conversation, message
    )
    second = outbound.queue_whatsapp_message(
        isolated_db, conversation, message
    )

    assert first is not None
    assert second is not None
    assert first.id == second.id
    assert first.message_id == message.id
    assert first.conversation_id == conversation.id
    assert first.provider == "meta"
    assert first.direction == "outbound"
    assert first.status == "queued"

    records = isolated_db.query(WhatsAppDelivery).filter_by(
        message_id=message.id,
        direction="outbound",
    ).all()
    assert len(records) == 1


def test_queue_whatsapp_message_excludes_customer_and_simulator_messages(isolated_db):
    live_shipment = upsert_shipment_from_ndr(
        isolated_db,
        _make_ndr("DLVQUEUE2", "9876543221"),
        raw_source="tms_sync",
    )
    live_conversation, _ = start_conversation(
        isolated_db, live_shipment, is_eval=False
    )

    customer_message = _add_message(
        isolated_db,
        live_conversation,
        live_shipment,
        "customer",
        "Where is my order?",
    )
    assert outbound.queue_whatsapp_message(
        isolated_db, live_conversation, customer_message
    ) is None

    simulator_shipment = upsert_shipment_from_ndr(
        isolated_db,
        _make_ndr("DLVQUEUE3", "9876543222"),
        raw_source="tms_live",
    )
    simulator_conversation, simulator_messages = start_conversation(
        isolated_db, simulator_shipment, is_eval=False
    )

    assert simulator_messages
    assert outbound.queue_whatsapp_message(
        isolated_db,
        simulator_conversation,
        simulator_messages[0],
    ) is None

    assert isolated_db.query(WhatsAppDelivery).count() == 0

@pytest.mark.parametrize("status", ["queued", "sending", "unknown"])
def test_pending_whatsapp_delivery_detects_unresolved_statuses(isolated_db, status):
    shipment = upsert_shipment_from_ndr(
        isolated_db,
        _make_ndr("DLVPEND1", "9876543230"),
        raw_source="tms_sync",
    )
    conversation, _ = start_conversation(
        isolated_db, shipment, is_eval=False
    )
    message = _add_message(
        isolated_db, conversation, shipment, "assistant",
        "Reminder message", intent="reminder",
    )
    isolated_db.flush()

    delivery = outbound.queue_whatsapp_message(
        isolated_db, conversation, message
    )
    delivery.status = status
    isolated_db.flush()

    assert outbound.has_pending_whatsapp_delivery(
        isolated_db, conversation
    ) is True


@pytest.mark.parametrize("status", ["sent", "delivered", "read", "failed"])
def test_pending_whatsapp_delivery_ignores_completed_statuses(isolated_db, status):
    shipment = upsert_shipment_from_ndr(
        isolated_db,
        _make_ndr("DLVPEND2", "9876543231"),
        raw_source="tms_sync",
    )
    conversation, _ = start_conversation(
        isolated_db, shipment, is_eval=False
    )
    message = _add_message(
        isolated_db, conversation, shipment, "assistant",
        "Opening message", intent="opening",
    )
    isolated_db.flush()

    delivery = outbound.queue_whatsapp_message(
        isolated_db, conversation, message
    )
    delivery.status = status
    isolated_db.flush()

    assert outbound.has_pending_whatsapp_delivery(
        isolated_db, conversation
    ) is False


def test_pending_whatsapp_delivery_is_scoped_to_conversation(isolated_db):
    shipment_a = upsert_shipment_from_ndr(
        isolated_db,
        _make_ndr("DLVPEND3A", "9876543232"),
        raw_source="tms_sync",
    )
    conversation_a, _ = start_conversation(
        isolated_db, shipment_a, is_eval=False
    )

    shipment_b = upsert_shipment_from_ndr(
        isolated_db,
        _make_ndr("DLVPEND3B", "9876543233"),
        raw_source="tms_sync",
    )
    conversation_b, _ = start_conversation(
        isolated_db, shipment_b, is_eval=False
    )

    message_b = _add_message(
        isolated_db, conversation_b, shipment_b, "assistant",
        "Reminder message", intent="reminder",
    )
    isolated_db.flush()

    outbound.queue_whatsapp_message(
        isolated_db, conversation_b, message_b
    )

    assert outbound.has_pending_whatsapp_delivery(
        isolated_db, conversation_a
    ) is False
    assert outbound.has_pending_whatsapp_delivery(
        isolated_db, conversation_b
    ) is True

def test_followup_skips_live_conversation_with_pending_whatsapp_reminder(isolated_db):
    shipment = upsert_shipment_from_ndr(
        isolated_db,
        _make_ndr("DLVFUP1", "9876543240"),
        raw_source="tms_sync",
    )
    conversation, _ = start_conversation(
        isolated_db, shipment, is_eval=False
    )

    message = _add_message(
        isolated_db,
        conversation,
        shipment,
        "assistant",
        "Reminder message",
        intent="reminder",
    )
    message.created_at = dt.datetime(2026, 1, 1)
    isolated_db.flush()

    delivery = outbound.queue_whatsapp_message(
        isolated_db, conversation, message
    )
    assert delivery is not None
    assert delivery.status == "queued"

    result = run_due_followups(isolated_db, after_minutes=1)

    isolated_db.refresh(conversation)
    assert result["reminded"] == 0
    assert result["escalated"] == 0
    assert conversation.reminder_count == 0
    assert conversation.state == "queued"
    assert delivery.status == "queued"
    assert isolated_db.query(WhatsAppDelivery).count() == 1

def test_followup_keeps_simulator_reminder_behavior(isolated_db):
    shipment = upsert_shipment_from_ndr(
        isolated_db,
        _make_ndr("DLVFUP2", "9876543241"),
        raw_source="tms_live",
    )
    conversation, messages = start_conversation(
        isolated_db, shipment, is_eval=False
    )
    assert messages

    messages[-1].created_at = dt.datetime(2026, 1, 1)
    isolated_db.flush()

    result = run_due_followups(isolated_db, after_minutes=1)

    isolated_db.refresh(conversation)
    assert result["reminded"] == 1
    assert result["escalated"] == 0
    assert conversation.reminder_count == 1
    assert conversation.state == "reminded"
    assert isolated_db.query(WhatsAppDelivery).count() == 0

def test_dispatch_queues_live_opening_once_across_scheduler_ticks(
    isolated_db, monkeypatch
):
    shipment = upsert_shipment_from_ndr(
        isolated_db,
        _make_ndr("DLVOPENQUEUE1", "9876543230"),
        raw_source="tms_sync",
    )
    conversation, messages = start_conversation(
        isolated_db, shipment, is_eval=False
    )

    assert messages == []
    assert conversation.state == "queued"

    # Allow this isolated test through the dispatch safety check.
    # No provider request is made.
    monkeypatch.setattr(
        "app.agent.block_reason",
        lambda *args, **kwargs: None,
    )

    first_count = dispatch_queued(isolated_db)
    second_count = dispatch_queued(isolated_db)

    assert first_count == 1
    assert second_count == 0

    opening_messages = (
        isolated_db.query(Message)
        .filter_by(
            conversation_id=conversation.id,
            intent="opening",
            role="assistant",
        )
        .all()
    )
    assert len(opening_messages) == 1

    deliveries = (
        isolated_db.query(WhatsAppDelivery)
        .filter_by(
            conversation_id=conversation.id,
            direction="outbound",
        )
        .all()
    )
    assert len(deliveries) == 1
    assert deliveries[0].message_id == opening_messages[0].id
    assert deliveries[0].status == "queued"

    isolated_db.refresh(conversation)
    assert conversation.state == "queued"

    sla_record = isolated_db.get(SlaRecord, conversation.id)
    assert sla_record is not None
    assert sla_record.met is None

    queued_events = (
        isolated_db.query(TimelineEvent)
        .filter_by(
            conversation_id=conversation.id,
            event_type="OUTBOUND_OPENING_QUEUED",
        )
        .all()
    )
    sent_events = (
        isolated_db.query(TimelineEvent)
        .filter_by(
            conversation_id=conversation.id,
            event_type="OUTBOUND_OPENING_SENT",
        )
        .all()
    )
    assert len(queued_events) == 1
    assert len(sent_events) == 0


def test_short_phone_skips_encrypted_contact_and_block_reason_fails_closed(
    isolated_db, monkeypatch
):
    key = Fernet.generate_key().decode("ascii")
    monkeypatch.setattr(
        outbound,
        "get_settings",
        lambda: SimpleNamespace(
            PHONE_HASH_SALT="test-salt",
            WHATSAPP_PHONE_ENCRYPTION_KEY=key,
            DRY_RUN=False,
            LIVE_ALLOWLIST="",
            QUIET_HOURS_START=21,
            QUIET_HOURS_END=9,
            MESSAGES_PER_MINUTE=100,
            BRAND_MESSAGES_PER_MINUTE=40,
            BRAND_QUOTAS={},
            MAX_ACTIVE_CONVERSATIONS=2000,
        ),
    )

    ship = upsert_shipment_from_ndr(
        isolated_db,
        _make_ndr("DLVSHORTPHONE", "12345"),
        raw_source="tms_sync",
    )
    assert isolated_db.get(outbound.Contact, ship.awb) is not None
    assert isolated_db.get(outbound.EncryptedContact, ship.awb) is None

    conv, _ = start_conversation(isolated_db, ship, is_eval=False)
    assert outbound.block_reason(isolated_db, conv, opening=True) == "no_encrypted_contact_record"


def test_block_reason_counts_queued_provider_openings_toward_max_active(
    isolated_db, monkeypatch
):
    key = Fernet.generate_key().decode("ascii")
    settings = SimpleNamespace(
        PHONE_HASH_SALT="test-salt",
        WHATSAPP_PHONE_ENCRYPTION_KEY=key,
        DRY_RUN=False,
        LIVE_ALLOWLIST="",
        QUIET_HOURS_START=21,
        QUIET_HOURS_END=9,
        MESSAGES_PER_MINUTE=100,
        BRAND_MESSAGES_PER_MINUTE=40,
        BRAND_QUOTAS={},
        MAX_ACTIVE_CONVERSATIONS=1,
    )
    monkeypatch.setattr(outbound, "get_settings", lambda: settings)
    monkeypatch.setattr(outbound, "in_quiet_hours", lambda *args, **kwargs: False)

    ship_a = upsert_shipment_from_ndr(
        isolated_db, _make_ndr("DLVMAXA", "9876543250"), raw_source="tms_sync"
    )
    conv_a, _ = start_conversation(isolated_db, ship_a, is_eval=False)
    assert dispatch_queued(isolated_db) == 1
    isolated_db.refresh(conv_a)
    assert conv_a.state == "queued"

    ship_b = upsert_shipment_from_ndr(
        isolated_db, _make_ndr("DLVMAXB", "9876543251"), raw_source="tms_sync"
    )
    conv_b, _ = start_conversation(isolated_db, ship_b, is_eval=False)
    assert outbound.block_reason(isolated_db, conv_b, opening=True) == "max_active"


def test_dispatch_queued_keeps_provider_queued_sla_pending_across_dry_run(
    isolated_db, monkeypatch
):
    ship = upsert_shipment_from_ndr(
        isolated_db, _make_ndr("DLVSLAQUEUED", "9876543252"), raw_source="tms_sync"
    )
    conv, _ = start_conversation(isolated_db, ship, is_eval=False)
    sla_record = isolated_db.get(SlaRecord, conv.id)
    sla_record.deadline = dt.datetime(2020, 1, 1)
    isolated_db.commit()

    monkeypatch.setattr("app.agent.block_reason", lambda *args, **kwargs: None)
    assert dispatch_queued(isolated_db) == 1

    # Subsequent tick returning dry_run must not falsely mark the already-queued opening overdue
    monkeypatch.setattr("app.agent.block_reason", lambda *args, **kwargs: "dry_run")
    assert dispatch_queued(isolated_db) == 0

    isolated_db.refresh(sla_record)
    assert sla_record.met is None
    assert sla_record.breach_reason is None


def test_whatsapp_delivery_rejects_duplicate_message_direction(isolated_db):
    shipment = upsert_shipment_from_ndr(
        isolated_db, _make_ndr("DLVUNIQMSG", "9876543253"), raw_source="tms_live"
    )
    conv, messages = start_conversation(isolated_db, shipment, is_eval=False)

    isolated_db.add(
        WhatsAppDelivery(
            message_id=messages[0].id,
            conversation_id=conv.id,
            direction="outbound",
            status="queued",
        )
    )
    isolated_db.commit()

    isolated_db.add(
        WhatsAppDelivery(
            message_id=messages[0].id,
            conversation_id=conv.id,
            direction="outbound",
            status="queued",
        )
    )
    with pytest.raises(IntegrityError):
        isolated_db.commit()
    isolated_db.rollback()

    # Multiple inbound deliveries with message_id=None remain allowed
    isolated_db.add(
        WhatsAppDelivery(
            message_id=None,
            conversation_id=conv.id,
            direction="inbound",
            provider_event_id="evt.null.1",
            status="received",
        )
    )
    isolated_db.add(
        WhatsAppDelivery(
            message_id=None,
            conversation_id=conv.id,
            direction="inbound",
            provider_event_id="evt.null.2",
            status="received",
        )
    )
    isolated_db.commit()


def test_init_db_upgrades_legacy_whatsapp_deliveries_unique_index(tmp_path):
    from sqlalchemy import create_engine, inspect, text
    from app import db as db_mod

    db_file = tmp_path / "legacy.db"
    engine = create_engine(f"sqlite:///{db_file.as_posix()}")
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                CREATE TABLE whatsapp_deliveries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    provider VARCHAR(32) NOT NULL,
                    message_id INTEGER,
                    conversation_id VARCHAR(64) NOT NULL,
                    direction VARCHAR(16) NOT NULL,
                    provider_message_id VARCHAR(128) UNIQUE,
                    provider_event_id VARCHAR(128) UNIQUE,
                    status VARCHAR(24) NOT NULL,
                    error_code VARCHAR(64),
                    created_at DATETIME NOT NULL,
                    updated_at DATETIME NOT NULL
                )
                """
            )
        )
    engine.dispose()

    db_mod.reset_db_engine(f"sqlite:///{db_file.as_posix()}")
    try:
        unique_indexes = {
            tuple(idx.get("column_names") or ())
            for idx in inspect(db_mod.get_engine()).get_indexes("whatsapp_deliveries")
            if idx.get("unique")
        }
        assert ("message_id", "direction") in unique_indexes
    finally:
        db_mod.reset_db_engine(None)

