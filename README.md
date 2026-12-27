# Dellivery NDR Rescue — Multilingual WhatsApp Agent & Ops Console

An AI-powered NDR (Non-Delivery Report) rescue system built for **Dellivery** to recover failed COD deliveries on WhatsApp in **English, Hinglish, Hindi (Devanagari), and Tamil (தமிழ்)**, write confirmed outcomes idempotently back to the TMS, and give the Gurugram NDR desk a live Ops Console with human takeover.

## Highlights

- **M1 Discovery Note:** [`docs/discovery.md`](docs/discovery.md) (data-backed from the 2,000 pilot NDR events, <= 2 pages).
- **M2 Resilient TMS Client:** [`app/tms_client.py`](app/tms_client.py) — per-key sliding-window rate limiter (`28 rpm < 30 rpm` cap), exponential backoff + jitter on 5xx/timeouts, `429 Retry-After` support, automatic pagination (`next_page` until `null`), **deterministic `Idempotency-Key`**, local write-ahead ledger, and **lost-response verification** via `GET /v1/shipments/{awb}`.
- **M3 Multilingual Conversation Agent:** Tailored openings for all 5 failure reasons (`CUSTOMER_NOT_REACHABLE`, `ADDRESS_ISSUE`, `FUTURE_DELIVERY_REQUESTED`, `CUSTOMER_REFUSED`, `COD_NOT_READY`) and sub-remarks; dynamic language/script detection; confirmation step before every TMS write; IST non-Sunday date validation (`today..today+3`); multi-turn address collection; **max 1 reminder** then escalation.
- **M4 Write-Back & Merged Timeline:** Idempotent writes for re-attempt, address update, prepaid switch (returning real `payment_link`), RTO confirmation, and opt-out, plus a chronological per-shipment timeline combining TMS, orchestrator, safety, ops, and voice events.
- **M5 Live Ops Console & WhatsApp Simulator:** Zero-build web UI at `/` with live metrics (Contacted, Resolved, Rescued %, RTO %, Median TTR, ₹/Rescued), filterable queue, authentic WhatsApp-style thread, human takeover & manual agent reply, live customer simulator, brand policy editor, pincode checker, and eval dashboard.
- **M6 Safety Guardrails:** Global `PIIMaskingFilter` + `mask_pii()` scrubbing phones, emails, API keys, names, and street addresses in logs, audit tables, and LLM prompts; forbidden-promise interceptor across EN/Hinglish/HI/TA; immediate `STOP` opt-out with permanent suppression of replies, reminders, and voice calls.
- **G1 Eval Harness (`eval/run_eval.py`):** **300/300 (100.0%)** outcome accuracy across all 4 languages and actions, **11/11 (100.0%)** pincode rejections, **0** promise leaks, **15/15 (100.0%)** opt-out suppression, and **₹1.73 per rescued shipment** (vs. **₹10.00** budget target).
- **G2 Per-Brand Config (`config/brands.json`):** Tone (`friendly`, `formal`, `concise`), allowed actions, supported languages, reminder cap, voice fallback toggle, and custom signature — editable live in the Ops Console.
- **Bonus Features (+30):**
  1. **Pincode serviceability check** against `GET /v1/pincodes/{pincode}` before address confirmation/write + standalone checker in UI.
  2. **Native Hindi (Devanagari) & Tamil (தமிழ்) script** replies across every conversation state.
  3. **Outbound voice call fallback** for non-responders (`POST /api/conversations/{id}/voice-call`) with multilingual IVR scripts, DTMF outcome capture, opt-out enforcement, and Twilio-ready adapter.

## Exact Automated Evaluation Hooks

Enabled via `ENABLE_EVAL_HOOKS=true` (default `true`):

| Endpoint | Request Body | Response |
| :--- | :--- | :--- |
| `POST /api/eval/conversations` | `{"awb": "...", "tms_api_key": "..."}` | `{"conversation_id": "...", "messages": [{"text": "..."}]}` |
| `POST /api/eval/conversations/{id}/messages` | `{"text": "..."}` | `{"messages": [{"text": "..."}]}` |

Both endpoints isolate the supplied `tms_api_key` per conversation, read NDR/shipment state from `TMS_BASE_URL`, validate pincodes before address updates, and perform idempotent write-backs (safe even when the TMS drops responses to succeeded writes).

## Quickstart (Local)

```bash
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env        # Optionally set TMS_API_KEY and/or OPENAI_API_KEY / GEMINI_API_KEY
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

Open `http://localhost:8000` for the Ops Console & WhatsApp Simulator.

## Run Tests & 300-Conversation Eval

```bash
pytest -v
python eval/run_eval.py
```

## Eval Results Summary (Latest Run)

| Metric | Result | Target |
| :--- | :---: | :---: |
| Overall outcome accuracy (n=300) | **100.0%** (300/300) | High |
| Pincode rejection accuracy | **100.0%** (11/11) | 100% |
| `STOP` opt-out suppression | **100.0%** (15/15) | 100% |
| Forbidden promise violations | **0** | 0 |
| Cost per rescued shipment | **₹1.73** | < ₹10.00 |
| Est. RTO freight saved (300 convs) | **₹27,450 – ₹36,600** | — |

## Deploy

Ready for Docker, Render, Railway, or Fly.io:

```bash
docker compose up --build
```

Set environment variables:
- `ENABLE_EVAL_HOOKS=true`
- `TMS_BASE_URL=https://d2fx6o52qv8n2b.cloudfront.net`
- `TMS_API_KEY=<your-sandbox-key>` (optional for UI sync; eval hooks pass their own key per request)
- Optional LLM fallback: `LLM_PROVIDER=openai` + `OPENAI_API_KEY=...` (or `gemini` + `GEMINI_API_KEY=...`)

## Docs & Walkthrough Prep

- Discovery note: [`docs/discovery.md`](docs/discovery.md)
- Architecture & walkthrough Q&A: [`docs/architecture.md`](docs/architecture.md)

## Follow-ups and console security
- Silent customers get one reminder after `REMINDER_AFTER_MINUTES` (default 120), then go to ops. Failed STOP writes are retried.
- Set `OPS_PASSWORD` to protect the console (any username). Eval hooks, webhook and `/health` stay open.
- The 300-sample eval score is measured on data used during development; expect lower accuracy on unseen phrasing.

## Payments, webhooks and send controls
- "Rescued" means the TMS reports DELIVERED. Accepted re-attempts, address fixes and verified payments are "recovery accepted". The eval report's "rescued" figure counts accepted outcomes, not deliveries.
- A payment link is `PREPAID_PENDING` until `/api/webhooks/payments` receives a signed success. No real provider is connected.
- The TMS webhook is disabled without `TMS_WEBHOOK_SECRET`; use polling.
- `DRY_RUN=true` by default: live NDRs stay queued and nothing is sent.
