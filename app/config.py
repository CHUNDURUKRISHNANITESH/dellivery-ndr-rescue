from __future__ import annotations

import hashlib
import threading
import time
from functools import lru_cache
from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(PROJECT_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # TMS Sandbox
    TMS_BASE_URL: str = "https://d2fx6o52qv8n2b.cloudfront.net"
    TMS_API_KEY: str = ""
    TMS_WEBHOOK_SECRET: str = ""
    TMS_RATE_LIMIT_PER_MIN: int = 28
    TMS_TIMEOUT_SECONDS: float = 12.0
    TMS_MAX_RETRIES: int = 6

    # Eval hooks (exact contract for automated grader)
    ENABLE_EVAL_HOOKS: bool = True

    # Database
    DATABASE_URL: str = f"sqlite:///{(PROJECT_ROOT / 'dellivery_ndr.db').as_posix()}"

    # Optional LLM fallback (always PII-masked before sending)
    LLM_PROVIDER: str = "none"  # none | openai | gemini
    OPENAI_API_KEY: str = ""
    OPENAI_MODEL: str = "gpt-4o-mini"
    GEMINI_API_KEY: str = ""
    GEMINI_MODEL: str = "gemini-2.5-flash"

    # Cost accounting (INR)
    WHATSAPP_TEMPLATE_COST_INR: float = 0.80
    WHATSAPP_SESSION_COST_INR: float = 0.12
    VOICE_CALL_COST_INR: float = 2.50
    USD_TO_INR: float = 85.0

    # Optional Twilio for real outbound voice call fallback
    TWILIO_ACCOUNT_SID: str = ""
    TWILIO_AUTH_TOKEN: str = ""
    TWILIO_FROM_NUMBER: str = ""

    # Background polling
    TMS_POLL_MAX_ITEMS: int = 2000
    REMINDER_AFTER_MINUTES: int = 120
    OPS_PASSWORD: str = ""
    # Send controls for live outreach
    DRY_RUN: bool = True
    SEED_DEMO_DATA: bool = True  # set false on a live pilot: demo chats count in metrics
    LIVE_ALLOWLIST: str = ""  # comma-separated AWBs; when set, only these are messaged
    MESSAGES_PER_MINUTE: int = 100
    BRAND_MESSAGES_PER_MINUTE: int = 40
    BRAND_QUOTAS: dict[str, int] = {}
    MAX_ACTIVE_CONVERSATIONS: int = 2000
    SLA_MINUTES: int = 30
    TMS_WEBHOOK_HMAC: bool = False
    QUIET_HOURS_START: int = 21
    QUIET_HOURS_END: int = 9
    PHONE_HASH_SALT: str = "change-me"
    WHATSAPP_PHONE_ENCRYPTION_KEY: str = ""
    WHATSAPP_ACCESS_TOKEN: str = ""
    WHATSAPP_PHONE_NUMBER_ID: str = ""
    WHATSAPP_VERIFY_TOKEN: str = ""
    WHATSAPP_APP_SECRET: str = ""
    WHATSAPP_OPENING_TEMPLATE_NAME: str = ""
    WHATSAPP_REMINDER_TEMPLATE_NAME: str = ""
    WHATSAPP_TEMPLATE_LANGUAGE: str = "en_US"
    PAYMENT_WEBHOOK_SECRET: str = ""
    ENABLE_TMS_POLLER: bool = False
    TMS_POLL_INTERVAL_SECONDS: int = 120

    # Paths
    BRANDS_CONFIG_PATH: str = str(PROJECT_ROOT / "config" / "brands.json")
    SAMPLE_CONVERSATIONS_PATH: str = str(
        PROJECT_ROOT / "data" / "pilot_pack" / "sample_conversations.jsonl"
    )
    PILOT_NDR_EVENTS_PATH: str = str(
        PROJECT_ROOT / "data" / "pilot_pack" / "ndr_events.jsonl"
    )
    EVAL_REPORT_PATH: str = str(PROJECT_ROOT / "eval" / "report.json")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


# In-memory TTL store for per-conversation eval TMS API keys so plaintext secrets
# are never persisted to SQLite.
_eval_keys_lock = threading.Lock()
_eval_keys: dict[str, tuple[str, float]] = {}
_EVAL_KEY_TTL_SECONDS = 3600.0 * 6


def store_eval_api_key(conversation_id: str, api_key: str) -> str:
    """Store an eval tenant API key in memory only; return a non-secret SHA-256 fingerprint."""
    now = time.monotonic()
    with _eval_keys_lock:
        expired = [k for k, (_, ts) in _eval_keys.items() if now - ts > _EVAL_KEY_TTL_SECONDS]
        for k in expired:
            del _eval_keys[k]
        _eval_keys[conversation_id] = (api_key, now)
    return f"sha256:{hashlib.sha256(api_key.encode('utf-8')).hexdigest()[:12]}"


def get_eval_api_key(conversation_id: str) -> str | None:
    """Retrieve an in-memory eval tenant API key if present and unexpired."""
    now = time.monotonic()
    with _eval_keys_lock:
        entry = _eval_keys.get(conversation_id)
        if entry is None:
            return None
        api_key, ts = entry
        if now - ts > _EVAL_KEY_TTL_SECONDS:
            del _eval_keys[conversation_id]
            return None
        return api_key
