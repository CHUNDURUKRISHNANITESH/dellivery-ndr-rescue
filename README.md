# Dellivery NDR Rescue — Multilingual WhatsApp Agent & Ops Console

An AI-powered NDR (Non-Delivery Report) rescue system built for **Dellivery** to recover failed COD deliveries on WhatsApp in **English, Hinglish, Hindi (Devanagari), and Tamil (தமிழ்)**, write confirmed outcomes idempotently back to the TMS, and give the ops desk a live console with human takeover.

## Live Deployment & Test Access

- **Live URL:** https://dellivery-ndr-rescue-7px9.onrender.com
- **Health Check:** https://dellivery-ndr-rescue-7px9.onrender.com/health *(open, no auth required)*
- **Ops Console Login (Basic Auth):** Enter any username (e.g., `admin`) and the `OPS_PASSWORD` configured in Render *(shared in the submission notes — never committed to Git)*.
- **Open Endpoints (exempt from `OPS_PASSWORD`):** `/health`, `/api/eval/conversations`, `/api/eval/conversations/{id}/messages`, `/api/webhooks/*`.
- **Default Safety Mode:** `DRY_RUN=true` and `SEED_DEMO_DATA=false` on the deployed instance. Synced `tms_sync` NDRs remain safely `queued`; you can test the full live TMS sandbox flow immediately via **`+ New WhatsApp Chat` → Create real NDR in live TMS sandbox**.

## Feature Status

| Feature | Status | Notes |
| :--- | :--- | :--- |
| **Resilient TMS Client (`app/tms_client.py`)** | **Live & Verified** | Sliding-window rate limit (28 rpm), exponential backoff + jitter, `429 Retry-After`, pagination, deterministic `Idempotency-Key`, write-ahead ledger, lost-response `GET` verification. |
| **Multilingual Agent (EN / Hinglish / HI / TA)** | **Live & Verified** | Tailored openings for all 5 NDR reasons, confirmation before write, IST non-Sunday dates (`today..today+3`), multi-turn address + pincode validation, max 1 reminder then escalate. |
| **Safety Guardrails** | **Live & Verified** | Global `PIIMaskingFilter`, no-promise blocker across all 4 languages, `STOP` opt-out suppression across live shipments, `eval`/`pilot_seed` isolation from live phone suppression, `SUPPRESSED_OPT_OUT` timeline audit. |
| **Ops Console & Simulator** | **Live & Verified** | Deployed on Render (`DLVS2DC74150` verified live end-to-end → `REATTEMPT_SCHEDULED` with idempotency key). |
| **Automated Eval Hooks** | **Live & Verified** | Exact contract on `/api/eval/conversations` and `/messages`; in-memory TTL API key isolation (only `sha256:` stored in SQLite). |
| **Meta WhatsApp Outbound Sender (`app/whatsapp_sender.py`)** | **Implemented, Gated** | Atomic `queued → sending` claim, Fernet phone decryption, template + text support, no auto-retry on `unknown`. Gated by `DRY_RUN=true`; templates `ndr_opening_v1` / `ndr_reminder_v1` (`en`) submitted and **In review** by Meta. |
| **Meta WhatsApp Inbound Webhook (`app/whatsapp_webhook.py`)** | **Live & Verified** | `GET` handshake and HMAC-SHA256 `POST` signature verification (`messages` v27.0 test webhook returned `200 OK` on Render after secret rotation). |
| **Per-Brand Policy Engine & Pincode Checker** | **Live & Verified** | Editable live in the Ops Console; validates pincodes via `GET /v1/pincodes/{pincode}` before address writes. |
| **Payment Settlement & Voice IVR Fallback** | **Simulated / Stubbed** | Prepaid switches stay `PREPAID_PENDING` until signed `/api/webhooks/payments` callback arrives; voice calls run in simulator mode (Twilio REST call not yet wired). |
| **Database Persistence on Render** | **Ephemeral SQLite** | Free-tier Render uses local SQLite (`dellivery_ndr.db`); resets on restart/redeploy. Set `DATABASE_URL` to PostgreSQL for durable production storage. |

## Required Automated Evaluation Hooks

Enabled via `ENABLE_EVAL_HOOKS=true` (default `true`):

| Endpoint | Request Body | Response |
| :--- | :--- | :--- |
| `POST /api/eval/conversations` | `{"awb": "...", "tms_api_key": "..."}` | `{"conversation_id": "...", "messages": [{"text": "..."}]}` |
| `POST /api/eval/conversations/{id}/messages` | `{"text": "..."}` | `{"messages": [{"text": "..."}]}` |

Both endpoints isolate the supplied `tms_api_key` per conversation in memory, fetch live NDR/shipment state from `TMS_BASE_URL`, validate pincodes before address updates, and perform idempotent write-backs.

## Quickstart (Local)

```bash
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env        # Configure keys locally (never commit .env)
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

Open `http://localhost:8000` for the Ops Console & WhatsApp Simulator.

### Environment Variables

See [`.env.example`](.env.example) for all options. Key variables for Render deployment ([`render.yaml`](render.yaml)):

- **TMS:** `TMS_BASE_URL`, `TMS_API_KEY`, `ENABLE_TMS_POLLER`, `TMS_WEBHOOK_SECRET`
- **Security & Controls:** `OPS_PASSWORD`, `DRY_RUN` (default `true`), `LIVE_ALLOWLIST`, `PHONE_HASH_SALT`, `SEED_DEMO_DATA`, `QUIET_HOURS_START` / `QUIET_HOURS_END` (IST)
- **WhatsApp (Meta Cloud API):** `WHATSAPP_PHONE_ENCRYPTION_KEY` (Fernet key), `WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_VERIFY_TOKEN`, `WHATSAPP_APP_SECRET`, `WHATSAPP_OPENING_TEMPLATE_NAME`, `WHATSAPP_REMINDER_TEMPLATE_NAME`, `WHATSAPP_TEMPLATE_LANGUAGE` (`en`)
- **Optional LLM fallback:** `LLM_PROVIDER` (`none` | `openai` | `gemini`), `OPENAI_API_KEY` / `GEMINI_API_KEY`
- **Database:** `DATABASE_URL` (defaults to SQLite; supports PostgreSQL)

## Run Tests & Eval

```bash
python -m pytest -v     # 87 tests passing
python eval/run_eval.py # 300-conversation eval harness
```

### Latest Automated Test & Eval Summary

| Metric | Result | Notes |
| :--- | :---: | :--- |
| Automated test suite (`pytest`) | **87 passed** | TMS resilience, agent flows, safety, `STOP` isolation, encrypted contacts, Meta sender & webhook |
| Dev eval outcome accuracy (n=300) | **100.0%** (300/300) | Measured on dev pack; expect lower accuracy on unseen phrasing |
| Pincode rejection accuracy | **100.0%** (11/11) | Never treats failed/unserviceable lookups as serviceable |
| `STOP` opt-out suppression | **100.0%** (15/15) | Phone-level across live shipments, isolated from eval/seed |
| Forbidden promise violations | **0** | Checked on all outbound assistant and human replies |
| Cost per rescued shipment | **₹1.73** | Target < ₹10.00 (deterministic fast-path + optional masked LLM) |

## Docs

- **Architecture & Data Model:** [`ARCHITECTURE.md`](ARCHITECTURE.md)
- **Discovery Note:** [`docs/discovery.md`](docs/discovery.md)
- **Walkthrough Q&A:** [`docs/architecture.md`](docs/architecture.md)

## AI Usage Log

| Stage | How AI Tools Were Used | Human Verification & Corrections |
| :--- | :--- | :--- |
| **Scaffolding & Core Modules** | Accelerated FastAPI endpoints, multilingual templates (`EN`/`Hinglish`/`HI`/`TA`), Ops Console UI, and TMS retry/idempotency client. | Reviewed all TMS write-back paths, eval hook contracts, and API key isolation (in-memory TTL store, SHA-256 fingerprint only in DB). |
| **Live Testing & Bug Discovery** | Traced why live test shipments (`DLVS99633B64`, `DLVS230DF623`) were auto-marked `opted_out` despite TMS returning `opted_out: false`. | Identified root cause in read-only SQLite: an earlier `eval` `STOP` (`DLVS6BFE0C7D`) poisoned shared sandbox phone `XXXXXX1521`. Implemented `ISOLATED_SOURCES`, `SUPPRESSED_OPT_OUT` timeline logging, and 6 regression tests; preserved existing DB records. |
| **WhatsApp Queue & Hardening Review** | Audited `app/outbound.py`, `app/agent.py`, and `app/db.py` for delivery queue bugs. | Fixed `dispatch_queued()` SLA false-overdue bug, `block_reason()` missing `EncryptedContact` & `MAX_ACTIVE_CONVERSATIONS` accounting for queued openings, 10-digit validation mismatch, and added `UNIQUE(message_id, direction)` with legacy SQLite index upgrade + 5 regression tests. |
| **Meta Cloud API & Deployment** | Implemented `app/whatsapp_sender.py` (template/text, atomic claim, fail-closed decryption, `unknown` no-retry) and `app/whatsapp_webhook.py` (handshake, HMAC-SHA256 verification, monotonic status progression, inbound dedupe), updated `render.yaml`, and guided Meta/Render dashboard setup. | Caught template language mismatch (`English` = `en` vs `en_US`), rotated exposed `WHATSAPP_APP_SECRET`, `WHATSAPP_ACCESS_TOKEN`, and `WHATSAPP_VERIFY_TOKEN`, verified Meta's signed `messages` v27.0 test webhook (`200 OK`), and verified a live TMS sandbox reattempt (`DLVS2DC74150` → `REATTEMPT_SCHEDULED`) on Render. |

## Notes on Metrics & Safety

- **"Rescued"** means the TMS reports `DELIVERED`. Accepted re-attempts, address fixes, and verified payments are counted as **"recovery accepted"** in the Ops Console. (The offline eval report counts accepted outcomes.)
- `DRY_RUN=true` stays enabled by default on deployment so automated outreach never fires accidentally.
- Silent customers receive at most **1 reminder** after `REMINDER_AFTER_MINUTES` (default 120) before escalating to ops.
