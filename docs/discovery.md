# Dellivery NDR Rescue Pilot — Discovery Note

**Prepared by:** Forward Deployed Engineer · **Client:** Ritu Malhotra, Head of Last-Mile Operations · **Duration:** 5-day pilot build (4-week field pilot)

## 1. Problem & Baseline (from Pilot Pack, n = 2,000 NDR events)
Roughly 18% of Dellivery's COD orders fail on the first attempt. Our 40-person Gurugram NDR desk dials from spreadsheets and reaches only ~35% of customers—often after the courier has already marked RTO. Each RTO costs the brand ₹150–₹200 in two-way freight (₹3.0L–₹4.0L exposure per 2,000 NDRs; avg COD value ₹926). Brands are churning over RTO rates (~31% on pilot brands).

| Failure Reason | Share | Count | Key Sub-remarks |
| :--- | :---: | :---: | :--- |
| `CUSTOMER_NOT_REACHABLE` | 37.9% | 757 | Phone switched off / no answer |
| `ADDRESS_ISSUE` | 23.1% | 462 | Pincode mismatch (176), no house no. (151), landmark (135) |
| `FUTURE_DELIVERY_REQUESTED` | 13.5% | 270 | Customer asked to deliver later |
| `CUSTOMER_REFUSED` | 13.3% | 266 | Refused at door (136), "not ordered" (130) |
| `COD_NOT_READY` | 12.2% | 245 | No cash on hand |

Notably, **30.7% (613/2,000) of NDRs have no `preferred_language`**, and field ops reports north-Indian customers frequently reply in Roman Hinglish while older UP/Bihar customers use Devanagari and Tamil Nadu customers use Tamil script.

## 2. Users & Stakeholders
- **End Customers (COD buyers):** Need a fast, non-spammy, native-language WhatsApp prompt to pick a slot, fix an address, pay online, or decline cleanly.
- **NDR Desk Agents (40 ops staff, Gurugram):** Need a unified live queue replacing spreadsheets, full conversation + TMS timeline context, and one-click human takeover for escalations, abuse, or non-responders.
- **Ops Head (Ritu Malhotra):** Needs rescue %, RTO trend, median time-to-resolve, SLA breaches, and **₹ cost per rescued shipment** (target: **< ₹10**).
- **TMS Team (Karan):** Needs strict rate-limit compliance (30 rpm/key), retry safety on 5xx, and `Idempotency-Key` headers on every write so couriers never get duplicate runs.
- **Legal & Brand Partners:** Zero PII in third-party LLM prompts/logs; immediate honor of `STOP`; zero unauthorized promises (discounts, refunds, free delivery).

## 3. Today's Process vs. Target Workflow
- **Today:** Failed attempt → spreadsheet export → manual outbound dial (often hours/days later) → 35% connect rate → verbal note → manual TMS update → frequent duplicate reschedules on retry & late RTOs.
- **Target:** Poll TMS (`GET /v1/ndr`, 50/page, supplemented by webhook) → orchestrator starts tailored WhatsApp chat within 30 min in customer's language → collects & **confirms** structured outcome (checking pincode serviceability & IST non-Sunday window first) → **idempotent TMS write-back** → full per-shipment timeline → 1 reminder if silent → outbound voice fallback / ops takeover queue.

## 4. Success Metrics
| Metric | Baseline | 4-Week Target | How Measured |
| :--- | :---: | :---: | :--- |
| Pilot-brand RTO rate | 31% | **< 24%** | Closed RTOs / total pilot COD shipments |
| Re-attempt success rate | ~55% (est.) | **> 70%** | Delivered on next attempt / scheduled re-attempts |
| Customer contact/response rate | 35% | **> 65%** | Replied on WhatsApp or voice fallback |
| Median time to resolve | Hours–1 day | **< 2 hours** | `resolved_at - attempted_at` |
| Duplicate TMS write-backs | Occasional | **0** | Idempotency ledger & TMS timeline audit |
| Cost per rescued shipment | Manual calling | **< ₹10** | Messaging + LLM tokens + infra / rescued count |
| Safety compliance | Unmonitored | **100%** | 0 PII leaks, 0 promises, 100% `STOP` honored |

## 5. Pilot Scope vs. Non-Scope
- **In Scope (5-day build):** Poll + webhook ingestion; resilient TMS client (30 rpm, backoff, pagination, `Idempotency-Key`); multilingual agent (EN, Hinglish, Hindi script, Tamil script) for all 5 NDR reasons; pincode serviceability check before address write; confirmation step; 1-reminder cap + escalation; `STOP` opt-out, abuse polite close, off-topic redirect, no-promise guard; PII masking; per-shipment timeline; live Ops Console with filters, human takeover & metrics; per-brand config; 300-conv eval harness; voice-call fallback hook for non-responders.
- **Out of Scope (Non-Scope):** Production WhatsApp BSP approval/Meta template verification (simulated web chat + adapter ready); live payment gateway settlement (TMS generates the link); courier route optimization / hub manifests; automatic refunds or discount authority; multi-warehouse split shipments; real-time telephony carrier billing (Twilio-ready adapter included).

## 6. Key Risks & Mitigations
| Risk | Impact | Mitigation |
| :--- | :--- | :--- |
| TMS drops response after applying a write | Double reschedule, courier penalty | Deterministic `Idempotency-Key` + local write-ahead ledger; retry exact same key + verify via `GET /v1/shipments/{awb}` |
| Webhook drops NDR events | Missed rescue window | Hybrid ingestion: cursor-based polling every N min is source of truth; webhook is low-latency trigger |
| Unserviceable/typo pincode accepted | Second failed attempt | Always call `GET /v1/pincodes/{pin}` prior to confirming/writing address; reject & re-prompt |
| Sunday / past-date reschedule | TMS 4xx rejection | Strict IST validator (`today` to `today+3`, skip Sundays); politely offer next valid day |
| Wrong language or script mismatch | Ignored messages | Auto-detect language/script from customer's first reply (overrides null/stale TMS language) |
| PII leak to LLM or logs | Legal violation | Regex + field-level `mask_pii()` on LLM prompts, structured log filter, and eval traces |
| Hallucinated refund/discount promise | Brand chargeback | Deterministic policy fast-path + post-generation forbidden-promise blocker across all 4 languages |
| Spamming opted-out customers | Compliance breach | Hard `opted_out` gate before every send, reminder, and voice call + immediate TMS `/opt-out` write |
| Cost > ₹10 / rescued shipment | Finance rejection | Hybrid routing: deterministic NLU handles ~90%+ turns at ₹0 LLM cost; LLM only on ambiguous text |
