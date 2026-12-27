# Architecture & Walkthrough Notes

## System Architecture

```mermaid
flowchart LR
    TMS["Dellivery TMS Sandbox\n(30 rpm, 5xx, paginated)"] -->|"Poll /v1/ndr + Webhook"| ORCH["Agent Orchestrator\n(FastAPI + SQLite/Postgres)"]
    ORCH --> SAFETY["Safety Layer\n(PII Mask, No-Promise, STOP)"]
    ORCH --> NLU["Hybrid Multilingual NLU\n(EN / Hinglish / HI / TA\n+ optional PII-masked LLM)"]
    ORCH --> BRAND["Brand Policy Engine\n(tone, actions, langs)"]
    NLU --> CHAT["WhatsApp-style Web Chat\n& Eval Test Hooks"]
    ORCH --> VOICE["Voice IVR Fallback\n(Bonus, Twilio-ready)"]
    ORCH -->|"Idempotent POST\n(Idempotency-Key + Ledger\n+ GET Verify)"| TMS
    ORCH --> OPS["Ops Console\n(Filters, Takeover, Metrics,\nMerged Timeline)"]
```

## Key Design Decisions

1. **Idempotent Write-Back Under Lost Responses:**
   - Every TMS write derives a deterministic `Idempotency-Key = dlv-{action}-{sha256(awb,action,canonical_payload)[:24]}`.
   - A local write-ahead `idempotency_records` table prevents duplicate POSTs across retries or customer re-confirmations.
   - On HTTP 5xx or transport timeout (where the server may have applied the write before dropping the connection), the client retries with the **exact same key** and, if retries exhaust, verifies actual state via `GET /v1/shipments/{awb}` before escalating.

2. **Hybrid Ingestion (Polling + Webhook):**
   - Because Karan noted webhooks occasionally drop events, paginated polling (`GET /v1/ndr?status=open&page=N&per_page=50`, `next_page` until `null`) is the source of truth under a per-key sliding-window rate limiter (28 rpm < 30 rpm cap).
   - `POST /api/tms/webhooks` registers our callback URL with the TMS (`POST /v1/webhooks`), and `POST /api/tms/sandbox/tenants` wraps `POST /v1/sandbox/tenants` to provision sandbox keys.
   - `POST /api/webhooks/tms` acts as a low-latency trigger, verifies `X-Webhook-Secret` / `Bearer` when `TMS_WEBHOOK_SECRET` is configured, and deduplicates race-safely via `ensure_conversation_for_ndr()`.

3. **Hybrid Multilingual NLU (Why Cost Is ₹1.73 / Rescued Shipment):**
   - Deterministic fast-path handles high-confidence EN, Hinglish (Roman), Hindi (Devanagari), and Tamil (தமிழ்) turns, plus mandatory safety gates (`STOP`, abuse, discount/refund demands) at **₹0 LLM cost**.
   - Optional PII-masked LLM fallback (`OPENAI_API_KEY` or `GEMINI_API_KEY`) activates only on ambiguous free text, keeping average cost well below Ritu's **₹10/rescued shipment** threshold.

4. **Strict Safety Guardrails:**
   - `mask_pii()` scrubs phones, emails, API keys, Aadhaar-like numbers, names, and street addresses in logs (`PIIMaskingFilter`), audit trails, and LLM prompts.
   - Eval tenant API keys (`POST /api/eval/conversations`) are kept in an in-memory TTL store only; SQLite persists only a `sha256:` fingerprint.
   - `enforce_no_promise()` inspects every outbound reply (including human ops replies) to intercept accidental refund/discount/free-delivery promises across all 4 languages.
   - Explicit `STOP` / opt-out commands always win over anger/abuse phrases, immediately invoke `POST /v1/shipments/{awb}/opt-out`, send one confirmation, and suppress all future replies, reminders, and voice calls.
   - Pincode serviceability failures never default to serviceable; live TMS prepaid switches without a returned `payment_link` escalate instead of fabricating a placeholder URL.

---

## Walkthrough Prep (Questions from Ops Head & Engineering)

### 1. Role-play: Explaining a Wrong Reschedule to Ritu (Ops Head)
> *"Ritu, I hear you — a wrong reschedule hurts customer trust and costs us a courier penalty. First, I've paused AI automation on that shipment and pulled its full per-shipment timeline so we can see exactly what happened: the inbound customer text, the parsed slot/date, whether the date was shifted off a Sunday, the confirmation reply we received, and the exact `Idempotency-Key` sent to the TMS. We'll apologize to the customer, correct the slot with their explicit confirmation, and waive any brand friction internally.*
>
> *To make sure it can't repeat: (a) we only write after an explicit confirmation step (`Yes, correct`), (b) we check Sunday & IST `today..+3` constraints before confirming, (c) every write carries a deterministic `Idempotency-Key` with local ledger + GET verification so retries never double-book, and (d) we're adding this exact transcript to our eval harness regression suite and reviewing failure slices weekly."*

### 2. Scoping Trade-offs (5-Day Pilot)
- **Built deeply:** TMS resilience (retries, 429, pagination, lost-response idempotency), multilingual EN/Hinglish/HI/TA flows with confirmation, pincode validation before write, `STOP`/PII/no-promise safety, live Ops Console with human takeover & merged timeline, 300-conv eval harness, per-brand policies, and outbound voice fallback simulator.
- **Explicitly deferred:** Live Meta WhatsApp BSP template verification (simulated web chat matches the real webhook/orchestrator contract), live Razorpay settlement (TMS issues the payment link), and carrier billing/route optimization.

### 3. Week 1 Production Rollout Metrics
1. **Safety & Compliance (must be 100%):** opt-out suppression latency, zero PII in LLM/app logs, zero unauthorized promises.
2. **Integration Health:** TMS 5xx retry recovery rate, 429 count (target 0), duplicate write-back count (target **0**), webhook vs. poll lag.
3. **Rescue Funnel:** Delivery/read rate → response rate (target >65% vs 35% calling baseline) → confirmation rate → **re-attempt success rate** (target >70%) → **RTO rate** (target <24% vs 31%).
4. **Ops & Economics:** Median time to resolve (target <2 hrs), human takeover rate & reasons, silent-after-1-reminder rate (voice fallback pickup), and **₹ cost per rescued shipment** (target <₹10).
