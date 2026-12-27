from __future__ import annotations
from app.db import TimelineEvent

import datetime as dt

from app.agent import (
    process_customer_turn,
    send_human_reply,
    send_reminder,
    set_human_takeover,
    start_conversation,
    upsert_shipment_from_ndr,
)
from app.brands import upsert_brand_policy
from app.dates import resolve_reattempt_date
from app.voice import trigger_voice_call


def _make_ndr(awb="DLVTST1", reason="CUSTOMER_NOT_REACHABLE", lang="en", brand="Wakefit", remark=None):
    return {
        "ndr_id": f"NDR_{awb}",
        "awb": awb,
        "brand": brand,
        "reason_code": reason,
        "courier_remark": remark or "Phone switched off",
        "attempt_no": 1,
        "payment_mode": "COD",
        "cod_amount": 599,
        "customer": {"name": "Test User", "phone": "9876543210", "preferred_language": lang},
        "address": {"line1": "10, MG Road", "city": "Bengaluru", "pincode": "560001"},
        "items": [{"sku": "S1", "name": "Pillow", "qty": 1}],
    }


def test_sunday_date_is_shifted_to_monday():
    # 2026-12-26 is Saturday; day_offset=1 is Sunday 2026-12-27 -> must shift to Monday 2026-12-28!
    res = resolve_reattempt_date(day_offset=1, base_date=dt.date(2026, 12, 26))
    assert res.was_shifted is True
    assert res.shift_reason == "sunday"
    assert res.date == "2026-12-28"


def test_reattempt_flow_on_sunday_explains_and_confirms(isolated_db):
    s = upsert_shipment_from_ndr(isolated_db, _make_ndr("DLVSUN1"))
    conv, opening = start_conversation(isolated_db, s)
    assert len(opening) == 1

    sat = dt.date(2026, 12, 26)
    r1 = process_customer_turn(isolated_db, conv, "Deliver tomorrow evening please", base_date=sat)
    assert "sunday" in r1[0].text.lower()
    assert "2026-12-28" in r1[0].text
    assert conv.state == "awaiting_confirmation"

    r2 = process_customer_turn(isolated_db, conv, "Yes, correct", base_date=sat)
    assert conv.outcome == "reattempt"
    assert s.next_attempt_date == "2026-12-28"
    assert s.next_attempt_slot == "evening"
    assert "2026-12-28" in r2[0].text

def test_repeated_confirmation_after_resolved_does_not_reschedule(isolated_db):
    class FakeTMSClient:
        def __init__(self):
            self.schedule_calls = []

        def schedule_reattempt(self, awb, *, date, slot, note, db):
            self.schedule_calls.append({
                "awb": awb,
                "date": date,
                "slot": slot,
            })
            return {"_idempotency_key": "test-reattempt-key"}

    tms = FakeTMSClient()
    sat = dt.date(2026, 12, 26)

    s = upsert_shipment_from_ndr(isolated_db, _make_ndr("DLVRES1"))
    conv, _ = start_conversation(isolated_db, s)

    # First confirmation completes the reattempt.
    process_customer_turn(
        isolated_db,
        conv,
        "Deliver tomorrow morning please",
        tms_client=tms,
        base_date=sat,
    )

    result = process_customer_turn(
        isolated_db,
        conv,
        "Yes, correct",
        tms_client=tms,
        base_date=sat,
    )

    assert conv.state == "resolved"
    assert conv.outcome == "reattempt"
    assert len(tms.schedule_calls) == 1

    # A repeated confirmation must not schedule another reattempt.
    repeated = process_customer_turn(
        isolated_db,
        conv,
        "Yes, correct",
        tms_client=tms,
        base_date=sat,
    )

    assert conv.state == "resolved"
    assert len(tms.schedule_calls) == 1
    assert len(result) == 1
    assert len(repeated) == 1
    assert repeated[0].intent == "already_resolved"

    events = (
        isolated_db.query(TimelineEvent)
        .filter(
            TimelineEvent.conversation_id == conv.id,
            TimelineEvent.event_type == "TMS_REATTEMPT_SCHEDULED",
        )
        .all()
    )

    assert len(events) == 1
    assert events[0].source == "tms"


def test_address_rejects_bad_pincode_then_accepts_valid(isolated_db):
    s = upsert_shipment_from_ndr(isolated_db, _make_ndr("DLVADDR1", reason="ADDRESS_ISSUE", lang="hinglish"))
    conv, _ = start_conversation(isolated_db, s)

    r1 = process_customer_turn(
        isolated_db, conv, "Address galat hai. Flat 302, Shanti Apartments, SBI ATM ke paas, pincode 40002"
    )
    assert "40002" in r1[0].text
    assert conv.state == "awaiting_pincode"

    r2 = process_customer_turn(isolated_db, conv, "Sorry, 400021 hai")
    assert conv.state == "awaiting_confirmation"
    assert "400021" in r2[0].text

    process_customer_turn(isolated_db, conv, "Haan sahi hai")
    assert conv.outcome == "address_update"
    assert s.address_pincode == "400021"
    assert s.address_landmark == "SBI ATM"


def test_reminder_cap_one_then_escalates(isolated_db):
    s = upsert_shipment_from_ndr(isolated_db, _make_ndr("DLVREM1"))
    conv, _ = start_conversation(isolated_db, s)

    res1 = send_reminder(isolated_db, conv)
    res2 = send_reminder(isolated_db, conv)
    assert res1["status"] == "reminded"
    assert res2["status"] == "escalated"
    assert conv.reminder_count == 1
    assert conv.state == "escalated"


def test_human_takeover_and_promise_blocker(isolated_db):
    s = upsert_shipment_from_ndr(isolated_db, _make_ndr("DLVHMN1"))
    conv, _ = start_conversation(isolated_db, s)

    set_human_takeover(isolated_db, conv, enabled=True, agent_name="Ritu Ops")
    replies = process_customer_turn(isolated_db, conv, "Hello, when will it come?")
    assert replies == []  # AI paused during human takeover

    sent = send_human_reply(isolated_db, conv, "We will give you a 20% discount!", agent_name="Ritu Ops")
    assert "forbidden_promise_blocked" in sent["message"]["safety_flags"]


def test_brand_policy_disables_prepaid(isolated_db):
    upsert_brand_policy(isolated_db, "StrictBrand", {"allowed_actions": ["reattempt", "address_update"]})
    s = upsert_shipment_from_ndr(isolated_db, _make_ndr("DLVBR1", reason="COD_NOT_READY", brand="StrictBrand"))
    conv, _ = start_conversation(isolated_db, s)
    r = process_customer_turn(isolated_db, conv, "Send me a UPI link please")
    assert conv.state == "escalated"
    assert "isn't available" in r[0].text.lower()


def test_voice_call_fallback_and_opt_out_block(isolated_db):
    s = upsert_shipment_from_ndr(isolated_db, _make_ndr("DLVVC1", lang="ta"))
    conv, _ = start_conversation(isolated_db, s)
    vc = trigger_voice_call(isolated_db, conv, simulated_dtmf="2")
    assert vc["status"] == "completed"
    assert conv.outcome == "reattempt"
    assert s.next_attempt_slot == "evening"
    assert "வணக்கம்" in vc["script_text"]

    # Opt-out blocks voice calls completely
    s2 = upsert_shipment_from_ndr(isolated_db, _make_ndr("DLVVC2"))
    conv2, _ = start_conversation(isolated_db, s2)
    process_customer_turn(isolated_db, conv2, "STOP")
    vc2 = trigger_voice_call(isolated_db, conv2, simulated_dtmf="1")
    assert vc2["status"] == "blocked"


def test_weekday_uses_passed_base_date(isolated_db):
    s = upsert_shipment_from_ndr(isolated_db, _make_ndr("DLVWD1"))
    conv, _ = start_conversation(isolated_db, s)
    # 2026-12-26 is Saturday; "Monday" must resolve to 2026-12-28 using base_date (not wall clock)
    sat = dt.date(2026, 12, 26)
    r = process_customer_turn(isolated_db, conv, "Please deliver Monday evening", base_date=sat)
    assert conv.state == "awaiting_confirmation"
    assert "2026-12-28" in r[0].text


def test_pincode_tms_error_escalates_instead_of_approving(isolated_db):
    import httpx
    from app.tms_client import TMSClient

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": "down"})

    http = httpx.Client(transport=httpx.MockTransport(handler), base_url="http://mock-tms")
    client = TMSClient(api_key="kpin", base_url="http://mock-tms", http_client=http, backoff_base=0.01, max_retries=2)
    s = upsert_shipment_from_ndr(isolated_db, _make_ndr("DLVPERR1", reason="ADDRESS_ISSUE"))
    conv, _ = start_conversation(isolated_db, s)
    r = process_customer_turn(
        isolated_db,
        conv,
        "Address is wrong. Flat 302, Shanti Apartments, near SBI ATM, pincode 400021",
        tms_client=client,
    )
    assert conv.state == "escalated"
    assert conv.escalated_reason == "pincode_check_unavailable"
    assert "haven't updated" in r[0].text.lower()


def test_prepaid_missing_link_from_live_tms_does_not_fabricate_url(isolated_db):
    import httpx
    from app.tms_client import TMSClient

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/payment-mode"):
            return httpx.Response(200, json={"awb": "DLVPRE1", "payment_mode": "PREPAID_PENDING"})
        if request.method == "GET" and request.url.path == "/v1/shipments/DLVPRE1":
            return httpx.Response(200, json={"awb": "DLVPRE1", "payment_mode": "PREPAID_PENDING"})
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler), base_url="http://mock-tms")
    client = TMSClient(api_key="kpre", base_url="http://mock-tms", http_client=http, backoff_base=0.01)
    s = upsert_shipment_from_ndr(isolated_db, _make_ndr("DLVPRE1", reason="COD_NOT_READY"))
    conv, _ = start_conversation(isolated_db, s)
    process_customer_turn(isolated_db, conv, "Send me a UPI payment link", tms_client=client)
    r = process_customer_turn(isolated_db, conv, "Yes, correct", tms_client=client)
    assert conv.outcome == "prepaid"
    assert conv.state == "escalated"
    assert conv.escalated_reason == "prepaid_link_missing"
    assert "pay.dellivery.example" not in r[0].text
    assert s.payment_link is None


def test_confirmation_inline_edit_updates_slot_instead_of_booking_old(isolated_db):
    sat = dt.date(2026, 12, 26)
    s = upsert_shipment_from_ndr(isolated_db, _make_ndr("DLVEDIT1"))
    conv, _ = start_conversation(isolated_db, s)
    process_customer_turn(isolated_db, conv, "Deliver Monday morning please", base_date=sat)
    assert conv.state == "awaiting_confirmation"
    assert conv.get_pending_action()["slot"] == "morning"

    r2 = process_customer_turn(isolated_db, conv, "Yes, actually make it afternoon", base_date=sat)
    assert conv.state == "awaiting_confirmation"
    assert conv.get_pending_action()["slot"] == "afternoon"
    assert conv.outcome is None
    assert "afternoon" in r2[0].text.lower()

    process_customer_turn(isolated_db, conv, "Yes, correct", base_date=sat)
    assert conv.outcome == "reattempt"
    assert s.next_attempt_slot == "afternoon"


def test_invalid_explicit_iso_date_marks_shifted():
    res = resolve_reattempt_date(explicit_date="2026-02-30", base_date=dt.date(2026, 12, 26))
    assert res.was_shifted is True
    assert res.shift_reason == "out_of_range"
    assert res.date == "2026-12-28"  # Dec 27 is Sunday -> shifts to Monday Dec 28


def test_upsert_clears_stale_landmark_when_explicitly_empty(isolated_db):
    ndr1 = _make_ndr("DLVLM1")
    ndr1["address"]["landmark"] = "Old Temple"
    s = upsert_shipment_from_ndr(isolated_db, ndr1)
    assert s.address_landmark == "Old Temple"

    ndr2 = _make_ndr("DLVLM1")
    ndr2["address"]["landmark"] = ""
    s2 = upsert_shipment_from_ndr(isolated_db, ndr2)
    assert s2.address_landmark is None
