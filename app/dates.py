from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))


def today_ist() -> dt.date:
    return dt.datetime.now(IST).date()


def valid_reattempt_dates(base_date: dt.date | None = None) -> list[dt.date]:
    """Return allowed non-Sunday re-attempt dates: today to today+3 (IST)."""
    base = base_date or today_ist()
    return [
        base + dt.timedelta(days=offset)
        for offset in range(0, 4)
        if (base + dt.timedelta(days=offset)).weekday() != 6
    ]


@dataclass
class DateResolution:
    date: str  # YYYY-MM-DD
    was_shifted: bool
    requested_date: str
    shift_reason: str | None = None  # sunday | out_of_range


def resolve_reattempt_date(
    day_offset: int | None = None,
    explicit_date: str | None = None,
    base_date: dt.date | None = None,
) -> DateResolution:
    """Resolve a requested day into a valid IST non-Sunday date within [today, today+3]."""
    base = base_date or today_ist()
    if explicit_date:
        try:
            target = dt.date.fromisoformat(explicit_date)
        except ValueError:
            candidate = base + dt.timedelta(days=1)
            while candidate.weekday() == 6:
                candidate += dt.timedelta(days=1)
            return DateResolution(
                date=candidate.isoformat(),
                was_shifted=True,
                requested_date=explicit_date,
                shift_reason="out_of_range",
            )
    else:
        offset = 1 if day_offset is None else int(day_offset)
        target = base + dt.timedelta(days=offset)

    requested_str = target.isoformat()
    max_date = base + dt.timedelta(days=3)

    if target < base:
        candidate = base
        while candidate.weekday() == 6:
            candidate += dt.timedelta(days=1)
        return DateResolution(
            date=candidate.isoformat(),
            was_shifted=True,
            requested_date=requested_str,
            shift_reason="out_of_range",
        )

    if target > max_date:
        candidate = max_date
        while candidate.weekday() == 6 and candidate > base:
            candidate -= dt.timedelta(days=1)
        return DateResolution(
            date=candidate.isoformat(),
            was_shifted=True,
            requested_date=requested_str,
            shift_reason="out_of_range",
        )

    if target.weekday() == 6:  # Sunday -> no Sunday delivery
        candidate = target + dt.timedelta(days=1)
        if candidate > max_date:
            candidate = target - dt.timedelta(days=1)
        return DateResolution(
            date=candidate.isoformat(),
            was_shifted=True,
            requested_date=requested_str,
            shift_reason="sunday",
        )

    return DateResolution(
        date=requested_str,
        was_shifted=False,
        requested_date=requested_str,
        shift_reason=None,
    )


def format_date_human(date_str: str, language: str = "en") -> str:
    try:
        d = dt.date.fromisoformat(date_str)
    except ValueError:
        return date_str
    day_names_en = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    day_names_hi = ["सोमवार", "मंगलवार", "बुधवार", "गुरुवार", "शुक्रवार", "शनिवार", "रविवार"]
    day_names_ta = ["திங்கள்", "செவ்வாய்", "புதன்", "வியாழன்", "வெள்ளி", "சனி", "ஞாயிறு"]
    months_en = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    if language == "hi":
        return f"{day_names_hi[d.weekday()]}, {d.day} {months_en[d.month - 1]} ({date_str})"
    if language == "ta":
        return f"{day_names_ta[d.weekday()]}, {d.day} {months_en[d.month - 1]} ({date_str})"
    return f"{day_names_en[d.weekday()]}, {d.day} {months_en[d.month - 1]} ({date_str})"


def format_slot_human(slot: str, language: str = "en") -> str:
    mapping = {
        "morning": {
            "en": "morning (9 AM–12 PM)",
            "hinglish": "subah (9 AM–12 PM)",
            "hi": "सुबह (9–12 बजे)",
            "ta": "காலை (9–12 மணி)",
        },
        "afternoon": {
            "en": "afternoon (12 PM–4 PM)",
            "hinglish": "dopahar (12 PM–4 PM)",
            "hi": "दोपहर (12–4 बजे)",
            "ta": "மதியம் (12–4 மணி)",
        },
        "evening": {
            "en": "evening (4 PM–8 PM)",
            "hinglish": "shaam (4 PM–8 PM)",
            "hi": "शाम (4–8 बजे)",
            "ta": "மாலை (4–8 மணி)",
        },
    }
    return mapping.get(slot, {}).get(language, slot)


_WEEKDAYS = {
    "monday": 0, "mon": 0, "somwar": 0, "सोमवार": 0, "திங்கள்": 0,
    "tuesday": 1, "tue": 1, "mangalwar": 1, "मंगलवार": 1, "செவ்வாய்": 1,
    "wednesday": 2, "wed": 2, "budhwar": 2, "बुधवार": 2, "புதன்": 2,
    "thursday": 3, "thu": 3, "guruwar": 3, "गुरुवार": 3, "வியாழன்": 3,
    "friday": 4, "fri": 4, "shukrawar": 4, "शुक्रवार": 4, "வெள்ளி": 4,
    "saturday": 5, "sat": 5, "shaniwar": 5, "शनिवार": 5, "சனி": 5,
    "sunday": 6, "sun": 6, "ravivar": 6, "रविवार": 6, "ஞாயிறு": 6,
}


def parse_day_from_text(text: str, base_date: dt.date | None = None) -> tuple[int | None, str | None]:
    """Return (day_offset, explicit_iso_date) extracted from multilingual customer message."""
    base = base_date or today_ist()
    t = text.strip()
    lower = re.sub(r"\bnot\s+(?:today|tomorrow)\b|\b(?:aaj|kal)\s+(?:nahi|nhi)\b", " ", t.lower())

    # Explicit YYYY-MM-DD
    m_iso = re.search(r"\b(20\d{2}-\d{2}-\d{2})\b", t)
    if m_iso:
        return None, m_iso.group(1)

    # Order matters: check "day after tomorrow" / "parso" / "நாளை மறுநாள்" BEFORE "tomorrow" / "நாளை"
    if (
        re.search(r"\bday\s+after\s+tomorrow\b", lower)
        or re.search(r"\bday\s+after\b", lower)
        or re.search(r"\bparso(?:n)?\b", lower)
        or re.search(r"\bparson\b", lower)
        or "परसों" in t
        or "परसो" in t
        or "நாளை மறுநாள்" in t
        or "நாளான்னைக்கு" in t
    ):
        return 2, None

    if (
        re.search(r"\btomorrow\b", lower)
        or re.search(r"\btmrw\b", lower)
        or re.search(r"\btmw\b", lower)
        or re.search(r"\bkal\b", lower)
        or "कल" in t
        or "நாளை" in t
    ):
        return 1, None

    if (
        re.search(r"\btoday\b", lower)
        or re.search(r"\baaj\b", lower)
        or "आज" in t
        or "இன்று" in t
        or "இன்னிக்கு" in t
    ):
        return 0, None

    # Explicit "in X days"
    m_in = re.search(r"\b(?:in|after)\s+(\d)\s+days?\b", lower)
    if m_in:
        return int(m_in.group(1)), None

    # Weekday names
    for name, wd in _WEEKDAYS.items():
        if name.isascii():
            found = bool(re.search(rf"\b{name}\b", lower))
        else:
            found = name in t
        if found:
            diff = (wd - base.weekday()) % 7
            return diff, None

    return None, None


def parse_slot_from_text(text: str) -> str | None:
    t = text.strip()
    lower = t.lower()

    if (
        re.search(r"\b(morning|subah|suba|mrng)\b", lower)
        or "सुबह" in t
        or "सवेरे" in t
        or "காலை" in t
    ):
        return "morning"

    if (
        re.search(r"\b(afternoon|dopahar|dophar|dupahar|noon|midday)\b", lower)
        or "दोपहर" in t
        or "மதியம்" in t
    ):
        return "afternoon"

    if (
        re.search(r"\b(evening|shaam|sham|evng|eve|night|raat)\b", lower)
        or "शाम" in t
        or "रात" in t
        or "மாலை" in t
        or "இரவு" in t
    ):
        return "evening"

    # Clock times: "5pm", "11 am", "2 baje" (bare "am" is NOT a time: "I am travelling")
    m = re.search(r"(?<!\d)(1[0-2]|[1-9])(?::\d\d)?\s*(am\b|pm\b|baje\b|बजे|மணி)", lower)
    if m:
        hour, unit = int(m.group(1)), m.group(2)
        if unit == "am" or (unit != "pm" and 9 <= hour <= 11):
            return "morning"
        if hour == 12 or hour <= 3:
            return "afternoon"
        return "evening"

    return None
