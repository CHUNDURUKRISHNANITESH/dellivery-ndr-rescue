import datetime as dt

import pytest

from app.dates import parse_slot_from_text
from app.nlu import classify_turn


def intent(text, state="awaiting_customer"):
    return classify_turn(text, state=state, reason_code="CUSTOMER_NOT_REACHABLE",
                         base_date=dt.date(2026, 12, 28)).intent


@pytest.mark.parametrize("text", ["ok cancel it", "haan nahi chahiye", "sure, but I never ordered this", "ok but not tomorrow"])
def test_qualified_yes_never_executes(text):
    assert intent(text, "awaiting_confirmation") != "confirm_yes"


@pytest.mark.parametrize("text,want", [
    ("please cancel my order", "rto"), ("mujhe nahi lena", "rto"), ("not interested anymore", "rto"),
    ("I will pay by card online", "prepaid"), ("I did not refuse, send tomorrow", "reattempt"),
    ("bus stop ke paas ghar hai, kal aana", "reattempt")])
def test_unseen_phrasings(text, want):
    assert intent(text) == want


def test_clock_slots():
    assert parse_slot_from_text("I am travelling") is None
    assert parse_slot_from_text("after 5pm") == "evening"
    assert parse_slot_from_text("2 pm") == "afternoon"
    assert parse_slot_from_text("kal 11 baje") == "morning"
