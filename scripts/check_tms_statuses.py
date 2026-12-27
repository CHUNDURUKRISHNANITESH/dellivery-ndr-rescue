"""Read-only: list the status values your sandbox actually returns. Usage: TMS_API_KEY=... python scripts/check_tms_statuses.py"""
import collections
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from app.tms_client import TMSClient  # noqa: E402
from app.tms_status import map_status  # noqa: E402

client, seen = TMSClient(), collections.Counter()
for ndr_state in ("open", "closed"):
    for ndr in client.fetch_all_ndr_events(status=ndr_state, per_page=50, max_pages=1)[:25]:
        seen[client.get_shipment(ndr["awb"]).get("status")] += 1
for awb in sys.argv[1:]:  # shipments you know are delivered / returned / cancelled
    print(awb, repr(client.get_shipment(awb).get("status")))
for raw, n in seen.items():
    print(f"{raw!r}: {n} -> {map_status(raw)}")
