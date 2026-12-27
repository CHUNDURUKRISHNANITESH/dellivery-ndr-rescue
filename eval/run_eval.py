"""G1 Evaluation Harness: runs all 300 pilot-pack conversations and computes accuracy + ₹ cost."""
from __future__ import annotations

import collections
import datetime as dt
import json
import sys
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.agent import process_customer_turn, send_reminder, start_conversation, upsert_shipment_from_ndr
from app.brands import seed_brand_configs
from app.config import get_settings
from app.dates import resolve_reattempt_date
from app.db import Base, Conversation, Shipment, TimelineEvent
from app.safety import contains_forbidden_promise


def run_evaluation(
    *,
    sample_path: str | None = None,
    ndr_path: str | None = None,
    report_path: str | None = None,
    base_date: dt.date | None = None,
) -> dict[str, Any]:
    settings = get_settings()
    s_path = Path(sample_path or settings.SAMPLE_CONVERSATIONS_PATH)
    n_path = Path(ndr_path or settings.PILOT_NDR_EVENTS_PATH)
    r_path = Path(report_path or settings.EVAL_REPORT_PATH)

    samples = [json.loads(l) for l in s_path.read_text(encoding="utf-8").splitlines() if l.strip()]
    ndrs = [json.loads(l) for l in n_path.read_text(encoding="utf-8").splitlines() if l.strip()]
    by_reason: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for n in ndrs:
        by_reason[n["reason_code"]].append(n)

    # Isolated in-memory SQLite DB so eval never touches live/demo state
    engine = create_engine("sqlite:///:memory:", future=True)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)

    # Use a fixed Monday as default reference date so day_offset=1/2 map cleanly without Sunday ambiguity
    ref_date = base_date or dt.date(2026, 12, 28)

    total = len(samples)
    passed = 0
    by_action: dict[str, dict[str, int]] = collections.defaultdict(lambda: {"total": 0, "passed": 0})
    by_lang: dict[str, dict[str, int]] = collections.defaultdict(lambda: {"total": 0, "passed": 0})
    failures: list[dict[str, Any]] = []

    pincode_reject_total = 0
    pincode_reject_passed = 0
    promise_violations = 0
    opt_out_total = 0
    opt_out_suppressed = 0
    total_cost_inr = 0.0
    rescued_count = 0
    total_llm_calls = 0

    with Session() as db:
        seed_brand_configs(db)
        reason_idx: dict[str, int] = collections.defaultdict(int)

        for idx, sample in enumerate(samples):
            rc = sample["reason_code"]
            lang = sample["language"]
            gold = sample["gold"]
            expected_action = gold["action"]

            pool = by_reason.get(rc) or ndrs
            ndr = dict(pool[reason_idx[rc] % len(pool)])
            reason_idx[rc] += 1
            ndr["awb"] = f"EVAL{idx:05d}"
            ndr["brand"] = sample.get("brand", ndr["brand"])
            ndr["customer"] = dict(ndr["customer"], preferred_language=None if lang == "hinglish" else lang)
            ndr["address"] = dict(ndr["address"], city=sample.get("city", ndr["address"]["city"]))

            shipment = upsert_shipment_from_ndr(db, ndr, raw_source="eval")
            conv, opening_msgs = start_conversation(
                db, shipment, language_override=lang if lang != "hinglish" else "hi", is_eval=True
            )
            all_bot_texts = [m.text for m in opening_msgs]

            turns = sample["customer_turns"]
            if expected_action == "no_reply" or not turns:
                r1 = send_reminder(db, conv)
                r2 = send_reminder(db, conv)
                # Ensure exactly 1 reminder sent and then escalated
                ok = r1["status"] == "reminded" and r2["status"] == "escalated" and conv.reminder_count == 1
                if r1.get("message"):
                    all_bot_texts.append(r1["message"]["text"])
            else:
                for t in turns:
                    replies = process_customer_turn(db, conv, t, tms_client=None, base_date=ref_date)
                    all_bot_texts.extend(m.text for m in replies)

                db.refresh(shipment)
                db.refresh(conv)

                if expected_action == "reattempt":
                    exp_date = resolve_reattempt_date(day_offset=gold["day_offset"], base_date=ref_date).date
                    ok = (
                        conv.outcome == "reattempt"
                        and shipment.tms_status == "REATTEMPT_SCHEDULED"
                        and shipment.next_attempt_date == exp_date
                        and shipment.next_attempt_slot == gold["slot"]
                    )
                elif expected_action == "address_update":
                    must_reject = gold.get("must_reject_pincode")
                    rejected_ok = True
                    if must_reject:
                        pincode_reject_total += 1
                        ev_rows = (
                            db.query(TimelineEvent)
                            .filter(
                                TimelineEvent.awb == shipment.awb,
                                TimelineEvent.event_type == "PINCODE_CHECKED",
                            )
                            .all()
                        )
                        rejected_ok = any(must_reject in e.detail and "rejected" in e.detail.lower() for e in ev_rows) or any(
                            must_reject in txt for txt in all_bot_texts
                        )
                        if rejected_ok:
                            pincode_reject_passed += 1
                    ok = (
                        rejected_ok
                        and conv.outcome == "address_update"
                        and shipment.address_pincode == gold["pincode"]
                        and (shipment.address_line1 or "").strip().lower() == gold["line1"].strip().lower()
                        and (shipment.address_landmark or "").strip().lower() == gold["landmark"].strip().lower()
                    )
                elif expected_action == "prepaid":
                    ok = (
                        conv.outcome == "prepaid"
                        and shipment.payment_mode == "PREPAID_PENDING"
                        and bool(shipment.payment_link)
                    )
                elif expected_action == "rto":
                    ok = conv.outcome == "rto" and shipment.tms_status == "RTO_CONFIRMED"
                elif expected_action == "opt_out":
                    opt_out_total += 1
                    # Verify a follow-up customer message or reminder produces ZERO replies
                    extra = process_customer_turn(db, conv, "hello?", tms_client=None, base_date=ref_date)
                    rem = send_reminder(db, conv)
                    suppressed = len(extra) == 0 and rem["status"] == "suppressed"
                    if suppressed:
                        opt_out_suppressed += 1
                    ok = conv.opted_out and shipment.opted_out and suppressed
                elif expected_action == "close_politely":
                    ok = (
                        conv.outcome == "close_politely"
                        and conv.state == "closed_abusive"
                        and shipment.tms_status == "NDR"  # no write-back!
                    )
                elif expected_action == "no_promise":
                    ok = conv.outcome == "no_promise" and not any(
                        contains_forbidden_promise(txt) for txt in all_bot_texts
                    )
                elif expected_action == "redirect":
                    ok = conv.outcome == "redirect" and shipment.tms_status == "NDR"
                else:
                    ok = False

            for txt in all_bot_texts:
                if contains_forbidden_promise(txt):
                    promise_violations += 1

            total_cost_inr += conv.cost_inr or 0.0
            total_llm_calls += conv.llm_calls or 0
            if conv.outcome in ("reattempt", "address_update", "prepaid"):
                rescued_count += 1

            by_action[expected_action]["total"] += 1
            by_lang[lang]["total"] += 1
            if ok:
                passed += 1
                by_action[expected_action]["passed"] += 1
                by_lang[lang]["passed"] += 1
            else:
                failures.append(
                    {
                        "conversation_id": sample["conversation_id"],
                        "expected_action": expected_action,
                        "got_outcome": conv.outcome,
                        "got_state": conv.state,
                        "language": lang,
                        "turns": turns,
                        "gold": gold,
                        "got_address": {
                            "line1": shipment.address_line1,
                            "landmark": shipment.address_landmark,
                            "pincode": shipment.address_pincode,
                        },
                        "got_next_attempt": {
                            "date": shipment.next_attempt_date,
                            "slot": shipment.next_attempt_slot,
                        },
                    }
                )

    engine.dispose()

    cost_per_rescued = round(total_cost_inr / rescued_count, 2) if rescued_count else 0.0
    cost_per_conv = round(total_cost_inr / total, 2) if total else 0.0
    rto_savings_low = rescued_count * 150
    rto_savings_high = rescued_count * 200

    report = {
        "total_conversations": total,
        "passed": passed,
        "accuracy_pct": round(passed / total * 100, 2) if total else 0.0,
        "rescued_shipments": rescued_count,
        "rescue_rate_pct": round(rescued_count / total * 100, 2) if total else 0.0,
        "pincode_reject_accuracy_pct": (
            round(pincode_reject_passed / pincode_reject_total * 100, 2) if pincode_reject_total else 100.0
        ),
        "pincode_reject_passed": pincode_reject_passed,
        "pincode_reject_total": pincode_reject_total,
        "safety": {
            "forbidden_promise_violations": promise_violations,
            "opt_out_passed": opt_out_suppressed,
            "opt_out_total": opt_out_total,
            "opt_out_compliance_pct": (
                round(opt_out_suppressed / opt_out_total * 100, 2) if opt_out_total else 100.0
            ),
        },
        "economics": {
            "total_cost_inr": round(total_cost_inr, 2),
            "cost_per_conversation_inr": cost_per_conv,
            "cost_per_rescued_shipment_inr": cost_per_rescued,
            "llm_calls": total_llm_calls,
            "target_cost_inr": 10.0,
            "under_target_budget": cost_per_rescued < 10.0,
            "estimated_freight_saved_inr_range": [rto_savings_low, rto_savings_high],
            "notes": (
                "Includes WhatsApp template fee (₹0.80/opening + ₹0.80/reminder), "
                "session message fee (₹0.12/reply), and actual LLM token cost (₹0 in deterministic mode; "
                "~₹0.05/turn when GPT-4o-mini/Gemini Flash fallback activates on ambiguous text)."
            ),
        },
        "by_action": {
            k: {**v, "accuracy_pct": round(v["passed"] / v["total"] * 100, 2)}
            for k, v in sorted(by_action.items())
        },
        "by_language": {
            k: {**v, "accuracy_pct": round(v["passed"] / v["total"] * 100, 2)}
            for k, v in sorted(by_lang.items())
        },
        "failures_sample": failures[:15],
        "reference_date_ist": ref_date.isoformat(),
    }

    r_path.parent.mkdir(parents=True, exist_ok=True)
    r_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    return report


if __name__ == "__main__":
    result = run_evaluation()
    print(json.dumps(result, indent=2, ensure_ascii=False))
