"""Real-sandbox check: create test NDRs, chat through your running app, read the TMS back.

Usage: python scripts/live_check.py http://localhost:8000      (or your deployed URL)
Set TMS_API_KEY to reuse a sandbox key; otherwise a new sandbox tenant is created.
"""
import os
import pathlib
import sys

import httpx

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from app.tms_client import TMSClient  # noqa: E402
from app.tms_status import map_status  # noqa: E402


def find(data, *names):
    """Return the first matching field, at any depth (response shapes are undocumented)."""
    if isinstance(data, dict):
        for name in names:
            if data.get(name):
                return data[name]
        for value in data.values():
            found = find(value, *names)
            if found:
                return found
    return None


app_url = (sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000").rstrip("/")
key = os.getenv("TMS_API_KEY")
if not key:
    created = TMSClient(api_key="bootstrap").create_sandbox_tenant("live-check")
    key = find(created, "api_key", "key", "token")
    if not key:
        sys.exit(f"No key found in response, fields were: {list(created)}")
tms = TMSClient(api_key=key)
app = httpx.Client(base_url=app_url, timeout=120)

CASES = [  # name, reason, customer messages, what the TMS should show
    ("English re-attempt", "CUSTOMER_NOT_REACHABLE", ["tomorrow morning", "yes"],
     lambda s: (s.get("next_attempt") or {}).get("slot") == "morning"),
    ("Tamil re-attempt", "CUSTOMER_NOT_REACHABLE", ["நாளை காலை", "ஆம்"],
     lambda s: (s.get("next_attempt") or {}).get("slot") == "morning"),
    ("Payment link", "COD_NOT_READY", ["I will pay online", "yes"],
     lambda s: str(s.get("payment_mode", "")).upper().startswith("PREPAID")),
    ("Return", "CUSTOMER_REFUSED", ["please cancel my order", "yes"],
     lambda s: map_status(s.get("status")) == "returned"),
    ("STOP", "CUSTOMER_NOT_REACHABLE", ["STOP"], lambda s: s.get("opted_out") is True),
]

failed = 0
for name, reason, turns, ok in CASES:
    try:
        ndr = tms.create_sandbox_ndr(reason_code=reason, language="ta" if "Tamil" in name else "en")
        awb = find(ndr, "awb")
        before = tms.get_shipment(awb).get("status")
        start = app.post("/api/eval/conversations", json={"awb": awb, "tms_api_key": key})
        start.raise_for_status()
        chat = start.json()["conversation_id"]
        for text in turns:
            reply = app.post(f"/api/eval/conversations/{chat}/messages", json={"text": text})
            reply.raise_for_status()
            print(f"  > {text}\n  < {' '.join(m['text'] for m in reply.json()['messages'])}")
        shipment = tms.get_shipment(awb)
        passed = ok(shipment)
        after = shipment.get("status")
        print(f"{'PASS' if passed else 'FAIL'} {name} {awb}: status {before!r} -> {after!r} ({map_status(after)})")
        if not passed:
            print("  shipment fields:", {k: shipment.get(k) for k in ("status", "next_attempt", "payment_mode", "opted_out")})
    except Exception as exc:
        passed = False
        print(f"FAIL {name}: {type(exc).__name__}: {exc}")
    failed += not passed
print(f"{len(CASES) - failed}/{len(CASES)} passed")
sys.exit(1 if failed else 0)
