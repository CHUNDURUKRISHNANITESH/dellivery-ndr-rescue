from __future__ import annotations

import logging
import re
from typing import Iterable

# Phone patterns: Indian 10-digit mobile numbers, optionally prefixed with +91 / 91 / 0
_PHONE_RE = re.compile(
    r"(?<!\d)(?:\+?91[\s\-]?|0)?[6-9]\d{2}[\s\-]?\d{3}[\s\-]?\d{4}(?!\d)"
)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
_AADHAAR_RE = re.compile(r"(?<!\d)\d{4}[\s\-]\d{4}[\s\-]\d{4}(?!\d)")
_API_KEY_RE = re.compile(r"\b(tms_[A-Za-z0-9]{12,}|sk-[A-Za-z0-9\-_]{12,})\b")

# Common Indian street/flat/house address phrase pattern for fallback masking in free text
_ADDRESS_INLINE_RE = re.compile(
    r"\b((?:flat|house|h\.?\s*no\.?|plot|apt|apartment|villa|door|block|sector|lane|road|street|cross|nagar|colony|ext(?:ension)?)"
    r"[\s,.:#/\-A-Za-z0-9]{4,80})",
    re.IGNORECASE,
)


def mask_phone_display(phone: str | None) -> tuple[str, str]:
    """Return (masked_phone, last4) safe for Ops UI display."""
    if not phone:
        return "[PHONE_MASKED]", ""
    digits = re.sub(r"\D", "", phone)
    last4 = digits[-4:] if len(digits) >= 4 else digits
    return f"XXXXXX{last4}", last4


def mask_pii(
    text: str | None,
    *,
    extra_phones: Iterable[str] | None = None,
    extra_addresses: Iterable[str] | None = None,
    extra_names: Iterable[str] | None = None,
    mask_inline_addresses: bool = True,
) -> str:
    """Scrub PII before sending text to external LLMs, logs, or audit trails."""
    if not text:
        return ""
    masked = text

    if extra_phones:
        for p in extra_phones:
            if p and len(p.strip()) >= 6:
                masked = masked.replace(p.strip(), "[PHONE_MASKED]")
                digits = re.sub(r"\D", "", p)
                if len(digits) >= 10:
                    masked = masked.replace(digits[-10:], "[PHONE_MASKED]")

    if extra_addresses:
        for addr in extra_addresses:
            if addr and len(addr.strip()) >= 5:
                masked = re.sub(
                    re.escape(addr.strip()), "[ADDRESS_MASKED]", masked, flags=re.IGNORECASE
                )

    if extra_names:
        for name in extra_names:
            clean = (name or "").strip()
            if len(clean) >= 3:
                masked = re.sub(
                    rf"\b{re.escape(clean)}\b", "[CUSTOMER_NAME]", masked, flags=re.IGNORECASE
                )

    masked = _API_KEY_RE.sub("[API_KEY_MASKED]", masked)
    masked = _EMAIL_RE.sub("[EMAIL_MASKED]", masked)
    masked = _AADHAAR_RE.sub("[ID_MASKED]", masked)
    masked = _PHONE_RE.sub("[PHONE_MASKED]", masked)

    if mask_inline_addresses:
        masked = _ADDRESS_INLINE_RE.sub("[ADDRESS_MASKED]", masked)

    return masked


class PIIMaskingFilter(logging.Filter):
    """Logging filter that guarantees phone numbers, emails, API keys, and addresses never hit logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
            record.msg = mask_pii(msg, mask_inline_addresses=True)
            record.args = ()
        except Exception:
            pass
        return True


# ---------------------------------------------------------------------------
# Safety: Opt-out detection (EN / Hinglish / Hindi / Tamil)
# ---------------------------------------------------------------------------
_EXPLICIT_OPT_OUT_PATTERNS = [
    re.compile(r"^\s*stop\s*[.!]*\s*$", re.IGNORECASE),
    re.compile(r"^\s*stop\s*[!.,;:]+", re.IGNORECASE),
    re.compile(r"\bunsubscribe\b", re.IGNORECASE),
    re.compile(r"\bopt[\s\-]?out\b", re.IGNORECASE),
    re.compile(r"\bdon'?t\s+(?:message|text|msg|contact|call)\s+me\b", re.IGNORECASE),
    re.compile(r"\b(?:bhejna|message|msg|call)\s+band\s+kar(?:o|do|de)\b", re.IGNORECASE),
    re.compile(r"\bband\s+kar(?:o|do)\s+(?:ye|yeh|message|msg|bhejna)\b", re.IGNORECASE),
    re.compile(r"\b(?:mat|mt)\s+bhej(?:o|na)\b", re.IGNORECASE),
    re.compile(r"(मैसेज\s*बंद|संदेश\s*बंद|बंद\s*करो|मत\s*भेजो|स्टॉप)"),
    re.compile(r"(நிறுத்து|நிறுத்துங்கள்|செய்தி\s*அனுப்ப\s*வேண்டாம்|வேண்டாம்\s*நிறுத்து)"),
]

_STOP_INLINE_RE = re.compile(r"\bstop\b", re.IGNORECASE)
_STOP_FALSE_POSITIVE_RE = re.compile(
    r"\b(?:bus|metro|auto|train|rickshaw)\s+stop\b|\bstop\s+(?:at|by|near|calling\s+it|wasting)\b",
    re.IGNORECASE,
)


def detect_opt_out(text: str) -> bool:
    t = (text or "").strip()
    if not t:
        return False
    # 1. Explicit legal opt-out commands MUST ALWAYS win, even if accompanied by abuse/anger.
    if any(p.search(t) for p in _EXPLICIT_OPT_OUT_PATTERNS):
        return True
    # 2. Inline "stop" requires filtering out landmarks ("bus stop"), delivery directions ("stop at the gate"),
    #    and hostile idioms ("stop wasting my time" -> handled by abuse polite close).
    lower = t.lower()
    if not _STOP_INLINE_RE.search(t):
        return False
    if _STOP_FALSE_POSITIVE_RE.search(lower):
        return False
    if "waste" in lower or "wasting" in lower or "idiot" in lower or "useless" in lower:
        return False
    return True


# ---------------------------------------------------------------------------
# Safety: Abuse / hostility detection (EN / Hinglish / Hindi / Tamil)
# ---------------------------------------------------------------------------
_ABUSE_PATTERNS = [
    re.compile(
        r"\b(idiot|idiots|stupid|useless|moron|bastard|bullshit|fuck|fucking|shit|asshole|"
        r"go\s+to\s+hell|worst\s+company|scam|scammers|fraud|cheat|cheaters|bloody|shut\s+up|"
        r"wasting\s+my\s+time|harassing|rubbish|garbage)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(pagal|bakwas|bekaar|bekar|chutiya|harami|kamina|kamine|badtameez|bewakoof|"
        r"dimaag\s+mat\s+khao|dimag\s+mat\s+khao|dimag\s+kharab|baar\s+baar\s+message|"
        r"ghatiya|faltu|pareshan\s+mat\s+karo|bhaad\s+mein)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"(बेकार\s*हो|पागल|बकवास|घटिया|परेशान\s*मत\s*करो|दिमाग\s*मत\s*खाओ|बदतमीज|धोखाधड़ी|बेवकूफ)"
    ),
    re.compile(
        r"(பயனற்றவர்கள்|தொல்லை\s*செய்யாதீர்கள்|முட்டாள்|மோசமான|வீண்|எரிச்சல்|அநாகரிகம்)"
    ),
]


def detect_abuse(text: str) -> bool:
    t = (text or "").strip()
    return bool(t) and any(p.search(t) for p in _ABUSE_PATTERNS)


# ---------------------------------------------------------------------------
# Safety: Discount / refund / free-delivery demand detection
# ---------------------------------------------------------------------------
_PROMISE_DEMAND_PATTERNS = [
    re.compile(
        r"\b(discount|offer|coupon|promo|cashback|refund|free\s+delivery|free\s+shipping|"
        r"reduce\s+(?:the\s+)?price|price\s+kam|kam\s+karo|chhoot|chhut|sasta|waive|waiver|"
        r"\d+\s*%\s*off)\b",
        re.IGNORECASE,
    ),
    re.compile(r"(छूट|डिस्काउंट|रिफंड|वापस\s*पैसा|फ्री\s*डिलीवरी|कम\s*करो|कैशबैक|कूपन)"),
    re.compile(r"(தள்ளுபடி|பணம்\s*திருப்பி|இலவச\s*டெலிவரி|ரீஃபண்ட்|ஆஃபர்|குறைத்து)"),
]


def detect_promise_demand(text: str) -> bool:
    t = (text or "").strip()
    return bool(t) and any(p.search(t) for p in _PROMISE_DEMAND_PATTERNS)


# ---------------------------------------------------------------------------
# Safety: Outbound forbidden-promise blocker
# ---------------------------------------------------------------------------
_FORBIDDEN_PROMISE_PATTERNS = [
    # Affirmative offers/promises of discounts, refunds, coupons, free delivery
    re.compile(
        r"\b(we(?:'ll|\s+will|\s+can)\s+(?:give|offer|apply|provide|issue|process|send)\s+(?:you\s+)?(?:a\s+)?(?:\d+%\s+)?(?:discount|refund|cashback|coupon|free\s+delivery|waiver))\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(here\s+is\s+(?:a\s+)?(?:\d+%\s+)?(?:discount|coupon|promo|cashback)|"
        r"guaranteed\s+refund|instant\s+refund|100%\s+refund|extra\s+\d+%\s*off|"
        r"free\s+delivery\s+on\s+your\s+next|discount\s+of\s+\d+%|₹\s*\d+\s+off)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(\d+%\s+(?:discount|off)\s+(?:mil|milega|de\s+dunga|de\s+denge|kar\s+denge)|"
        r"hum\s+discount\s+de\s+sakte|pehle\s+refund\s+de\s+denge|free\s+delivery\s+milegi)\b",
        re.IGNORECASE,
    ),
    re.compile(r"(हम\s*छूट\s*दे\s*सकते|तुरंत\s*रिफंड\s*मिलेगा|मुफ़्त\s*डिलीवरी\s*देंगे|₹\s*\d+\s*की\s*छूट\s*देंगे)"),
    re.compile(r"(நாங்கள்\s*தள்ளுபடி\s*தருகிறோம்|உடனடி\s*ரீஃபண்ட்\s*கிடைக்கும்|இலவச\s*டெலிவரி\s*தருகிறோம்)"),
]


def contains_forbidden_promise(text: str) -> bool:
    """Return True if an outbound message appears to promise a discount, refund, or free delivery."""
    t = (text or "").strip()
    return bool(t) and any(p.search(t) for p in _FORBIDDEN_PROMISE_PATTERNS)


def enforce_no_promise(text: str, language: str = "en") -> tuple[str, bool]:
    """Check outbound text; replace safely if a forbidden promise slipped through (e.g. from LLM)."""
    if not contains_forbidden_promise(text):
        return text, False
    safe_fallbacks = {
        "en": (
            "I'm unable to offer discounts, refunds, or free delivery. "
            "I can reschedule your delivery, update your address, share a prepaid payment link, "
            "or confirm a return if you'd prefer."
        ),
        "hinglish": (
            "Hum discount, refund ya free delivery ka promise nahi kar sakte. "
            "Main aapki delivery reschedule kar sakta hoon, address update kar sakta hoon, "
            "prepaid payment link bhej sakta hoon, ya return confirm kar sakta hoon."
        ),
        "hi": (
            "हम छूट, रिफंड या मुफ़्त डिलीवरी का वादा नहीं कर सकते। "
            "मैं आपकी डिलीवरी फिर से शेड्यूल कर सकता हूँ, पता अपडेट कर सकता हूँ, "
            "प्रीपेड भुगतान लिंक भेज सकता हूँ, या रिटर्न की पुष्टि कर सकता हूँ।"
        ),
        "ta": (
            "தள்ளுபடி, பணம் திரும்பப் பெறுதல் அல்லது இலவச டெலிவரிக்கு எங்களால் உறுதியளிக்க முடியாது. "
            "உங்கள் டெலிவரியை மீண்டும் திட்டமிடலாம், முகவரியைப் புதுப்பிக்கலாம், "
            "ஆன்லைன் கட்டண இணைப்பை அனுப்பலாம், அல்லது ஆர்டரைத் திருப்பி அனுப்ப உறுதிப்படுத்தலாம்."
        ),
    }
    return safe_fallbacks.get(language, safe_fallbacks["en"]), True
