from __future__ import annotations

import json
import time

import httpx

from app.tms_client import RateLimiter, TMSClient


def test_retries_5xx_and_succeeds():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] < 3:
            return httpx.Response(500, json={"error": "boom"})
        return httpx.Response(200, json={"awb": "DLV1", "status": "NDR"})

    http = httpx.Client(transport=httpx.MockTransport(handler), base_url="http://mock-tms")
    client = TMSClient(api_key="k1", base_url="http://mock-tms", http_client=http, backoff_base=0.01)
    res = client.get_shipment("DLV1")
    assert res["awb"] == "DLV1"
    assert calls["n"] == 3


def test_honors_429_retry_after():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "0.1"}, json={"error": "rate"})
        return httpx.Response(200, json={"pincode": "560038", "valid": True, "serviceable": True})

    http = httpx.Client(transport=httpx.MockTransport(handler), base_url="http://mock-tms")
    client = TMSClient(api_key="k2", base_url="http://mock-tms", http_client=http, backoff_base=0.01)
    t0 = time.monotonic()
    res = client.check_pincode("560038")
    assert res["serviceable"] is True
    assert time.monotonic() - t0 >= 0.09
    assert calls["n"] == 2


def test_rate_limiter_enforces_window():
    rl = RateLimiter(max_requests=2, window_seconds=0.25)
    assert rl.acquire() == 0.0
    assert rl.acquire() == 0.0
    waited = rl.acquire()
    assert waited >= 0.2


def test_pagination_follows_next_page():
    seen_pages = []

    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        seen_pages.append(page)
        if page == 1:
            return httpx.Response(
                200,
                json={"data": [{"awb": "A1"}, {"awb": "A2"}], "page": 1, "next_page": 2},
            )
        if page == 2:
            return httpx.Response(
                200,
                json={"data": [{"awb": "A3"}], "page": 2, "next_page": None},
            )
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler), base_url="http://mock-tms")
    client = TMSClient(api_key="k3", base_url="http://mock-tms", http_client=http)
    items = client.fetch_all_ndr_events(per_page=2)
    assert [i["awb"] for i in items] == ["A1", "A2", "A3"]
    assert seen_pages == [1, 2]


def test_idempotent_write_recovers_lost_response_without_double_booking(isolated_db):
    """Simulates a TMS that applies a write on the first call, loses the response, and dedupes by Idempotency-Key."""
    applied_writes = []
    seen_keys = set()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/reattempt"):
            key = request.headers.get("Idempotency-Key")
            assert key, "Idempotency-Key header is mandatory!"
            payload = json.loads(request.content.decode())
            if key not in seen_keys:
                seen_keys.add(key)
                applied_writes.append({"key": key, "payload": payload})
                # Simulate LOST RESPONSE: server wrote it, then timed out!
                raise httpx.ReadTimeout("Simulated dropped response after write succeeded")
            # Retry with SAME key returns deduped success
            return httpx.Response(
                200,
                json={
                    "awb": "DLV999",
                    "status": "REATTEMPT_SCHEDULED",
                    "next_attempt": {"date": payload["date"], "slot": payload["slot"]},
                },
            )
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler), base_url="http://mock-tms")
    client = TMSClient(api_key="k4", base_url="http://mock-tms", http_client=http, backoff_base=0.01)

    res1 = client.schedule_reattempt("DLV999", date="2026-12-28", slot="evening", db=isolated_db)
    # Second identical call hits local idempotency ledger -> zero extra POSTs
    res2 = client.schedule_reattempt("DLV999", date="2026-12-28", slot="evening", db=isolated_db)

    assert len(applied_writes) == 1, "Must NEVER double-reschedule!"
    assert res1["status"] == "REATTEMPT_SCHEDULED"
    assert res2["_deduped_locally"] is True
    assert res1["_idempotency_key"] == res2["_idempotency_key"]


def test_create_sandbox_tenant_omits_auth_header():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["path"] = request.url.path
        seen["auth"] = request.headers.get("Authorization")
        seen["body"] = json.loads(request.content.decode())
        return httpx.Response(201, json={"tenant": "demo-pilot", "api_key": "tms_new_key_123"})

    http = httpx.Client(transport=httpx.MockTransport(handler), base_url="http://mock-tms")
    client = TMSClient(api_key="", base_url="http://mock-tms", http_client=http)
    res = client.create_sandbox_tenant("demo-pilot")
    assert seen["method"] == "POST"
    assert seen["path"] == "/v1/sandbox/tenants"
    assert seen["auth"] is None
    assert seen["body"] == {"name": "demo-pilot"}
    assert res["api_key"] == "tms_new_key_123"


def test_verify_address_normalizes_whitespace_on_lost_response(isolated_db):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/address"):
            raise httpx.ReadTimeout("dropped")
        if request.method == "GET" and request.url.path == "/v1/shipments/DLVADDR9":
            return httpx.Response(
                200,
                json={
                    "awb": "DLVADDR9",
                    "address": {
                        "line1": "Flat  302,   Shanti Apartments",
                        "landmark": "SBI ATM",
                        "city": "Mumbai",
                        "pincode": "400021",
                    },
                },
            )
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler), base_url="http://mock-tms")
    client = TMSClient(api_key="k5", base_url="http://mock-tms", http_client=http, backoff_base=0.01)
    res = client.update_address(
        "DLVADDR9",
        line1="Flat 302, Shanti Apartments",
        landmark="SBI ATM",
        city="Mumbai",
        pincode="400021",
        db=isolated_db,
    )
    assert res["_recovered_via_verify"] is True


def test_honors_http_date_retry_after():
    import datetime as dt
    from email.utils import format_datetime

    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            retry_at = dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=0.3)
            return httpx.Response(
                429, headers={"Retry-After": format_datetime(retry_at, usegmt=True)}, json={"error": "rate"}
            )
        return httpx.Response(200, json={"awb": "DLVHTTP", "status": "NDR"})

    http = httpx.Client(transport=httpx.MockTransport(handler), base_url="http://mock-tms")
    client = TMSClient(api_key="k6", base_url="http://mock-tms", http_client=http, backoff_base=0.01)
    res = client.get_shipment("DLVHTTP")
    assert res["awb"] == "DLVHTTP"
    assert calls["n"] == 2
