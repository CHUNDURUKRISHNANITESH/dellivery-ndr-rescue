"""Single place that interprets TMS status strings. Unrecognised values are never counted."""
# Aliases are assumptions until scripts/check_tms_statuses.py confirms the sandbox's values.
_MAP = {
    "DELIVERED": "delivered",
    "DELIVERY_FAILED": "failed", "UNDELIVERED": "failed", "NDR": "failed",
    "RTO": "returned", "RTO_CONFIRMED": "returned", "RTO_INITIATED": "returned", "RTO_DELIVERED": "returned",
    "CANCELLED": "cancelled", "CANCELED": "cancelled",
}
FINAL = ("delivered", "returned", "cancelled")


def map_status(raw: str | None) -> str:
    return _MAP.get(str(raw or "").strip().upper().replace(" ", "_").replace("-", "_"), "unknown")
