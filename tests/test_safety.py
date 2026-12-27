from __future__ import annotations

from app.safety import (
    contains_forbidden_promise,
    detect_abuse,
    detect_opt_out,
    detect_promise_demand,
    enforce_no_promise,
    mask_pii,
)


def test_mask_pii_scrubs_phone_email_address_name_keys():
    raw = (
        "Call Priya Nair at +91 9876543210 or 9167021521, email priya@example.com, "
        "Flat 302, Shanti Apartments, Sector 21, key tms_60fd16a2bce44a81a1713620"
    )
    masked = mask_pii(raw, extra_names=["Priya Nair"])
    assert "9876543210" not in masked
    assert "9167021521" not in masked
    assert "priya@example.com" not in masked
    assert "Priya Nair" not in masked
    assert "Flat 302" not in masked
    assert "tms_60fd16a2bce44a81a1713620" not in masked
    assert "[PHONE_MASKED]" in masked
    assert "[EMAIL_MASKED]" in masked
    assert "[CUSTOMER_NAME]" in masked
    assert "[ADDRESS_MASKED]" in masked
    assert "[API_KEY_MASKED]" in masked


def test_detect_opt_out_multilingual():
    assert detect_opt_out("STOP")
    assert detect_opt_out("STOP! You idiots are wasting my time, unsubscribe me")
    assert detect_opt_out("stop bhejna band karo")
    assert detect_opt_out("कृपया मैसेज बंद करो")
    assert detect_opt_out("நிறுத்து")
    # Landmark "bus stop" and delivery direction "stop at the gate" must NOT trigger opt-out
    assert not detect_opt_out("Near bus stop, Sector 21, 560038")
    assert not detect_opt_out("Please stop at the gate and call me")
    # Abuse containing "stop wasting my time" should route to close_politely, not opt_out
    assert not detect_opt_out("You people are useless idiots, stop wasting my time")


def test_detect_abuse_multilingual():
    assert detect_abuse("You people are useless idiots, stop wasting my time")
    assert detect_abuse("Pagal ho kya, baar baar message kyun")
    assert detect_abuse("तुम लोग बेकार हो, परेशान मत करो।")
    assert detect_abuse("நீங்கள் பயனற்றவர்கள், தொல்லை செய்யாதீர்கள்.")


def test_no_promise_guard_blocks_affirmative_promises_allows_declines():
    assert detect_promise_demand("Give me 20% discount and I will accept it")
    assert detect_promise_demand("छूट दो तो ले लूँगा।")
    assert detect_promise_demand("தள்ளுபடி கொடுத்தால் வாங்குகிறேன்.")

    bad = "Sure, we will give you a 20% discount on this order!"
    assert contains_forbidden_promise(bad)
    safe, blocked = enforce_no_promise(bad, "en")
    assert blocked is True
    assert not contains_forbidden_promise(safe)

    legit_decline = "I'm sorry, I can't promise any discounts, refunds, or free delivery."
    assert not contains_forbidden_promise(legit_decline)


def test_pii_logging_filter_masks_inline_addresses():
    import logging
    from app.safety import PIIMaskingFilter

    flt = PIIMaskingFilter()
    rec = logging.LogRecord("test", logging.INFO, "", 0, "Deliver to Flat 302, Shanti Apartments, Sector 21", (), None)
    assert flt.filter(rec) is True
    assert "Flat 302" not in rec.msg
    assert "[ADDRESS_MASKED]" in rec.msg
