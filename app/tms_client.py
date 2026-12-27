from __future__ import annotations

import collections
import datetime as dt
import hashlib
import json
import logging
import random
import threading
import time
from email.utils import parsedate_to_datetime
from typing import Any

import httpx
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import AuditLog, IdempotencyRecord, utcnow
from app.safety import mask_pii

logger = logging.getLogger("dellivery.tms")


class TMSError(Exception):
    def __init__(self, message: str, status_code: int | None = None, code: str | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code


class TMSNotServiceableError(TMSError):
    pass


class RateLimiter:
    """Thread-safe sliding-window rate limiter (per TMS API key)."""

    def __init__(self, max_requests: int = 28, window_seconds: float = 60.0):
        self.max_requests = max(1, max_requests)
        self.window_seconds = window_seconds
        self._lock = threading.Lock()
        self._timestamps: collections.deque[float] = collections.deque()

    def acquire(self) -> float:
        """Block until a request slot is available. Returns seconds waited."""
        waited = 0.0
        while True:
            with self._lock:
                now = time.monotonic()
                while self._timestamps and now - self._timestamps[0] >= self.window_seconds:
                    self._timestamps.popleft()
                if len(self._timestamps) < self.max_requests:
                    self._timestamps.append(now)
                    return waited
                sleep_for = self.window_seconds - (now - self._timestamps[0]) + 0.02
            time.sleep(max(0.01, sleep_for))
            waited += sleep_for


# Global per-key rate limiters so concurrent requests for the same key share the 30 rpm budget
_limiters_lock = threading.Lock()
_limiters: dict[str, RateLimiter] = {}


def get_rate_limiter(api_key: str, max_per_min: int | None = None) -> RateLimiter:
    limit = max_per_min or get_settings().TMS_RATE_LIMIT_PER_MIN
    key_hash = hashlib.sha256((api_key or "default").encode()).hexdigest()[:16]
    with _limiters_lock:
        if key_hash not in _limiters:
            _limiters[key_hash] = RateLimiter(max_requests=limit, window_seconds=60.0)
        return _limiters[key_hash]


def compute_idempotency_key(awb: str, action: str, payload: dict[str, Any]) -> str:
    """Deterministic Idempotency-Key so retries and lost responses never double-apply."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    digest = hashlib.sha256(f"{awb}:{action}:{canonical}".encode("utf-8")).hexdigest()[:24]
    return f"dlv-{action}-{digest}"


class TMSClient:
    """Resilient client for the Dellivery TMS API.

    Features:
    - Per-key sliding-window rate limiting (<= 30 req/min)
    - Exponential backoff with jitter on 5xx & network/timeout errors
    - Honors 429 + Retry-After header
    - Automatic pagination (next_page until null)
    - Deterministic Idempotency-Key + local write-ahead ledger + post-timeout state verification
    """

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: float | None = None,
        max_retries: int | None = None,
        rate_limit_per_min: int | None = None,
        http_client: httpx.Client | None = None,
        backoff_base: float = 0.25,
    ):
        settings = get_settings()
        self.api_key = api_key or settings.TMS_API_KEY
        self.base_url = (base_url or settings.TMS_BASE_URL).rstrip("/")
        self.timeout = timeout if timeout is not None else settings.TMS_TIMEOUT_SECONDS
        self.max_retries = max_retries if max_retries is not None else settings.TMS_MAX_RETRIES
        self.backoff_base = backoff_base
        self._limiter = get_rate_limiter(self.api_key, rate_limit_per_min)
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(base_url=self.base_url, timeout=self.timeout)

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _headers(
        self, idempotency_key: str | None = None, *, include_auth: bool = True
    ) -> dict[str, str]:
        h = {"Content-Type": "application/json"}
        if include_auth and self.api_key:
            h["Authorization"] = f"Bearer {self.api_key}"
        if idempotency_key:
            h["Idempotency-Key"] = idempotency_key
        return h

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        include_auth: bool = True,
    ) -> dict[str, Any]:
        url = path if path.startswith("http") else f"{self.base_url}{path}"
        last_error: Exception | None = None

        for attempt in range(1, self.max_retries + 1):
            self._limiter.acquire()
            try:
                resp = self._client.request(
                    method,
                    url,
                    params=params,
                    json=json_body,
                    headers=self._headers(idempotency_key, include_auth=include_auth),
                    timeout=self.timeout,
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = exc
                logger.warning(
                    "TMS transport error %s %s attempt=%d/%d err=%s",
                    method,
                    path,
                    attempt,
                    self.max_retries,
                    type(exc).__name__,
                )
                if attempt < self.max_retries:
                    delay = self.backoff_base * (2 ** (attempt - 1)) + random.uniform(0, 0.15)
                    time.sleep(min(delay, 4.0))
                    continue
                raise TMSError(f"TMS request failed after {attempt} attempts: {exc}") from exc

            if resp.status_code == 429:
                retry_after_raw = resp.headers.get("Retry-After", "1").strip()
                try:
                    retry_after = float(retry_after_raw)
                except ValueError:
                    try:
                        retry_dt = parsedate_to_datetime(retry_after_raw)
                        if retry_dt.tzinfo is None:
                            retry_dt = retry_dt.replace(tzinfo=dt.timezone.utc)
                        retry_after = (retry_dt - dt.datetime.now(dt.timezone.utc)).total_seconds()
                    except Exception:
                        retry_after = 1.0
                logger.warning("TMS 429 rate limited %s %s; waiting %.2fs", method, path, max(retry_after, 0.2))
                if attempt < self.max_retries:
                    time.sleep(min(max(retry_after, 0.2), 30.0))
                    continue
                raise TMSError("TMS rate limit exceeded", status_code=429, code="RATE_LIMITED")

            if resp.status_code >= 500:
                last_error = TMSError(f"TMS {resp.status_code}", status_code=resp.status_code)
                logger.warning(
                    "TMS 5xx %s %s status=%d attempt=%d/%d",
                    method,
                    path,
                    resp.status_code,
                    attempt,
                    self.max_retries,
                )
                if attempt < self.max_retries:
                    delay = self.backoff_base * (2 ** (attempt - 1)) + random.uniform(0, 0.15)
                    time.sleep(min(delay, 4.0))
                    continue
                raise TMSError(
                    f"TMS server error {resp.status_code} after {attempt} attempts",
                    status_code=resp.status_code,
                )

            if resp.status_code >= 400:
                err_code = None
                err_msg = resp.text[:300]
                try:
                    body = resp.json()
                    if isinstance(body, dict) and "error" in body:
                        err_code = body["error"].get("code")
                        err_msg = body["error"].get("message", err_msg)
                except Exception:
                    pass
                if err_code == "NOT_SERVICEABLE":
                    raise TMSNotServiceableError(err_msg, status_code=resp.status_code, code=err_code)
                raise TMSError(err_msg, status_code=resp.status_code, code=err_code)

            try:
                return resp.json()
            except Exception as exc:
                # Treated as lost/corrupted response -> safe to retry with same Idempotency-Key
                last_error = exc
                if attempt < self.max_retries:
                    delay = self.backoff_base * (2 ** (attempt - 1))
                    time.sleep(min(delay, 2.0))
                    continue
                raise TMSError(f"Invalid JSON from TMS: {exc}") from exc

        raise TMSError(f"TMS request exhausted retries: {last_error}")

    # ------------------------------------------------------------------
    # Read endpoints
    # ------------------------------------------------------------------
    def list_ndr_page(
        self,
        *,
        status: str = "open",
        page: int = 1,
        per_page: int = 50,
        awb: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"page": page, "per_page": per_page}
        if awb:
            params["awb"] = awb
        else:
            params["status"] = status
        return self._request("GET", "/v1/ndr", params=params)

    def fetch_all_ndr_events(
        self,
        *,
        status: str = "open",
        per_page: int = 50,
        max_pages: int = 50,
    ) -> list[dict[str, Any]]:
        """Paginate through /v1/ndr until next_page is null (or max_pages hit)."""
        events: list[dict[str, Any]] = []
        page: int | None = 1
        pages_fetched = 0
        while page is not None and pages_fetched < max_pages:
            body = self.list_ndr_page(status=status, page=page, per_page=per_page)
            batch = body.get("data") or []
            events.extend(batch)
            pages_fetched += 1
            next_p = body.get("next_page")
            page = int(next_p) if next_p is not None else None
        return events

    def get_ndr_by_awb(self, awb: str) -> dict[str, Any] | None:
        body = self.list_ndr_page(awb=awb, per_page=5)
        items = body.get("data") or []
        return items[0] if items else None

    def get_shipment(self, awb: str) -> dict[str, Any]:
        return self._request("GET", f"/v1/shipments/{awb}")

    def check_pincode(self, pincode: str) -> dict[str, Any]:
        pin = (pincode or "").strip()
        if not pin.isdigit() or len(pin) != 6:
            return {"pincode": pin, "valid": False, "serviceable": False}
        return self._request("GET", f"/v1/pincodes/{pin}")

    def create_sandbox_tenant(self, name: str) -> dict[str, Any]:
        """Provision a fresh sandbox tenant API key via POST /v1/sandbox/tenants."""
        clean_name = (name or "").strip()
        if not clean_name:
            raise ValueError("Tenant name must not be empty")
        return self._request(
            "POST",
            "/v1/sandbox/tenants",
            json_body={"name": clean_name},
            include_auth=False,
        )

    def register_webhook(self, url: str) -> dict[str, Any]:
        return self._request("POST", "/v1/webhooks", json_body={"url": url})

    def create_sandbox_ndr(
        self,
        *,
        reason_code: str = "CUSTOMER_NOT_REACHABLE",
        language: str = "en",
        customer_name: str = "Demo Customer",
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/v1/sandbox/ndr",
            json_body={
                "reason_code": reason_code,
                "language": language,
                "customer_name": customer_name,
            },
        )

    # ------------------------------------------------------------------
    # Idempotent write-back helper (with lost-response verification!)
    # ------------------------------------------------------------------
    def _verify_write_applied(self, awb: str, action: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        """If a write response was lost, inspect GET /v1/shipments/{awb} to confirm whether it applied."""
        try:
            shipment = self.get_shipment(awb)
        except Exception:
            return None

        if action == "reattempt":
            na = shipment.get("next_attempt") or {}
            if na.get("date") == payload.get("date") and na.get("slot") == payload.get("slot"):
                return shipment
        elif action == "address":
            addr = shipment.get("address") or {}
            norm_got = " ".join((addr.get("line1") or "").lower().split())
            norm_exp = " ".join((payload.get("line1") or "").lower().split())
            if addr.get("pincode") == payload.get("pincode") and norm_got == norm_exp:
                return shipment
        elif action == "prepaid":
            if shipment.get("payment_mode") in ("PREPAID_PENDING", "PREPAID"):
                return shipment
        elif action == "rto":
            if shipment.get("status") == "RTO_CONFIRMED":
                return shipment
        elif action == "opt_out":
            if shipment.get("opted_out") is True:
                return shipment
        return None

    def _idempotent_write(
        self,
        *,
        awb: str,
        action: str,
        path: str,
        payload: dict[str, Any],
        db: Session | None = None,
    ) -> dict[str, Any]:
        idem_key = compute_idempotency_key(awb, action, payload)
        payload_hash = hashlib.sha256(
            json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()

        # A -> B -> A is a real change: key the second A on the write it replaces, so neither
        # our ledger nor the TMS dedupes it. Plain retries and repeats keep the same key.
        if db is not None:
            last = (
                db.query(IdempotencyRecord)
                .filter_by(awb=awb, action=action, status="succeeded")
                .order_by(IdempotencyRecord.updated_at.desc())
                .first()
            )
            if last is not None:
                if last.payload_hash == payload_hash:
                    idem_key = last.idempotency_key
                else:
                    idem_key = compute_idempotency_key(awb, action, {**payload, "_replaces": last.idempotency_key})
        # Check local write-ahead ledger first so we never duplicate across restarts
        record: IdempotencyRecord | None = None
        if db is not None:
            record = db.get(IdempotencyRecord, idem_key)
            if record is not None and record.status == "succeeded" and record.response_json:
                logger.info("Idempotency cache hit key=%s awb=%s action=%s", idem_key, awb, action)
                cached = json.loads(record.response_json)
                cached["_idempotency_key"] = idem_key
                cached["_deduped_locally"] = True
                return cached
            if record is None:
                record = IdempotencyRecord(
                    idempotency_key=idem_key,
                    awb=awb,
                    action=action,
                    payload_hash=payload_hash,
                    status="pending",
                    attempts=1,
                )
                db.add(record)
            else:
                record.attempts += 1
                record.status = "pending"
            db.add(
                AuditLog(
                    category="tms_write",
                    awb=awb,
                    payload_masked=mask_pii(
                        f"POST {path} key={idem_key} payload={json.dumps(payload, ensure_ascii=False)}"
                    ),
                )
            )
            try:
                db.commit()
            except IntegrityError:
                db.rollback()
                existing = db.get(IdempotencyRecord, idem_key)
                if existing is not None and existing.status == "succeeded" and existing.response_json:
                    cached = json.loads(existing.response_json)
                    cached["_idempotency_key"] = idem_key
                    cached["_deduped_locally"] = True
                    return cached
                record = existing

        try:
            result = self._request("POST", path, json_body=payload, idempotency_key=idem_key)
        except TMSNotServiceableError:
            if record is not None and db is not None:
                record.status = "failed"
                record.updated_at = utcnow()
                db.commit()
            raise
        except TMSError as exc:
            # Ambiguous failure (lost response / 5xx / timeout): verify state before failing!
            verified = self._verify_write_applied(awb, action, payload)
            if verified is not None:
                logger.info(
                    "Recovered lost-response write via GET verification awb=%s action=%s key=%s",
                    awb,
                    action,
                    idem_key,
                )
                if record is not None and db is not None:
                    record.status = "succeeded"
                    record.response_json = json.dumps(verified, ensure_ascii=False)
                    record.updated_at = utcnow()
                    db.commit()
                verified["_idempotency_key"] = idem_key
                verified["_recovered_via_verify"] = True
                return verified

            if record is not None and db is not None:
                record.status = "failed"
                record.updated_at = utcnow()
                db.commit()
            raise exc

        if record is not None and db is not None:
            record.status = "succeeded"
            record.response_json = json.dumps(result, ensure_ascii=False)
            record.updated_at = utcnow()
            db.commit()
        result["_idempotency_key"] = idem_key
        return result

    def schedule_reattempt(
        self, awb: str, *, date: str, slot: str, note: str = "Customer confirmed on WhatsApp", db: Session | None = None
    ) -> dict[str, Any]:
        return self._idempotent_write(
            awb=awb,
            action="reattempt",
            path=f"/v1/shipments/{awb}/reattempt",
            payload={"date": date, "slot": slot, "note": note},
            db=db,
        )

    def update_address(
        self,
        awb: str,
        *,
        line1: str,
        landmark: str,
        city: str,
        pincode: str,
        db: Session | None = None,
    ) -> dict[str, Any]:
        return self._idempotent_write(
            awb=awb,
            action="address",
            path=f"/v1/shipments/{awb}/address",
            payload={
                "line1": line1,
                "landmark": landmark,
                "city": city,
                "pincode": pincode,
            },
            db=db,
        )

    def switch_to_prepaid(self, awb: str, *, db: Session | None = None) -> dict[str, Any]:
        return self._idempotent_write(
            awb=awb,
            action="prepaid",
            path=f"/v1/shipments/{awb}/payment-mode",
            payload={"mode": "prepaid"},
            db=db,
        )

    def confirm_rto(
        self, awb: str, *, reason: str = "customer_refused", db: Session | None = None
    ) -> dict[str, Any]:
        return self._idempotent_write(
            awb=awb,
            action="rto",
            path=f"/v1/shipments/{awb}/rto",
            payload={"reason": reason},
            db=db,
        )

    def opt_out(self, awb: str, *, db: Session | None = None) -> dict[str, Any]:
        return self._idempotent_write(
            awb=awb,
            action="opt_out",
            path=f"/v1/shipments/{awb}/opt-out",
            payload={},
            db=db,
        )
