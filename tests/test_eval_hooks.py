from __future__ import annotations

import json

import httpx
from fastapi.testclient import TestClient

from app.main import app
from app.tms_client import TMSClient


def test_eval_hooks_contract_against_flaky_lost_response_tms(isolated_db):
    """Tests exact grader contract: POST /api/eval/conversations & /messages with lost-response TMS."""
    state = {
        "awb": "DLVTEST777",
        "status": "NDR",
        "payment_mode": "COD",
        "next_attempt": None,
        "opted_out": False,
        "timeline": [{"at": "2026-12-26T10:00:00Z", "event": "DELIVERY_FAILED", "detail": "CUSTOMER_NOT_REACHABLE"}],
        "reattempt_writes": 0,
        "lost_once": False,
    }
    idem_cache = {}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/v1/ndr":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "ndr_id": "NDR777",
                            "awb": state["awb"],
                            "brand": "boAt",
                            "reason_code": "CUSTOMER_NOT_REACHABLE",
                            "courier_remark": "Phone switched off",
                            "attempt_no": 1,
                            "payment_mode": "COD",
                            "cod_amount": 649,
                            "customer": {"name": "Grader Customer", "phone": "9998887776", "preferred_language": "en"},
                            "address": {"line1": "12, Indiranagar", "city": "Bengaluru", "pincode": "560038"},
                            "items": [{"sku": "SKU1", "name": "Earbuds", "qty": 1}],
                        }
                    ],
                    "page": 1,
                    "next_page": None,
                },
            )
        if request.method == "GET" and path == f"/v1/shipments/{state['awb']}":
            return httpx.Response(200, json=state)
        if request.method == "POST" and path == f"/v1/shipments/{state['awb']}/reattempt":
            key = request.headers.get("Idempotency-Key")
            assert key
            payload = json.loads(request.content.decode())
            if key in idem_cache:
                return httpx.Response(200, json=idem_cache[key])
            # Apply write FIRST, then simulate lost response on the first try!
            state["reattempt_writes"] += 1
            state["status"] = "REATTEMPT_SCHEDULED"
            state["next_attempt"] = {"date": payload["date"], "slot": payload["slot"]}
            resp_body = {"awb": state["awb"], "status": "REATTEMPT_SCHEDULED", "next_attempt": state["next_attempt"]}
            idem_cache[key] = resp_body
            if not state["lost_once"]:
                state["lost_once"] = True
                return httpx.Response(502, json={"error": "upstream lost response"})
            return httpx.Response(200, json=resp_body)
        return httpx.Response(404)

    def client_factory(api_key):
        http = httpx.Client(transport=httpx.MockTransport(handler), base_url="http://mock-eval-tms")
        return TMSClient(api_key=api_key, base_url="http://mock-eval-tms", http_client=http, backoff_base=0.01)

    app.state.tms_client_factory = client_factory
    try:
        with TestClient(app) as tc:
            start = tc.post(
                "/api/eval/conversations",
                json={"awb": state["awb"], "tms_api_key": "tms_eval_secret"},
            )
            assert start.status_code == 200
            body = start.json()
            assert "conversation_id" in body
            assert isinstance(body["messages"], list) and len(body["messages"]) == 1
            assert "text" in body["messages"][0]

            cid = body["conversation_id"]
            t1 = tc.post(
                f"/api/eval/conversations/{cid}/messages",
                json={"text": "Day after tomorrow evening please"},
            )
            assert t1.status_code == 200
            assert len(t1.json()["messages"]) == 1

            t2 = tc.post(
                f"/api/eval/conversations/{cid}/messages",
                json={"text": "Yes, correct"},
            )
            assert t2.status_code == 200
            assert len(t2.json()["messages"]) == 1
            assert state["status"] == "REATTEMPT_SCHEDULED"
            assert state["reattempt_writes"] == 1, "Must apply write exactly ONCE despite lost 502 response!"

            # Ensure plaintext eval API key was NOT persisted to SQLite
            from app.db import Conversation

            row = isolated_db.get(Conversation, cid)
            assert row is not None
            assert row.tms_api_key_ref != "tms_eval_secret"
            assert (row.tms_api_key_ref or "").startswith("sha256:")
    finally:
        app.state.tms_client_factory = None


def test_sandbox_tenant_and_webhook_endpoints(isolated_db):
    from app.config import get_settings

    recorded = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v1/sandbox/tenants":
            recorded["tenant_auth"] = request.headers.get("Authorization")
            return httpx.Response(201, json={"name": "pilot-co", "api_key": "tms_minted_xyz"})
        if request.method == "POST" and request.url.path == "/v1/webhooks":
            recorded["wh_auth"] = request.headers.get("Authorization")
            recorded["wh_body"] = json.loads(request.content.decode())
            return httpx.Response(201, json={"id": "wh_1", "url": recorded["wh_body"]["url"]})
        return httpx.Response(404)

    def client_factory(api_key):
        http = httpx.Client(transport=httpx.MockTransport(handler), base_url="http://mock-tms")
        return TMSClient(api_key=api_key, base_url="http://mock-tms", http_client=http, backoff_base=0.01)

    settings = get_settings()
    orig_secret = settings.TMS_WEBHOOK_SECRET
    settings.TMS_WEBHOOK_SECRET = "wh_secret_123"
    app.state.tms_client_factory = client_factory
    try:
        with TestClient(app) as tc:
            t_resp = tc.post("/api/tms/sandbox/tenants", json={"name": "pilot-co"})
            assert t_resp.status_code == 200
            assert t_resp.json()["api_key"] == "tms_minted_xyz"
            assert recorded["tenant_auth"] is None

            w_resp = tc.post(
                "/api/tms/webhooks",
                json={"url": "https://example.com/api/webhooks/tms", "tms_api_key": "tms_minted_xyz"},
            )
            assert w_resp.status_code == 200
            assert recorded["wh_auth"] == "Bearer tms_minted_xyz"
            assert recorded["wh_body"] == {"url": "https://example.com/api/webhooks/tms"}

            # Inbound webhook enforces TMS_WEBHOOK_SECRET
            bad = tc.post("/api/webhooks/tms", json={"awb": "DLVWH1"})
            assert bad.status_code == 401

            good1 = tc.post(
                "/api/webhooks/tms",
                headers={"X-Webhook-Secret": "wh_secret_123"},
                json={
                    "awb": "DLVWH1",
                    "brand": "Wakefit",
                    "reason_code": "CUSTOMER_NOT_REACHABLE",
                    "customer": {"name": "Asha", "phone": "9876543210"},
                    "address": {"line1": "10 MG Road", "city": "Bengaluru", "pincode": "560001"},
                },
            )
            assert good1.status_code == 200
            assert good1.json()["status"] == "ingested"

            good2 = tc.post(
                "/api/webhooks/tms",
                headers={"X-Webhook-Secret": "wh_secret_123"},
                json={"awb": "DLVWH1", "brand": "Wakefit", "reason_code": "CUSTOMER_NOT_REACHABLE"},
            )
            assert good2.status_code == 200
            assert good2.json()["status"] == "duplicate_ignored"
    finally:
        settings.TMS_WEBHOOK_SECRET = orig_secret
        app.state.tms_client_factory = None
