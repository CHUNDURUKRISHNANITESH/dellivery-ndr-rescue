from __future__ import annotations

import logging
import uuid
from typing import Any

from sqlalchemy.orm import Session

from app.outbound import is_suppressed
from app.agent import record_timeline
from app.brands import get_brand_policy
from app.config import get_settings
from app.dates import resolve_reattempt_date
from app.db import Conversation, Shipment, VoiceCall, utcnow
from app.safety import mask_phone_display
from app.tms_client import TMSClient, TMSError

logger = logging.getLogger("dellivery.voice")


def build_voice_script(language: str, brand: str, awb: str, cod_amount: int) -> str:
    scripts = {
        "en": (
            f"Hello, this is {brand} calling via Dellivery regarding your order {awb} "
            f"(COD ₹{cod_amount}). Press 1 to reschedule for the next available morning slot, "
            f"press 2 for evening, press 3 to receive a prepaid online payment link on WhatsApp, "
            f"or press 9 to speak with our operations desk."
        ),
        "hinglish": (
            f"Namaste, main {brand} ke liye Dellivery se bol raha hoon. Aapke order {awb} "
            f"(COD ₹{cod_amount}) ke liye: subah delivery ke liye 1 dabayein, shaam ke liye 2 dabayein, "
            f"WhatsApp par online payment link ke liye 3 dabayein, ya ops team se baat karne ke liye 9 dabayein."
        ),
        "hi": (
            f"नमस्ते, मैं {brand} के लिए डेलिवरी से बोल रहा हूँ। आपके ऑर्डर {awb} "
            f"(COD ₹{cod_amount}) के लिए: सुबह की डिलीवरी के लिए 1 दबाएं, शाम के लिए 2 दबाएं, "
            f"ऑनलाइन भुगतान लिंक के लिए 3 दबाएं, या सहायता टीम से बात करने के लिए 9 दबाएं।"
        ),
        "ta": (
            f"வணக்கம், {brand} சார்பாக டெல்லிவரியிலிருந்து அழைக்கிறோம். உங்கள் ஆர்டர் {awb} "
            f"(COD ₹{cod_amount}): காலை டெலிவரிக்கு 1, மாலைக்கு 2, ஆன்லைன் கட்டண இணைப்பிற்கு 3, "
            f"ஆதரவு குழுவிடம் பேச 9 அழுத்தவும்."
        ),
    }
    return scripts.get(language, scripts["en"])


def trigger_voice_call(
    db: Session,
    conv: Conversation,
    *,
    simulated_dtmf: str | None = None,
    tms_client: TMSClient | None = None,
) -> dict[str, Any]:
    """Bonus feature: Outbound voice fallback for non-responders (simulator + Twilio-ready)."""
    settings = get_settings()
    shipment = db.get(Shipment, conv.awb)
    assert shipment is not None
    policy = get_brand_policy(db, shipment.brand)

    if conv.opted_out or is_suppressed(db, conv.awb, phone_level=not conv.is_eval):
        return {"status": "blocked", "reason": "customer_opted_out"}
    if not policy.allow_voice_fallback:
        return {"status": "blocked", "reason": "voice_disabled_by_brand"}

    script = build_voice_script(conv.language, shipment.brand, shipment.awb, shipment.cod_amount)
    call_id = f"vc_{uuid.uuid4().hex[:10]}"
    phone_masked = shipment.customer_phone_masked or mask_phone_display(None)[0]

    provider = "simulator"
    call_status = "completed" if simulated_dtmf else "answered"

    # Twilio adapter hook: remain in simulator mode until real outbound call API is wired.
    if settings.TWILIO_ACCOUNT_SID and settings.TWILIO_AUTH_TOKEN and settings.TWILIO_FROM_NUMBER:
        logger.info(
            "Twilio credentials present for call_id=%s awb=%s; using simulator fallback (live REST call not configured)",
            call_id,
            shipment.awb,
        )

    captured_outcome = None
    if simulated_dtmf in ("1", "2"):
        slot = "morning" if simulated_dtmf == "1" else "evening"
        date_res = resolve_reattempt_date(day_offset=1)
        if tms_client:
            try:
                tms_client.schedule_reattempt(
                    shipment.awb,
                    date=date_res.date,
                    slot=slot,
                    note="Customer selected via outbound voice IVR",
                    db=db,
                )
            except TMSError as exc:
                logger.warning("Voice IVR TMS write failed: %s", exc)
        shipment.tms_status = "REATTEMPT_SCHEDULED"
        shipment.next_attempt_date = date_res.date
        shipment.next_attempt_slot = slot
        conv.outcome = "reattempt"
        conv.state = "resolved"
        conv.resolved_at = utcnow()
        captured_outcome = f"reattempt:{date_res.date}:{slot}"
    elif simulated_dtmf == "3":
        if tms_client:
            try:
                res = tms_client.switch_to_prepaid(shipment.awb, db=db)
                shipment.payment_link = res.get("payment_link")
            except TMSError:
                pass
        shipment.payment_mode = "PREPAID_PENDING"
        shipment.payment_link = shipment.payment_link or f"https://pay.dellivery.example/{shipment.awb}"
        conv.outcome = "prepaid"
        conv.state = "resolved"
        conv.resolved_at = utcnow()
        captured_outcome = "prepaid"
    elif simulated_dtmf == "9":
        conv.state = "escalated"
        conv.escalated_reason = "voice_requested_human"
        captured_outcome = "escalated_ops"
    else:
        captured_outcome = "ringing_simulated"

    vc = VoiceCall(
        id=call_id,
        conversation_id=conv.id,
        awb=shipment.awb,
        language=conv.language,
        phone_masked=phone_masked,
        provider=provider,
        status=call_status,
        script_text=script,
        dtmf_input=simulated_dtmf,
        captured_outcome=captured_outcome,
        cost_inr=settings.VOICE_CALL_COST_INR,
        completed_at=utcnow() if simulated_dtmf else None,
    )
    db.add(vc)
    conv.cost_inr = round((conv.cost_inr or 0.0) + settings.VOICE_CALL_COST_INR, 6)

    record_timeline(
        db,
        shipment.awb,
        "VOICE_CALL_TRIGGERED",
        f"IVR fallback ({provider}, lang={conv.language}) -> {captured_outcome}",
        conversation_id=conv.id,
        source="voice",
        metadata={"call_id": call_id, "dtmf": simulated_dtmf},
    )
    db.commit()

    return {
        "call_id": call_id,
        "awb": shipment.awb,
        "conversation_id": conv.id,
        "provider": provider,
        "status": call_status,
        "language": conv.language,
        "phone_masked": phone_masked,
        "script_text": script,
        "dtmf_input": simulated_dtmf,
        "captured_outcome": captured_outcome,
        "cost_inr": settings.VOICE_CALL_COST_INR,
    }
