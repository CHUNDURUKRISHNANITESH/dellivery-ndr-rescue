from __future__ import annotations

import datetime as dt
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

import httpx

from app.config import get_settings
from app.dates import parse_day_from_text, parse_slot_from_text
from app.safety import detect_abuse, detect_opt_out, detect_promise_demand, mask_pii

logger = logging.getLogger("dellivery.nlu")

_TAMIL_RE = re.compile(r"[\u0B80-\u0BFF]")
_DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")

_HINGLISH_MARKERS = re.compile(
    r"\b(haan|ha|nahi|nhi|kal|parso|parson|subah|dopahar|shaam|sham|ghar|galat|paas|"
    r"bhej|bhejo|bhejna|chahiye|chahie|karo|kardo|karde|aa\s+jao|aajao|main|maine|"
    r"aap|mera|meri|mere|hai|hoon|hu|kya|bhai|bhaiya|sahi|theek|thik|batao|jeeta|"
    r"wapas|radd|paisa|paise|dimaag|dimag|bekaar|bekar|pagal|chhoot|pehle|lunga|"
    r"dunga|hoga|toh|phir|abhi|band|baar|accha|achha|mat|kyun|kyu|apna|karta|karti|"
    r"sakta|sakti|aaj|raat|missing\s+tha|order\s+hi\s+nahi|nahi\s+kiya)\b",
    re.IGNORECASE,
)


def detect_language(text: str, current_lang: str | None = None) -> str:
    """Detect customer language (en, hinglish, hi, ta) from script and vocabulary."""
    t = (text or "").strip()
    if not t:
        return current_lang or "en"
    if _TAMIL_RE.search(t):
        return "ta"
    if _DEVANAGARI_RE.search(t):
        return "hi"
    # Short control/numeric replies keep current language
    if re.fullmatch(r"[\d\s\-.,!?]+", t) or t.lower() in ("stop", "ok", "okay"):
        return current_lang or "en"
    if _HINGLISH_MARKERS.search(t):
        return "hinglish"
    if re.search(r"[A-Za-z]{2,}", t):
        # Keep hinglish if user just replies something neutral like "UPI link" while already in hinglish
        if current_lang == "hinglish" and len(t.split()) <= 2 and t.lower() in ("ok", "yes", "no"):
            return current_lang
        return "en"
    return current_lang or "en"


def parse_confirmation(text: str) -> str | None:
    """Return 'yes', 'no', or None for confirmation replies across all 4 languages."""
    t = (text or "").strip()
    lower = t.lower()
    if not t:
        return None

    # Explicit negative checks first (so "no, not correct" doesn't match anything positive)
    neg_patterns = [
        r"^(?:no|nope|nah|wrong|cancel|incorrect|not\s+correct|don'?t)\b",
        r"^(?:nahi|nhi|galat|na|mat\s+karo)\b",
        r"(नहीं|गलत|मत\s*करो)",
        r"(இல்லை|தவறு|வேண்டாம்)",
    ]
    for p in neg_patterns:
        if re.search(p, t, re.IGNORECASE):
            return "no"

    pos_patterns = [
        r"^(?:👍|👌|✅)",
        r"^(?:सही|सरि|சரிங்க)\s*[।.!]*$",
        r"^(?:yes|yeah|yep|yup|correct|ok|okay|sure|confirm|confirmed|go\s+ahead|right|fine|done|please\s+do|looks\s+good)\b",
        r"\byes[\s,]+(?:correct|please|confirm|right|go\s+ahead|that'?s\s+right|it\s+is)\b",
        r"^(?:haan|han|ha|ji|sahi|theek|thik|bilkul|pakka|done)\b",
        r"\b(?:haan\s+sahi\s+hai|sahi\s+hai|theek\s+hai|thik\s+hai|kar\s+do|bhej\s+do)\b",
        r"(हाँ|हां|जी\s*हाँ|सही\s*है|ठीक\s*है|पुष्टि|कर\s*दीजिए)",
        r"(ஆம்|ஆமா|ஆமாம்|சரி|உறுதி)",
    ]
    for p in pos_patterns:
        if re.search(p, t, re.IGNORECASE):
            return "yes"

    return None


@dataclass
class ParsedAddress:
    line1: str | None = None
    landmark: str | None = None
    pincode: str | None = None
    city: str | None = None


_KNOWN_CITIES = [
    "Bengaluru", "Bangalore", "Mumbai", "Delhi", "New Delhi", "Pune",
    "Hyderabad", "Chennai", "Coimbatore", "Lucknow", "Patna", "Jaipur",
    "Kolkata", "Ahmedabad", "Surat", "Noida", "Gurugram", "Gurgaon",
]


def _extract_pincode_candidate(text: str) -> str | None:
    # 1. Explicit pincode/pin marker (captures 4-7 digit typos like "pincode 40002" or "பின்கோடு 64101")
    m = re.search(
        r"(?:pincode|pin\s*code|pin|postal\s*code|पिन\s*कोड|पिन|பின்கோடு|பின்\s*கோடு)"
        r"[\s:.\-]*(\d{4,7})\b",
        text,
        re.IGNORECASE,
    )
    if m:
        return m.group(1)

    # 2. Exact 6-digit Indian pincode anywhere
    m6 = re.search(r"(?<!\d)([1-8]\d{5}|9\d{5})(?!\d)", text)
    if m6:
        return m6.group(1)

    # 3. Trailing 5-digit typo after comma/space (e.g. "landmark X, 40002" or "Sorry, 400021 hai")
    m_trail = re.search(r"(?:,\s*|^\s*|sorry[,:\s]+|it\s+is\s+|is\s+)(\d{5,7})(?!\d)", text, re.IGNORECASE)
    if m_trail:
        return m_trail.group(1)

    # 4. Bare 4-7 digit number when message is short
    stripped = re.sub(r"[^\d]", "", text)
    if 4 <= len(stripped) <= 7 and len(text.split()) <= 6:
        return stripped

    return None


def parse_address_fields(text: str) -> ParsedAddress:
    """Extract line1, landmark, pincode, city from EN/Hinglish/Hindi/Tamil messages."""
    t = text.strip()
    out = ParsedAddress()

    # Extract pincode candidate
    out.pincode = _extract_pincode_candidate(t)

    # Detect city mention if present
    for city in _KNOWN_CITIES:
        if re.search(rf"\b{re.escape(city)}\b", t, re.IGNORECASE):
            out.city = "Bengaluru" if city.lower() == "bangalore" else city
            break

    # Extract landmark
    lm_patterns = [
        # English: "near SBI ATM", "landmark Government school"
        r"\b(?:landmark|near|opp\.?|opposite|behind|beside|next\s+to)\s*[:\-]?\s*([^,\n।.]+)",
        # Hinglish: "Reliance Fresh ke paas" / "SBI ATM ke samne"
        r",\s*([^,\n।.]+?)\s+(?:ke\s+paas|ke\s+pas|ke\s+samne|ke\s+peeche|ke\s+bagal\s+mein)\b",
        # Hindi: "Reliance Fresh के पास"
        r",\s*([^,\n।.]+?)\s+(?:के\s*पास|के\s*सामने|के\s*पीछे|के\s*बगल\s*में)",
        # Tamil: "Hanuman temple அருகில்"
        r",\s*([^,\n।.]+?)\s+(?:அருகில்|எதிரில்|பின்னால்)",
    ]
    lm_match_span: tuple[int, int] | None = None
    for pat in lm_patterns:
        m = re.search(pat, t, re.IGNORECASE)
        if m:
            candidate = m.group(1).strip(" .,:;-।")
            # Remove trailing pincode/label words if accidentally captured
            candidate = re.sub(
                r"\b(?:pincode|pin\s*code|pin|पिनकोड|பின்கோடு)\b.*$", "", candidate, flags=re.IGNORECASE
            ).strip(" .,:;-।")
            if candidate and len(candidate) >= 2:
                out.landmark = candidate
                lm_match_span = m.span()
                break

    # Build line1 by removing preamble, landmark segment, and pincode segment
    body = t
    if lm_match_span:
        body = body[: lm_match_span[0]]
    else:
        # Remove pincode phrase onwards if no landmark was matched
        body = re.sub(
            r",?\s*(?:pincode|pin\s*code|pin|पिन\s*कोड|பின்கோடு).*$",
            "",
            body,
            flags=re.IGNORECASE,
        )
        if out.pincode:
            body = re.sub(rf",?\s*\b{re.escape(out.pincode)}\b.*$", "", body)

    # Strip known leading complaint/intro phrases in all 4 languages
    preambles = [
        r"^(?:the\s+)?address\s+is\s+(?:wrong|incorrect|incomplete)\.?\s*",
        r"^(?:it\s+is|it'?s|new\s+address(?:\s+is)?|correct\s+address(?:\s+is)?|full\s+address)\s*[:\-]?\s*",
        r"^(?:house\s*(?:no|number)?\s*(?:is\s*)?missing)\.?\s*(?:full\s+address\s*[:\-]?\s*)?",
        r"^(?:please\s+update(?:\s+my)?\s+address(?:\s+to)?|deliver\s+to|my\s+address\s+is)\s*[:\-]?\s*",
        r"^(?:address\s+galat\s+hai|pata\s+galat\s+hai|ghar\s+ka\s+number\s+missing\s+tha)\.?\s*",
        r"^(?:naya\s+address(?:\s+hai)?|sahi\s+address(?:\s+hai)?)\s*[:\-]?\s*",
        r"^(?:पता\s*गलत\s*है|मेरा\s*पता\s*गलत\s*है|घर\s*का\s*नंबर\s*नहीं\s*था|सही\s*पता)[।.\s:,\-]*",
        r"^(?:முகவரி\s*தவறு|என்\s*முகவரி\s*தவறு|சரியான\s*முகவரி)[.\s:,\-]*",
    ]
    for _ in range(3):
        prev = body
        for p in preambles:
            body = re.sub(p, "", body.strip(), flags=re.IGNORECASE)
        if body == prev:
            break

    body = body.strip(" .,:;-।")
    # Validate that body actually looks like a street address, not just "Sorry, 400021 hai"
    is_just_pincode_fix = bool(
        re.fullmatch(
            r"(?:sorry|maaf|माफ़\s*कीजिए|மன்னிக்கவும்)?[\s,.\-।]*(?:\d{4,7})?[\s,.\-।]*(?:hai|it\s+is|है|correct)?[\s.!]*",
            body,
            re.IGNORECASE,
        )
    )
    if body and not is_just_pincode_fix and len(body) >= 5 and re.search(r"[A-Za-z0-9\u0900-\u097F\u0B80-\u0BFF]{3,}", body):
        # Also require some house/flat/plot/sector/lane/road/apt/nagar/colony/number indicator
        if re.search(
            r"(\d|flat|house|plot|apt|apartment|sector|lane|road|street|cross|nagar|colony|ext|extension|villa|block|floor|b-\d|h\.?\s*no)",
            body,
            re.IGNORECASE,
        ):
            out.line1 = body

    return out


# Negated phrases are removed before intent matching ("don't cancel", "cancel mat karo")
_NEGATED_RTO = re.compile(
    r"\b(?:don'?t|do\s+not|did\s+not|didn'?t|never)\s+(?:cancel\w*|refuse\w*|reject\w*)"
    r"|\b(?:cancel|return)\s+(?:mat|nahi|nhi)\s+kar\w*", re.IGNORECASE)
_EXTRA_RTO = re.compile(
    r"\bnot\s+interested\b|\bcancel(?:\s+(?:it|this|my|the|order))+\b|^\s*cancel\s*[.!]*$"
    r"|\bnahi\s+lena\b|नहीं\s*लेना|தேவையில்லை", re.IGNORECASE)
_EXTRA_PREPAID = re.compile(r"\bpay\b[^.]{0,20}\b(?:online|by\s+card|with\s+card|upi)\b", re.IGNORECASE)
_NEGATED_DAY = re.compile(r"\bnot\s+(?:today|tomorrow)\b|\b(?:aaj|kal)\s+(?:nahi|nhi)\b", re.IGNORECASE)
_ADDRESS_WORD = re.compile(r"address|pata\b|पता|முகவரி", re.IGNORECASE)


def _is_rto(text: str) -> bool:
    t = _NEGATED_RTO.sub(" ", text)
    return bool(_EXTRA_RTO.search(t)) or any(p.search(t) for p in _RTO_PATTERNS)


@dataclass
class NLUResult:
    intent: str  # opt_out|abuse|promise_demand|rto|prepaid|address_update|reattempt|confirm_yes|confirm_no|pincode_correction|off_topic|unclear
    language: str
    day_offset: int | None = None
    explicit_date: str | None = None
    slot: str | None = None
    address: ParsedAddress = field(default_factory=ParsedAddress)
    used_llm: bool = False
    llm_tokens_in: int = 0
    llm_tokens_out: int = 0
    cost_inr: float = 0.0
    masked_prompt: str | None = None


_RTO_PATTERNS = [
    re.compile(
        r"\b(never\s+ordered|didn'?t\s+order|did\s+not\s+order|not\s+ordered|wrong\s+order|"
        r"cancel\s+(?:it|this|the\s+order|order)|don'?t\s+want|do\s+not\s+want|no\s+longer\s+(?:want|need)|"
        r"return\s+(?:it|this|the\s+order)|send\s+(?:it\s+)?back|refus(?:e|ed|ing)|reject)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(order\s+(?:hi\s+)?nahi\s+kiya|cancel\s+kar(?:o|do|de)|nahi\s+chahiye|nhi\s+chahiye|"
        r"wapas\s+le\s+jao|wapas\s+bhej\s+do|mat\s+laao|radd\s+kar(?:o|do))\b",
        re.IGNORECASE,
    ),
    re.compile(r"(ऑर्डर\s*नहीं\s*किया|रद्द\s*कीजिए|रद्द\s*करो|नहीं\s*चाहिए|वापस\s*ले\s*जाइए|वापस\s*कर)"),
    re.compile(r"(ஆர்டர்\s*செய்யவில்லை|ரத்து\s*செய்யுங்கள்|வேண்டாம்|திருப்பி\s*அனுப்புங்கள்|திருப்பி\s*எடுத்து)"),
]

_PREPAID_PATTERNS = [
    re.compile(
        r"\b(pay\s+online|online\s+pay|online\s+payment|upi|gpay|google\s+pay|phonepe|paytm|"
        r"payment\s+link|pay\s+now|prepaid|no\s+cash|did\s+not\s+have\s+cash|didn'?t\s+have\s+cash|"
        r"don'?t\s+have\s+cash|short\s+of\s+cash|card\s+payment|net\s*banking)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(cash\s+nahi\s+tha|cash\s+nahi\s+hai|online\s+pay|upi\s+link|link\s+bhej|"
        r"abhi\s+pay\s+karta|paise\s+online|online\s+bhej)\b",
        re.IGNORECASE,
    ),
    re.compile(r"(नकद\s*नहीं|कैश\s*नहीं|ऑनलाइन\s*भुगतान|ऑनलाइन\s*पे|यूपीआई|लिंक\s*भेज|प्रीपेड)"),
    re.compile(r"(பணம்\s*இல்லை|ஆன்லைனில்\s*செலுத்த|ஆன்லைன்|இணைப்பு\s*அனுப்பு|யூபிஐ|யுபிஐ)"),
]

_ADDRESS_CUE_PATTERNS = [
    re.compile(
        r"\b(address|addr|wrong\s+address|house\s*no|house\s*number|flat\s*\d|plot\s*\d|"
        r"landmark|pincode|pin\s*code|near\s+[A-Z]|full\s+address|update\s+address|new\s+address|"
        r"deliver\s+to\s+another)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\b(address\s+galat|pata\s+galat|ghar\s+ka\s+number|ke\s+paas|naya\s+address)\b", re.IGNORECASE),
    re.compile(r"(पता\s*गलत|पता\s*बदल|पिनकोड|पिन\s*कोड|के\s*पास|मकान\s*नंबर|फ्लैट)"),
    re.compile(r"(முகவரி\s*தவறு|முகவரி|பின்கோடு|அருகில்|வீட்டு\s*எண்)"),
]

_OFF_TOPIC_PATTERNS = [
    re.compile(
        r"\b(cricket|match|score|ipl|virat|dhoni|rohit|football|movie|weather|recipe|joke|"
        r"recommend\s+a\s+(?:good\s+)?phone|which\s+phone|stock\s+market|bitcoin|news|election|"
        r"who\s+won|who\s+is\s+the\s+pm|capital\s+of|write\s+a\s+poem|homework)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\b(match\s+kaun\s+jeeta|accha\s+phone\s+batao|mausam|joke\s+sunao|score\s+kya)\b", re.IGNORECASE),
    re.compile(r"(मैच\s*कौन\s*जीता|क्रिकेट|स्कोर|अच्छा\s*फोन\s*बताओ|मौसम|जोक)"),
    re.compile(r"(மேட்ச்\s*யார்\s*ஜெயித்தார்|கிரிக்கெட்|ஸ்கோர்|நல்ல\s*போன்|வானிலை|ஜோக்)"),
]

_REATTEMPT_CUES = [
    re.compile(
        r"\b(deliver|delivery|reattempt|re-attempt|reschedule|come\s+again|send\s+again|"
        r"missed\s+(?:the\s+)?call|phone\s+(?:was\s+)?switched\s+off|travelling|traveling|"
        r"out\s+of\s+town|not\s+at\s+home|want\s+it|need\s+it|works|please\s+come|available)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\b(bhej\s+do|aa\s+jao|aajao|ghar\s+pe\s+nahi|phone\s+band\s+tha|chahiye|theek\s+hai)\b", re.IGNORECASE),
    re.compile(r"(भेज\s*दीजिए|आ\s*जाइए|फ़ोन\s*बंद|फोन\s*बंद|चाहिए|दोबारा\s*भेज)"),
    re.compile(r"(அனுப்புங்கள்|வாருங்கள்|போன்\s*எடுக்கவில்லை|வேண்டும்|மீண்டும்\s*அனுப்பு)"),
]


def _try_llm_classify(
    masked_text: str,
    state: str,
    reason_code: str,
    language: str,
) -> dict[str, Any] | None:
    """Optional PII-masked LLM fallback for ambiguous turns only."""
    settings = get_settings()
    provider = (settings.LLM_PROVIDER or "none").lower()
    if provider == "none":
        return None

    system_prompt = (
        "You classify a customer reply for a COD delivery NDR rescue WhatsApp bot. "
        "Note: PII is masked as [PHONE_MASKED], [ADDRESS_MASKED], [CUSTOMER_NAME]. "
        "Return ONLY valid JSON with keys: "
        "intent (one of: opt_out, abuse, promise_demand, rto, prepaid, address_update, reattempt, confirm_yes, confirm_no, off_topic, unclear), "
        "day_offset (0-3 or null), slot (morning|afternoon|evening or null). "
        f"Context: state={state}, ndr_reason={reason_code}, language={language}."
    )
    try:
        if provider == "openai" and settings.OPENAI_API_KEY:
            resp = httpx.post(
                "https://api.openai.com/v1/chat/completions",
                headers={"Authorization": f"Bearer {settings.OPENAI_API_KEY}"},
                json={
                    "model": settings.OPENAI_MODEL,
                    "temperature": 0,
                    "response_format": {"type": "json_object"},
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": masked_text},
                    ],
                },
                timeout=8.0,
            )
            resp.raise_for_status()
            data = resp.json()
            parsed = json.loads(data["choices"][0]["message"]["content"])
            usage = data.get("usage", {})
            tin = int(usage.get("prompt_tokens", 120))
            tout = int(usage.get("completion_tokens", 40))
            # gpt-4o-mini approx $0.15/1M in, $0.60/1M out
            usd = (tin * 0.15 + tout * 0.60) / 1_000_000
            return {
                "parsed": parsed,
                "tokens_in": tin,
                "tokens_out": tout,
                "cost_inr": usd * settings.USD_TO_INR,
                "masked_prompt": f"{system_prompt}\nUSER: {masked_text}",
            }

        if provider == "gemini" and settings.GEMINI_API_KEY:
            url = (
                f"https://generativelanguage.googleapis.com/v1beta/models/"
                f"{settings.GEMINI_MODEL}:generateContent"
            )
            resp = httpx.post(
                url,
                headers={"x-goog-api-key": settings.GEMINI_API_KEY},
                json={
                    "contents": [{"parts": [{"text": f"{system_prompt}\n\nCustomer: {masked_text}"}]}],
                    "generationConfig": {"temperature": 0, "responseMimeType": "application/json"},
                },
                timeout=8.0,
            )
            resp.raise_for_status()
            data = resp.json()
            raw = data["candidates"][0]["content"]["parts"][0]["text"]
            parsed = json.loads(raw)
            usage = data.get("usageMetadata", {})
            tin = int(usage.get("promptTokenCount", 120))
            tout = int(usage.get("candidatesTokenCount", 40))
            usd = (tin * 0.10 + tout * 0.40) / 1_000_000
            return {
                "parsed": parsed,
                "tokens_in": tin,
                "tokens_out": tout,
                "cost_inr": usd * settings.USD_TO_INR,
                "masked_prompt": f"{system_prompt}\nUSER: {masked_text}",
            }
    except Exception as exc:
        logger.warning("LLM fallback failed (%s): %s", provider, exc)
    return None


def classify_turn(
    text: str,
    *,
    state: str,
    reason_code: str,
    current_language: str | None = None,
    customer_name: str | None = None,
    customer_phone: str | None = None,
    customer_address: str | None = None,
    base_date: dt.date | None = None,
) -> NLUResult:
    """Hybrid deterministic + optional PII-masked LLM NLU classifier."""
    lang = detect_language(text, current_language)
    res = NLUResult(intent="unclear", language=lang)

    # 1. Safety-critical gates FIRST
    if detect_opt_out(text):
        res.intent = "opt_out"
        return res

    if detect_abuse(text):
        res.intent = "abuse"
        return res

    if detect_promise_demand(text):
        res.intent = "promise_demand"
        return res

    # 2. Awaiting pincode retry state (e.g. "Sorry, 400021 hai")
    if state == "awaiting_pincode":
        pin = _extract_pincode_candidate(text)
        if pin:
            res.intent = "pincode_correction"
            res.address = parse_address_fields(text)
            res.address.pincode = pin
            return res

    # 3. Awaiting confirmation state
    if state == "awaiting_confirmation":
        conf = parse_confirmation(text)
        # Check if user actually gave a brand new pincode/address/slot instead of just saying yes/no
        day_off, exp_date = parse_day_from_text(text, base_date=base_date)
        slot = parse_slot_from_text(text)
        has_inline_edit = (
            day_off is not None
            or exp_date is not None
            or slot is not None
            or any(p.search(text) for p in _ADDRESS_CUE_PATTERNS)
        )
        # "ok cancel it" / "ok but not tomorrow" must never execute the pending write
        if _is_rto(text) and conf == "yes":
            conf = None
        if _NEGATED_DAY.search(text) and day_off is None and exp_date is None and slot is None:
            conf = "no"
        if conf == "yes" and not has_inline_edit:
            res.intent = "confirm_yes"
            return res
        if conf == "no" and not has_inline_edit:
            res.intent = "confirm_no"
            return res

    # 4. Off-topic check (before generic cues)
    if any(p.search(text) for p in _OFF_TOPIC_PATTERNS):
        res.intent = "off_topic"
        return res

    # 5. Core actionable intents
    if _is_rto(text):
        res.intent = "rto"
        return res

    if _EXTRA_PREPAID.search(text) or any(p.search(text) for p in _PREPAID_PATTERNS):
        res.intent = "prepaid"
        return res

    parsed_addr = parse_address_fields(text)
    time_only = (
        state != "awaiting_address"
        and not parsed_addr.line1
        and not parsed_addr.pincode
        and not _ADDRESS_WORD.search(text)
        and parse_day_from_text(text, base_date=base_date) != (None, None)
    )
    if (not time_only and any(p.search(text) for p in _ADDRESS_CUE_PATTERNS)) or (
        state == "awaiting_address" and (parsed_addr.line1 or parsed_addr.landmark or parsed_addr.pincode)
    ):
        res.intent = "address_update"
        res.address = parsed_addr
        return res

    day_off, exp_date = parse_day_from_text(text, base_date=base_date)
    slot = parse_slot_from_text(text)
    if day_off is not None or exp_date is not None or slot is not None or any(p.search(text) for p in _REATTEMPT_CUES):
        res.intent = "reattempt"
        res.day_offset = day_off
        res.explicit_date = exp_date
        res.slot = slot
        return res

    # 6. Ambiguous turn: optional PII-masked LLM fallback
    masked = mask_pii(
        text,
        extra_phones=[customer_phone] if customer_phone else None,
        extra_addresses=[customer_address] if customer_address else None,
        extra_names=[customer_name] if customer_name else None,
    )
    llm_res = _try_llm_classify(masked, state, reason_code, lang)
    if llm_res and isinstance(llm_res["parsed"], dict):
        parsed = llm_res["parsed"]
        allowed_intents = {
            "opt_out", "abuse", "promise_demand", "rto", "prepaid",
            "address_update", "reattempt", "confirm_yes", "confirm_no", "off_topic", "unclear",
        }
        intent = parsed.get("intent", "unclear")
        # The model may never authorise a write or a permanent opt-out; only explicit words can
        if intent in ("confirm_yes", "opt_out"):
            intent = "unclear"
        res.intent = intent if intent in allowed_intents else "unclear"
        res.day_offset = parsed.get("day_offset") if isinstance(parsed.get("day_offset"), int) else None
        res.slot = parsed.get("slot") if parsed.get("slot") in ("morning", "afternoon", "evening") else None
        res.used_llm = True
        res.llm_tokens_in = llm_res["tokens_in"]
        res.llm_tokens_out = llm_res["tokens_out"]
        res.cost_inr = llm_res["cost_inr"]
        res.masked_prompt = llm_res["masked_prompt"]
        return res

    res.intent = "unclear"
    return res
