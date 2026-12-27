from __future__ import annotations

import asyncio
import base64
import hashlib
import time
import hmac
import json
import logging
import statistics
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.agent import (
    ensure_conversation_for_ndr,
    run_due_followups,
    dispatch_queued,
    process_customer_turn,
    record_timeline,
    seed_demo_data_if_empty,
    send_human_reply,
    send_reminder,
    set_human_takeover,
    start_conversation,
    sync_ndr_from_tms,
    upsert_shipment_from_ndr,
)
from app import sla
from app.tms_status import map_status
from app.brands import get_brand_policy, list_brand_policies, seed_brand_configs, upsert_brand_policy
from app.config import get_eval_api_key, get_settings
from app.db import (
    AuditLog,
    Conversation,
    Message,
    Shipment,
    TimelineEvent,
    VoiceCall,
    get_db,
    get_session_factory,
    init_db,
)
from app.safety import PIIMaskingFilter, mask_pii
from app.tms_client import TMSClient, TMSError
from app.voice import trigger_voice_call
from app.whatsapp_sender import send_pending_whatsapp_deliveries
from app.whatsapp_webhook import handle_meta_webhook_payload, verify_meta_signature

# Attach global PII masking filter to root logger (M6 compliance)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
for _handler in logging.getLogger().handlers:
    _handler.addFilter(PIIMaskingFilter())
logger = logging.getLogger("dellivery.api")

STATIC_DIR = Path(__file__).resolve().parent / "static"

# Background poller handle
_poller_task: asyncio.Task[None] | None = None


def _make_tms_client(request: Request, api_key: str | None = None) -> TMSClient:
    factory = getattr(request.app.state, "tms_client_factory", None)
    if factory is not None:
        return factory(api_key)
    return TMSClient(api_key=api_key or get_settings().TMS_API_KEY)


async def _background_poller() -> None:
    settings = get_settings()
    while True:
        await asyncio.sleep(max(30, settings.TMS_POLL_INTERVAL_SECONDS))
        if not settings.TMS_API_KEY:
            continue
        try:
            with get_session_factory()() as db:
                client = TMSClient(api_key=settings.TMS_API_KEY)
                try:
                    res = await asyncio.to_thread(sync_ndr_from_tms, db, client, settings.TMS_POLL_MAX_ITEMS)
                    logger.info("Background TMS poll complete: %s", res)
                finally:
                    client.close()
        except Exception as exc:
            logger.warning("Background TMS poll failed: %s", exc)


def _followup_tick() -> None:
    settings = get_settings()
    client = TMSClient(api_key=settings.TMS_API_KEY) if settings.TMS_API_KEY else None
    try:
        with get_session_factory()() as db:
            dispatch_queued(db)
            send_pending_whatsapp_deliveries(db)
            run_due_followups(db, after_minutes=settings.REMINDER_AFTER_MINUTES, tms_client=client)
    finally:
        if client:
            client.close()


async def _followup_loop() -> None:
    while True:
        await asyncio.sleep(60)
        try:
            await asyncio.to_thread(_followup_tick)
        except Exception as exc:
            logger.warning("Follow-up run failed: %s", exc)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _poller_task
    init_db()
    with get_session_factory()() as db:
        seed_brand_configs(db)
        seeded = seed_demo_data_if_empty(db) if get_settings().SEED_DEMO_DATA else 0
        if seeded:
            logger.info("Seeded %d showcase conversations from pilot pack", seeded)

    if get_settings().ENABLE_TMS_POLLER and get_settings().TMS_API_KEY:
        _poller_task = asyncio.create_task(_background_poller())
    followups = asyncio.create_task(_followup_loop())
    try:
        yield
    finally:
        followups.cancel()
        if _poller_task is not None:
            _poller_task.cancel()


app = FastAPI(
    title="Dellivery NDR Rescue",
    version="1.0.0",
    description="Multilingual WhatsApp NDR rescue agent, resilient TMS client, and live ops console.",
    lifespan=lifespan,
)

@app.middleware("http")
async def ops_auth(request: Request, call_next):
    """Optional Basic auth for the console (set OPS_PASSWORD). Test hooks and webhook stay open."""
    password = get_settings().OPS_PASSWORD
    path = request.url.path
    if password and path != "/health" and not path.startswith(("/api/eval/conversations", "/api/webhooks/")):
        try:
            scheme, _, token = request.headers.get("authorization", "").partition(" ")
            given = base64.b64decode(token).decode().partition(":")[2] if scheme.lower() == "basic" else ""
        except ValueError:
            given = ""
        if not hmac.compare_digest(given.encode(), password.encode()):
            return JSONResponse({"detail": "Auth required"}, 401, {"WWW-Authenticate": "Basic"})
    return await call_next(request)


if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# ---------------------------------------------------------------------------
# Pydantic schemas
# ---------------------------------------------------------------------------
class EvalStartRequest(BaseModel):
    awb: str = Field(..., min_length=1)
    tms_api_key: str = Field(..., min_length=1)


class EvalMessageRequest(BaseModel):
    text: str


class CustomerMessageRequest(BaseModel):
    text: str = Field(..., min_length=1)


class TakeoverRequest(BaseModel):
    enabled: bool = True
    agent_name: str = "Ops Desk"


class HumanReplyRequest(BaseModel):
    text: str = Field(..., min_length=1)
    agent_name: str = "Ops Desk"


class VoiceCallRequest(BaseModel):
    simulated_dtmf: str | None = Field(default=None, description="1=morning, 2=evening, 3=prepaid, 9=ops")


class DemoCreateRequest(BaseModel):
    reason_code: str = "CUSTOMER_NOT_REACHABLE"
    language: str = "en"
    brand: str = "Wakefit"
    customer_name: str = "Priya Nair"
    courier_remark: str | None = None
    cod_amount: int = 799
    use_live_tms: bool = False


class BrandUpdateRequest(BaseModel):
    tone: str | None = None
    allowed_actions: list[str] | None = None
    languages: list[str] | None = None
    max_reminders: int | None = None
    allow_voice_fallback: bool | None = None
    escalation_sla_minutes: int | None = None
    signature: str | None = None


class SyncRequest(BaseModel):
    max_items: int = Field(default=25, ge=1, le=200)
    tms_api_key: str | None = None


class WebhookRegisterRequest(BaseModel):
    url: str = Field(..., min_length=8)
    tms_api_key: str | None = None


class SandboxTenantRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)


# ---------------------------------------------------------------------------
# Serializers
# ---------------------------------------------------------------------------
def _serialize_message(m: Message) -> dict[str, Any]:
    return {
        "id": m.id,
        "role": m.role,
        "text": m.text,
        "text_masked": m.text_masked,
        "channel": m.channel,
        "intent": m.intent,
        "safety_flags": json.loads(m.safety_flags_json or "[]"),
        "cost_inr": round(m.cost_inr or 0.0, 4),
        "created_at": m.created_at.isoformat() if m.created_at else None,
    }


def _serialize_conversation_summary(c: Conversation, s: Shipment) -> dict[str, Any]:
    return {
        "id": c.id,
        "awb": c.awb,
        "brand": c.brand,
        "reason_code": c.reason_code,
        "courier_remark": s.courier_remark,
        "language": c.language,
        "state": c.state,
        "outcome": c.outcome,
        "tms_status": s.tms_status,
        "payment_mode": s.payment_mode,
        "cod_amount": s.cod_amount,
        "customer_name": s.customer_name,
        "customer_phone_masked": s.customer_phone_masked or "[PHONE_MASKED]",
        "city": s.address_city,
        "pincode": s.address_pincode,
        "next_attempt_date": s.next_attempt_date,
        "next_attempt_slot": s.next_attempt_slot,
        "payment_link": s.payment_link,
        "reminder_count": c.reminder_count,
        "human_takeover": c.human_takeover,
        "assigned_agent": c.assigned_agent,
        "escalated_reason": c.escalated_reason,
        "opted_out": c.opted_out,
        "customer_replied": c.customer_replied,
        "cost_inr": round(c.cost_inr or 0.0, 2),
        "is_eval": c.is_eval,
        "raw_source": s.raw_source,
        "created_at": c.created_at.isoformat() if c.created_at else None,
        "updated_at": c.updated_at.isoformat() if c.updated_at else None,
        "resolved_at": c.resolved_at.isoformat() if c.resolved_at else None,
    }


# ---------------------------------------------------------------------------
# Health & Static UI
# ---------------------------------------------------------------------------
@app.get("/health")
def health() -> dict[str, Any]:
    settings = get_settings()
    return {
        "status": "ok",
        "service": "dellivery-ndr-rescue",
        "eval_hooks_enabled": settings.ENABLE_EVAL_HOOKS,
        "llm_provider": settings.LLM_PROVIDER,
    }


@app.get("/")
def serve_ui():
    index = STATIC_DIR / "index.html"
    if index.exists():
        return FileResponse(str(index))
    return JSONResponse({"status": "ok", "message": "Dellivery NDR Rescue API"})


# ---------------------------------------------------------------------------
# MANDATORY AUTOMATED EVAL TEST HOOKS (keep exact contract!)
# ---------------------------------------------------------------------------
@app.post("/api/eval/conversations")
def eval_start_conversation(
    body: EvalStartRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    if not get_settings().ENABLE_EVAL_HOOKS:
        raise HTTPException(status_code=404, detail="Eval hooks are disabled")

    client = _make_tms_client(request, api_key=body.tms_api_key)
    try:
        ndr = client.get_ndr_by_awb(body.awb)
        shipment_data = client.get_shipment(body.awb)
    except TMSError as exc:
        logger.error("Eval hook TMS fetch failed awb=%s err=%s", body.awb, exc)
        raise HTTPException(status_code=502, detail=f"TMS lookup failed: {exc}") from exc
    finally:
        client.close()

    if ndr is None:
        # Construct minimal NDR record from shipment payload if /v1/ndr didn't return an open item
        ndr = {
            "awb": body.awb,
            "brand": shipment_data.get("brand", "default"),
            "reason_code": "CUSTOMER_NOT_REACHABLE",
            "payment_mode": shipment_data.get("payment_mode", "COD"),
            "cod_amount": shipment_data.get("cod_amount", 0),
            "address": shipment_data.get("address", {}),
            "customer": {},
            "items": [],
        }

    shipment = upsert_shipment_from_ndr(db, ndr, shipment_data=shipment_data, raw_source="eval")
    conv, msgs = start_conversation(
        db,
        shipment,
        is_eval=True,
        tms_api_key_ref=body.tms_api_key,
        tms_timeline=shipment_data.get("timeline") or [],
    )
    return {
        "conversation_id": conv.id,
        "messages": [{"text": m.text} for m in msgs],
    }


@app.post("/api/eval/conversations/{conversation_id}/messages")
def eval_send_message(
    conversation_id: str,
    body: EvalMessageRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    if not get_settings().ENABLE_EVAL_HOOKS:
        raise HTTPException(status_code=404, detail="Eval hooks are disabled")

    conv = db.get(Conversation, conversation_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found")

    api_key = get_eval_api_key(conv.id)
    if api_key is None and not conv.is_eval:
        api_key = get_settings().TMS_API_KEY
    if not api_key:
        raise HTTPException(status_code=409, detail="Eval conversation TMS API key is no longer available in memory")

    client = _make_tms_client(request, api_key=api_key)
    try:
        replies = process_customer_turn(db, conv, body.text, tms_client=client)
    finally:
        client.close()

    return {"messages": [{"text": m.text} for m in replies]}


# ---------------------------------------------------------------------------
# Ops Console APIs
# ---------------------------------------------------------------------------
@app.get("/api/metrics")
def get_metrics(db: Session = Depends(get_db)) -> dict[str, Any]:
    pairs = (
        db.query(Conversation, Shipment)
        .join(Shipment, Shipment.awb == Conversation.awb)
        .filter(Conversation.is_eval == False)  # noqa: E712
        .all()
    )
    ships = {s.awb: s for _, s in pairs}.values()
    outcomes = {c.awb: c.outcome for c, _ in sorted(pairs, key=lambda p: p[0].created_at)}
    convs = db.query(Conversation).filter(Conversation.is_eval == False).all()  # noqa: E712
    total = len(convs)
    contacted = sum(1 for c in convs if c.customer_replied or (c.cost_inr or 0) > 0)
    replied = sum(1 for c in convs if c.customer_replied)
    rescued = sum(1 for s in ships if map_status(s.tms_status) == "delivered")  # delivered per TMS only
    payment = {k: sum(1 for s in ships if s.payment_mode == k)
               for k in ("PREPAID_PENDING", "PAYMENT_CONFIRMED", "PAYMENT_FAILED")}
    accepted = sum(
        1 for s in ships
        if outcomes.get(s.awb) in ("reattempt", "address_update") or s.payment_mode == "PAYMENT_CONFIRMED"
    )
    rto = sum(1 for c in convs if c.outcome == "rto")
    opted_out = sum(1 for c in convs if c.opted_out)
    escalated = sum(1 for c in convs if c.state == "escalated")
    human_active = sum(1 for c in convs if c.human_takeover)
    resolved = sum(
        1 for c in convs if c.state in ("resolved", "rto_confirmed", "opted_out", "closed_abusive")
    )

    resolve_minutes = [
        max(0.1, (c.resolved_at - c.created_at).total_seconds() / 60.0)
        for c in convs
        if c.resolved_at and c.created_at
    ]
    median_ttr_min = round(statistics.median(resolve_minutes), 1) if resolve_minutes else 0.0
    total_cost = sum(c.cost_inr or 0.0 for c in convs)
    cost_per_rescued = round(total_cost / rescued, 2) if rescued else 0.0

    by_reason: dict[str, int] = {}
    by_lang: dict[str, int] = {}
    by_outcome: dict[str, int] = {}
    for c in convs:
        by_reason[c.reason_code] = by_reason.get(c.reason_code, 0) + 1
        by_lang[c.language] = by_lang.get(c.language, 0) + 1
        key = c.outcome or "pending"
        by_outcome[key] = by_outcome.get(key, 0) + 1

    return {
        "total": total,
        "contacted": contacted,
        "replied": replied,
        "resolved": resolved,
        **sla.summary(db),
        "rescued": rescued,
        "delivered": rescued,
        "recovery_accepted": accepted,
        "payment_pending": payment["PREPAID_PENDING"],
        "payment_confirmed": payment["PAYMENT_CONFIRMED"],
        "payment_failed": payment["PAYMENT_FAILED"],
        "queued": sum(1 for c in convs if c.state == "queued"),
        "dry_run": get_settings().DRY_RUN,
        "rto": rto,
        "opted_out": opted_out,
        "escalated": escalated,
        "human_takeover": human_active,
        "rescue_rate_pct": round(rescued / total * 100, 1) if total else 0.0,
        "contact_rate_pct": round(replied / total * 100, 1) if total else 0.0,
        "rto_rate_pct": round(rto / total * 100, 1) if total else 0.0,
        "median_time_to_resolve_min": median_ttr_min,
        "total_cost_inr": round(total_cost, 2),
        "cost_per_rescued_inr": cost_per_rescued,
        "estimated_freight_saved_inr": [rescued * 150, rescued * 200],
        "by_reason": by_reason,
        "by_language": by_lang,
        "by_outcome": by_outcome,
    }


@app.get("/api/conversations")
def list_conversations(
    state: str | None = Query(default=None),
    reason: str | None = Query(default=None),
    brand: str | None = Query(default=None),
    language: str | None = Query(default=None),
    outcome: str | None = Query(default=None),
    q: str | None = Query(default=None),
    include_eval: bool = Query(default=False),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    query = db.query(Conversation, Shipment).join(Shipment, Conversation.awb == Shipment.awb)
    if not include_eval:
        query = query.filter(Conversation.is_eval == False)  # noqa: E712
    if state:
        query = query.filter(Conversation.state == state)
    if reason:
        query = query.filter(Conversation.reason_code == reason)
    if brand:
        query = query.filter(Conversation.brand == brand)
    if language:
        query = query.filter(Conversation.language == language)
    if outcome:
        query = query.filter(Conversation.outcome == outcome)
    search = (q or "").strip()
    if search:
        pattern = f"%{search}%"
        query = query.filter(
            or_(
                Conversation.awb.ilike(pattern),
                Shipment.customer_name.ilike(pattern),
                Conversation.brand.ilike(pattern),
                Shipment.address_city.ilike(pattern),
                Shipment.address_pincode.ilike(pattern),
            )
        )
    rows = query.order_by(Conversation.updated_at.desc()).limit(200).all()

    items = [_serialize_conversation_summary(c, s) for c, s in rows]
    return {"items": items, "total": len(items)}


@app.get("/api/conversations/{conversation_id}")
def get_conversation_detail(conversation_id: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    conv = db.get(Conversation, conversation_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    shipment = db.get(Shipment, conv.awb)
    assert shipment is not None
    timeline = (
        db.query(TimelineEvent)
        .filter(TimelineEvent.awb == conv.awb)
        .order_by(TimelineEvent.created_at.asc(), TimelineEvent.id.asc())
        .all()
    )
    voice_calls = (
        db.query(VoiceCall)
        .filter(VoiceCall.conversation_id == conv.id)
        .order_by(VoiceCall.created_at.desc())
        .all()
    )
    policy = get_brand_policy(db, shipment.brand)
    summary = _serialize_conversation_summary(conv, shipment)
    summary["max_reminders"] = policy.max_reminders
    return {
        "conversation": summary,
        "shipment": {
            "awb": shipment.awb,
            "ndr_id": shipment.ndr_id,
            "brand": shipment.brand,
            "reason_code": shipment.reason_code,
            "courier_remark": shipment.courier_remark,
            "attempt_no": shipment.attempt_no,
            "payment_mode": shipment.payment_mode,
            "cod_amount": shipment.cod_amount,
            "address": {
                "line1": shipment.address_line1,
                "landmark": shipment.address_landmark,
                "city": shipment.address_city,
                "pincode": shipment.address_pincode,
            },
            "next_attempt": {
                "date": shipment.next_attempt_date,
                "slot": shipment.next_attempt_slot,
            }
            if shipment.next_attempt_date
            else None,
            "payment_link": shipment.payment_link,
            "opted_out": shipment.opted_out,
            "items": json.loads(shipment.items_json or "[]"),
        },
        "messages": [_serialize_message(m) for m in conv.messages],
        "timeline": [
            {
                "id": t.id,
                "source": t.source,
                "event_type": t.event_type,
                "detail": t.detail,
                "created_at": t.created_at.isoformat() if t.created_at else None,
            }
            for t in timeline
        ],
        "voice_calls": [
            {
                "id": v.id,
                "provider": v.provider,
                "status": v.status,
                "language": v.language,
                "phone_masked": v.phone_masked,
                "script_text": v.script_text,
                "dtmf_input": v.dtmf_input,
                "captured_outcome": v.captured_outcome,
                "cost_inr": v.cost_inr,
                "created_at": v.created_at.isoformat() if v.created_at else None,
            }
            for v in voice_calls
        ],
    }


@app.post("/api/conversations/{conversation_id}/customer-message")
def simulator_customer_message(
    conversation_id: str,
    body: CustomerMessageRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """WhatsApp-style simulator endpoint for interactive testing from the Ops Console."""
    conv = db.get(Conversation, conversation_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found")

    key = get_eval_api_key(conv.id) or (get_settings().TMS_API_KEY if not conv.is_eval else None)
    client = _make_tms_client(request, api_key=key) if key else None
    try:
        replies = process_customer_turn(db, conv, body.text, tms_client=client)
    finally:
        if client:
            client.close()
    return {"messages": [_serialize_message(m) for m in replies], "state": conv.state, "outcome": conv.outcome}


@app.post("/api/conversations/{conversation_id}/takeover")
def toggle_takeover(
    conversation_id: str, body: TakeoverRequest, db: Session = Depends(get_db)
) -> dict[str, Any]:
    conv = db.get(Conversation, conversation_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    conv = set_human_takeover(db, conv, enabled=body.enabled, agent_name=body.agent_name)
    return {"id": conv.id, "human_takeover": conv.human_takeover, "state": conv.state}


@app.post("/api/conversations/{conversation_id}/agent-reply")
def human_agent_reply(
    conversation_id: str, body: HumanReplyRequest, db: Session = Depends(get_db)
) -> dict[str, Any]:
    conv = db.get(Conversation, conversation_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return send_human_reply(db, conv, body.text, agent_name=body.agent_name)


@app.post("/api/conversations/{conversation_id}/reminder")
def trigger_reminder(conversation_id: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    conv = db.get(Conversation, conversation_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return send_reminder(db, conv)


@app.post("/api/conversations/{conversation_id}/voice-call")
def api_trigger_voice_call(
    conversation_id: str,
    body: VoiceCallRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    conv = db.get(Conversation, conversation_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    key = get_eval_api_key(conv.id) or (get_settings().TMS_API_KEY if not conv.is_eval else None)
    client = _make_tms_client(request, api_key=key) if key else None
    try:
        return trigger_voice_call(db, conv, simulated_dtmf=body.simulated_dtmf, tms_client=client)
    finally:
        if client:
            client.close()


@app.post("/api/demo/conversations")
def create_demo_conversation(
    body: DemoCreateRequest, request: Request, db: Session = Depends(get_db)
) -> dict[str, Any]:
    """Start a fresh interactive WhatsApp chat (optionally backed by a live TMS sandbox NDR)."""
    key = get_settings().TMS_API_KEY
    tms_timeline: list[dict[str, Any]] = []
    if body.use_live_tms and key:
        client = _make_tms_client(request, api_key=key)
        try:
            ndr = client.create_sandbox_ndr(
                reason_code=body.reason_code,
                language=body.language if body.language != "hinglish" else "hi",
                customer_name=body.customer_name,
            )
            shipment_data = client.get_shipment(ndr["awb"])
            tms_timeline = shipment_data.get("timeline") or []
            shipment = upsert_shipment_from_ndr(db, ndr, shipment_data=shipment_data, raw_source="tms_live")
        finally:
            client.close()
    else:
        import uuid

        awb = f"DLVSIM{uuid.uuid4().hex[:6].upper()}"
        remark_map = {
            "CUSTOMER_NOT_REACHABLE": "Phone switched off, no answer at door",
            "ADDRESS_ISSUE": "Pincode mismatch",
            "FUTURE_DELIVERY_REQUESTED": "Customer asked to come later",
            "CUSTOMER_REFUSED": "Customer says not ordered",
            "COD_NOT_READY": "Customer did not have cash",
        }
        ndr = {
            "ndr_id": f"NDRSIM{uuid.uuid4().hex[:6].upper()}",
            "awb": awb,
            "brand": body.brand,
            "reason_code": body.reason_code,
            "courier_remark": body.courier_remark or remark_map.get(body.reason_code, "Failed attempt"),
            "attempt_no": 1,
            "payment_mode": "COD",
            "cod_amount": body.cod_amount,
            "customer": {
                "name": body.customer_name,
                "phone": "9876543210",
                "preferred_language": None if body.language == "hinglish" else body.language,
            },
            "address": {"line1": "24, MG Road", "city": "Bengaluru", "pincode": "560001"},
            "items": [{"sku": "SKU1001", "name": "Wireless earbuds", "qty": 1}],
        }
        shipment = upsert_shipment_from_ndr(db, ndr, raw_source="simulator")

    conv, msgs = start_conversation(
        db,
        shipment,
        language_override=body.language,
        is_eval=False,
        tms_api_key_ref=key if body.use_live_tms else None,
        tms_timeline=tms_timeline,
    )
    policy = get_brand_policy(db, shipment.brand)
    summary = _serialize_conversation_summary(conv, shipment)
    summary["max_reminders"] = policy.max_reminders
    return {
        "conversation": summary,
        "messages": [_serialize_message(m) for m in msgs],
    }


# ---------------------------------------------------------------------------
# TMS Sync, Webhook, Pincode Check (Bonus), Brand Config (G2), Eval (G1)
# ---------------------------------------------------------------------------
@app.post("/api/tms/sync")
def api_sync_tms(body: SyncRequest, request: Request, db: Session = Depends(get_db)) -> dict[str, Any]:
    key = body.tms_api_key or get_settings().TMS_API_KEY
    if not key:
        raise HTTPException(status_code=400, detail="TMS_API_KEY not configured")
    client = _make_tms_client(request, api_key=key)
    try:
        return sync_ndr_from_tms(db, client, max_items=body.max_items)
    except TMSError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    finally:
        client.close()


@app.post("/api/tms/sandbox/tenants")
def api_create_sandbox_tenant(body: SandboxTenantRequest, request: Request) -> dict[str, Any]:
    """Mint a fresh sandbox tenant API key via POST /v1/sandbox/tenants."""
    client = _make_tms_client(request, api_key="")
    try:
        return client.create_sandbox_tenant(body.name)
    except (TMSError, ValueError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    finally:
        client.close()


@app.post("/api/tms/webhooks")
def api_register_tms_webhook(body: WebhookRegisterRequest, request: Request) -> dict[str, Any]:
    """Register a webhook callback URL with the TMS via POST /v1/webhooks."""
    key = body.tms_api_key or get_settings().TMS_API_KEY
    if not key:
        raise HTTPException(status_code=400, detail="TMS_API_KEY not configured")
    url = body.url.strip()
    if not (url.startswith("https://") or url.startswith("http://")):
        raise HTTPException(status_code=400, detail="Webhook URL must start with http:// or https://")
    client = _make_tms_client(request, api_key=key)
    try:
        return client.register_webhook(url)
    except TMSError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    finally:
        client.close()


def _check_signature(request: Request, secret: str, raw: bytes) -> None:
    stamp = request.headers.get("X-Timestamp", "")
    expected = hmac.new(secret.encode(), stamp.encode() + b"." + raw, hashlib.sha256).hexdigest()
    fresh = stamp.isdigit() and abs(time.time() - int(stamp)) <= 300
    if not fresh or not hmac.compare_digest(request.headers.get("X-Signature", "").encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="Bad signature or stale timestamp")


@app.post("/api/webhooks/tms")
async def tms_webhook_receiver(request: Request, db: Session = Depends(get_db)) -> dict[str, Any]:
    """Receive ndr.created webhook events from TMS (supplemented by polling)."""
    expected_secret = get_settings().TMS_WEBHOOK_SECRET
    if not expected_secret:
        raise HTTPException(status_code=503, detail="Webhook disabled: no TMS_WEBHOOK_SECRET. Use polling.")
    elif not get_settings().TMS_WEBHOOK_HMAC:
        provided = request.headers.get("X-Webhook-Secret", "")
        if not provided:
            auth = request.headers.get("Authorization", "")
            if auth.lower().startswith("bearer "):
                provided = auth[7:].strip()
        if not hmac.compare_digest(provided, expected_secret):
            raise HTTPException(status_code=401, detail="Invalid webhook secret")

    raw = await request.body()
    if get_settings().TMS_WEBHOOK_HMAC:
        _check_signature(request, expected_secret, raw)
    digest = hashlib.sha256(raw).hexdigest()
    if db.query(AuditLog).filter(AuditLog.category == f"wh:{digest[:24]}").first():
        return {"status": "duplicate_ignored"}
    try:
        payload = json.loads(raw)
        assert isinstance(payload, dict)
    except (ValueError, AssertionError):
        raise HTTPException(status_code=400, detail="Expected a JSON object")
    db.add(AuditLog(category=f"wh:{digest[:24]}", awb=None, payload_masked="replay marker"))
    db.add(
        AuditLog(
            category="webhook",
            awb=payload.get("awb") or (payload.get("data") or {}).get("awb"),
            payload_masked=mask_pii(json.dumps(payload, ensure_ascii=False)),
        )
    )
    ndr = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    if ndr.get("awb"):
        shipment, conv, is_new = ensure_conversation_for_ndr(db, ndr, raw_source="webhook")
        if is_new:
            return {"status": "ingested", "conversation_id": conv.id, "awb": shipment.awb}
        record_timeline(
            db,
            shipment.awb,
            "WEBHOOK_DUPLICATE_IGNORED",
            "Duplicate ndr.created webhook ignored idempotently",
            conversation_id=conv.id,
            source="tms",
        )
        db.commit()
        return {"status": "duplicate_ignored", "conversation_id": conv.id, "awb": shipment.awb}
    db.commit()
    return {"status": "ignored"}


@app.get("/api/webhooks/whatsapp")
def whatsapp_webhook_verify(
    hub_mode: str | None = Query(default=None, alias="hub.mode"),
    hub_verify_token: str | None = Query(default=None, alias="hub.verify_token"),
    hub_challenge: str | None = Query(default=None, alias="hub.challenge"),
):
    """Meta WhatsApp webhook verification handshake."""
    expected = get_settings().WHATSAPP_VERIFY_TOKEN
    if not expected:
        raise HTTPException(status_code=503, detail="WhatsApp webhook disabled: no WHATSAPP_VERIFY_TOKEN")
    if hub_mode == "subscribe" and hub_verify_token and hmac.compare_digest(hub_verify_token, expected):
        return PlainTextResponse(hub_challenge or "", status_code=200)
    raise HTTPException(status_code=403, detail="Webhook verification failed")


@app.post("/api/webhooks/whatsapp")
async def whatsapp_webhook_receiver(request: Request, db: Session = Depends(get_db)) -> dict[str, Any]:
    """Receive Meta WhatsApp delivery status updates and inbound customer replies."""
    secret = get_settings().WHATSAPP_APP_SECRET
    if not secret:
        raise HTTPException(status_code=503, detail="WhatsApp webhook disabled: no WHATSAPP_APP_SECRET")
    raw = await request.body()
    if not verify_meta_signature(raw, request.headers.get("X-Hub-Signature-256"), secret):
        raise HTTPException(status_code=401, detail="Invalid X-Hub-Signature-256")
    try:
        payload = json.loads(raw)
        assert isinstance(payload, dict)
    except (ValueError, AssertionError):
        raise HTTPException(status_code=400, detail="Expected a JSON object")

    key = get_settings().TMS_API_KEY
    client = _make_tms_client(request, api_key=key) if key else None
    try:
        stats = handle_meta_webhook_payload(db, payload, tms_client=client)
    finally:
        if client:
            client.close()
    return {"status": "ok", **stats}


@app.post("/api/webhooks/payments")
async def payment_callback(request: Request, db: Session = Depends(get_db)) -> dict[str, Any]:
    """Trusted payment provider only. Signature = HMAC-SHA256(secret, "<timestamp>.<body>")."""
    secret = get_settings().PAYMENT_WEBHOOK_SECRET
    if not secret:
        raise HTTPException(status_code=503, detail="Payment callback disabled")
    raw = await request.body()
    _check_signature(request, secret, raw)
    body = json.loads(raw)
    event_id = str(body.get("event_id") or "")
    if not event_id:
        raise HTTPException(status_code=422, detail="event_id required")
    marker = "pay:" + hashlib.sha256(event_id.encode()).hexdigest()[:24]
    if db.query(AuditLog).filter(AuditLog.category == marker).first():
        return {"status": "duplicate_event"}
    shipment = db.get(Shipment, str(body.get("awb")))
    state = {"success": "PAYMENT_CONFIRMED", "failed": "PAYMENT_FAILED"}.get(body.get("status"))
    if shipment is None or state is None:
        raise HTTPException(status_code=422, detail="Unknown awb or status")
    if shipment.payment_mode not in ("PREPAID_PENDING", "PAYMENT_FAILED"):
        return {"status": "ignored", "payment_state": shipment.payment_mode}  # replay or late event
    shipment.payment_mode = state
    db.add(AuditLog(category=marker, awb=shipment.awb, payload_masked="event marker"))
    record_timeline(db, shipment.awb, state, "Verified payment provider callback", source="payments")
    db.commit()
    return {"status": "ok", "payment_state": state}


@app.get("/api/pincodes/{pincode}")
def api_check_pincode(pincode: str, request: Request) -> dict[str, Any]:
    """Bonus: Live pincode serviceability lookup."""
    pin = pincode.strip()
    if not pin.isdigit() or len(pin) != 6:
        return {"pincode": pin, "valid": False, "serviceable": False, "source": "format_check"}
    key = get_settings().TMS_API_KEY
    if key:
        client = _make_tms_client(request, api_key=key)
        try:
            res = client.check_pincode(pin)
            res["source"] = "tms"
            return res
        except TMSError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        finally:
            client.close()
    serviceable = pin not in ("999999", "000000")
    return {"pincode": pin, "valid": True, "serviceable": serviceable, "source": "offline_fallback"}


@app.get("/api/brands")
def api_list_brands(db: Session = Depends(get_db)) -> dict[str, Any]:
    return {"items": list_brand_policies(db)}


@app.put("/api/brands/{brand_name}")
def api_update_brand(
    brand_name: str, body: BrandUpdateRequest, db: Session = Depends(get_db)
) -> dict[str, Any]:
    updates = {k: v for k, v in body.model_dump().items() if v is not None}
    return upsert_brand_policy(db, brand_name, updates)


@app.get("/api/eval/report")
def api_get_eval_report() -> dict[str, Any]:
    path = Path(get_settings().EVAL_REPORT_PATH)
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return {"status": "not_run_yet"}


@app.post("/api/eval/run")
def api_run_eval() -> dict[str, Any]:
    from eval.run_eval import run_evaluation

    return run_evaluation()


@app.get("/api/audit-logs")
def api_audit_logs(category: str | None = None, db: Session = Depends(get_db)) -> dict[str, Any]:
    q = db.query(AuditLog)
    if category:
        q = q.filter(AuditLog.category == category)
    rows = q.order_by(AuditLog.id.desc()).limit(50).all()
    return {
        "items": [
            {
                "id": r.id,
                "category": r.category,
                "awb": r.awb,
                "payload_masked": r.payload_masked,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in rows
        ]
    }
