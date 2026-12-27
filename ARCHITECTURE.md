# Architecture — Dellivery NDR Rescue

Multilingual WhatsApp NDR rescue agent, resilient TMS client, Meta WhatsApp Cloud API delivery/webhook layer, and live Ops Console.

## System Diagram

```mermaid
flowchart LR
    TMS["Dellivery TMS API\n(30 rpm, 5xx, paginated)"] -->|"Poll /v1/ndr + Webhook"| ORCH["Agent Orchestrator\n(FastAPI + SQLAlchemy)"]
    ORCH --> SAFETY["Safety Layer\n(PII Mask, No-Promise, STOP)"]
    ORCH --> NLU["Hybrid Multilingual NLU\n(EN / Hinglish / HI / TA\n+ optional masked LLM)"]
    ORCH --> BRAND["Brand Policy Engine\n(tone, actions, langs)"]
    ORCH --> DB[("SQLite / PostgreSQL\n+ Encrypted Contacts")]
    ORCH -->|"queue_whatsapp_message"| SENDER["Meta WhatsApp Sender\n(app/whatsapp_sender.py)"]
    SENDER -->|"Graph API (template/text)"| META["Meta WhatsApp Cloud API"]
    META -->|"HMAC-SHA256 Webhook\n(messages + statuses)"| WEBHOOK["Inbound Webhook\n(app/whatsapp_webhook.py)"]
    WEBHOOK --> ORCH
    ORCH -->|"Idempotent POST\n(Idempotency-Key + Ledger\n+ GET Verify)"| TMS
    ORCH --> VOICE["Voice IVR Fallback\n(simulator / Twilio-ready)"]
    ORCH --> OPS["Ops Console & Eval Hooks\n(Filters, Takeover, Timeline)"]
```

## Data Model

All tables are defined via SQLAlchemy ORM in [`app/db.py`](app/db.py), [`app/outbound.py`](app/outbound.py), and [`app/sla.py`](app/sla.py).

| Table | Primary Key | Key Columns & Purpose |
| :--- | :--- | :--- |
| `shipments` | `awb` | NDR snapshot (`ndr_id`, `brand`, `reason_code`, `courier_remark`, `attempt_no`, `attempted_at`), payment state (`payment_mode`, `cod_amount`, `payment_link`), masked customer phone (`customer_phone_masked`, `customer_phone_last4`), address, TMS status/next attempt, `opted_out`, `raw_source` (`tms_sync`, `webhook`, `tms_live`, `simulator`, `eval`, `pilot_seed`). |
| `conversations` | `id` | FK `awb -> shipments.awb`. Tracks `brand`, `reason_code`, `language`, `state` (`queued`, `awaiting_customer`, `awaiting_confirmation`, `awaiting_address`, `awaiting_pincode`, `reminded`, `resolved`, `rto_confirmed`, `opted_out`, `closed_abusive`, `escalated`, `human_takeover`), `outcome`, `pending_action_json`, `slots_json`, `reminder_count`, `human_takeover`, `opted_out`, `is_eval`, SHA-256 fingerprint `tms_api_key_ref`, and cost/LLM counters. |
| `messages` | `id` | FK `conversation_id -> conversations.id`. Stores `role` (`assistant`, `customer`, `human_agent`, `system`), `text`, PII-scrubbed `text_masked`, `channel` (`whatsapp`, `voice`), `intent`, `safety_flags_json`, `cost_inr`. |
| `contacts` | `awb` | Salted SHA-256 `phone_hash` + `opted_out` flag so `STOP` follows a customer across live shipments without storing plaintext phones. `eval` and `pilot_seed` sources are excluded from cross-shipment live suppression. |
| `encrypted_contacts` | `awb` | FK `awb -> shipments.awb`. Fernet-encrypted 10-digit customer phone (`encrypted_phone`) stored only for `LIVE_SOURCES` (`tms_sync`, `webhook`) and decrypted only by the outbound Meta sender. |
| `whatsapp_deliveries` | `id` | FK `message_id -> messages.id` (nullable for unmatched/inbound), FK `conversation_id -> conversations.id`. Tracks `provider`, `direction` (`outbound`, `inbound`), unique `provider_message_id`, unique `provider_event_id`, `status` (`queued`, `sending`, `unknown`, `sent`, `delivered`, `read`, `failed`, `received`), `error_code`. Enforces `UNIQUE(message_id, direction)` (including idempotent index upgrade for legacy SQLite DBs in `init_db()`). |
| `timeline_events` | `id` | Merged per-shipment audit stream across `tms`, `orchestrator`, `safety`, `ops`, `voice`, `whatsapp`, and `payments`. Always PII-masked. |
| `idempotency_records` | `idempotency_key` | Write-ahead ledger (`awb`, `action`, `payload_hash`, `status`, `response_json`, `attempts`) guaranteeing retries and lost responses never double-book TMS writes. |
| `sla_records` | `conversation_id` | First-contact SLA `deadline`, `met` (`None` while queued for provider delivery), and `breach_reason`. |
| `brand_configs` | `brand` | Per-brand `tone`, `allowed_actions_json`, `languages_json`, `max_reminders`, `allow_voice_fallback`, `escalation_sla_minutes`, `signature`. |
| `voice_calls` | `id` | Outbound IVR fallback log (`provider`, `status`, `script_text`, `dtmf_input`, `captured_outcome`, `cost_inr`, masked phone). |
| `audit_logs` | `id` | Masked logs for `llm_prompt`, `safety`, `tms_write`, `webhook`, plus replay markers (`wh:*`, `pay:*`). |

## Core Design Decisions & Trade-offs

### 1. Idempotent TMS Write-Back Under Lost Responses
- Deterministic `Idempotency-Key = dlv-{action}-{sha256(awb,action,canonical_payload)[:24]}` combined with `idempotency_records`.
- Re-sending the same `A` retries with the same key; changing `A -> B -> A` incorporates `_replaces: last_key` so intentional slot reversions are never falsely deduped.
- On 5xx/timeout, the client retries with backoff + `429 Retry-After` support and verifies actual shipment state via `GET /v1/shipments/{awb}` before escalating.

### 2. Source Classification & Phone-Level `STOP` Isolation
- `LIVE_SOURCES = ("tms_sync", "webhook")`: automated live ingestion governed by `DRY_RUN`, `LIVE_ALLOWLIST`, IST quiet hours (`21:00–09:00`), global/brand rate limits, `MAX_ACTIVE_CONVERSATIONS`, encrypted contact storage, and the Meta outbound sender queue.
- `tms_live`: interactive live-TMS sandbox chats created from the Ops Console (`+ New WhatsApp Chat`), which return the opening message immediately for walkthroughs while still participating in phone-level `STOP` protection with other live shipments.
- `ISOLATED_SOURCES = ("eval", "pilot_seed")`: excluded from `contacts` registration and cross-shipment phone-level suppression queries so test `STOP`s never poison live customer numbers sharing a sandbox phone. Each eval/seed shipment still respects its own `shipment.opted_out = True`.
- Every suppression path (same-shipment, cross-shipment phone-level, queued dispatch, pre-send Meta dispatch) logs a `SUPPRESSED_OPT_OUT` timeline event.

### 3. Safe Outbound Meta WhatsApp Delivery
- `DRY_RUN=true` is the default — no Meta API call is made until explicitly disabled.
- `queue_whatsapp_message()` uses a DB unique constraint (`message_id`, `direction`) plus nested-transaction `IntegrityError` handling for race-safe queueing.
- `app/whatsapp_sender.py` performs an atomic conditional claim (`queued -> sending`), re-checks `STOP` suppression, `human_takeover`, `LIVE_ALLOWLIST`, and quiet hours right before dispatch, and decrypts the 10-digit phone solely in memory via `get_encrypted_contact_phone()`.
- Ambiguous outcomes (timeout, transport error, 5xx, missing provider message ID) transition to `status = "unknown"` and are **never auto-retried**, preventing duplicate WhatsApp messages.
- Supports approved Meta `type: "template"` messages (`WHATSAPP_OPENING_TEMPLATE_NAME`, `WHATSAPP_REMINDER_TEMPLATE_NAME`, `WHATSAPP_TEMPLATE_LANGUAGE`) for proactive outreach outside the 24-hour window, with `type: "text"` for in-session replies.
- Inbound `GET`/`POST /api/webhooks/whatsapp` verifies the handshake (`WHATSAPP_VERIFY_TOKEN`), enforces HMAC-SHA256 `X-Hub-Signature-256` (`WHATSAPP_APP_SECRET`), applies monotonic delivery status updates, deduplicates inbound events by `provider_event_id`, and queues replies asynchronously.

### 4. Trade-offs Accepted for the Pilot
- **Ephemeral SQLite on Render free tier:** Chosen for zero-cost deployment during evaluation; data resets on restart/redeploy. Switching to PostgreSQL only requires setting `DATABASE_URL`.
- **Hybrid deterministic + optional LLM NLU:** Deterministic rules handle all 4 languages and safety gates at ₹0 LLM cost (target < ₹10/rescued), trading some recall on highly unusual phrasing (mitigated by optional PII-masked OpenAI/Gemini fallback and human takeover).
- **Simulated payments & voice REST:** Payment links remain `PREPAID_PENDING` until a signed `/api/webhooks/payments` callback arrives, and voice fallback runs in simulator mode (Twilio adapter stubbed).
- **Free-tier cold starts:** Render free instances sleep when idle (~50s wake-up); keep `/health` warm or upgrade plan for production SLAs.
- **Zero-build frontend:** Vanilla HTML/CSS/JS served directly by FastAPI simplifies deployment and avoids build pipelines at the cost of no component framework.

See [`docs/discovery.md`](docs/discovery.md) and [`docs/architecture.md`](docs/architecture.md) for the data discovery note and walkthrough Q&A.
