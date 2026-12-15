"""'By current journey step' follows the journey, not the counts (15-Dec-2026)."""
from app.services.intel_infunnel import (
    JOURNEY_STEP_ORDER, breakdown, step_label, step_order_index,
)


def _row(step, n, bucket="af_paid_pending"):
    return {"current_step": step, "n": n, "bucket": bucket, "rfd": False}


def _ordered(rows):
    return [o["name"] for o in sorted(breakdown(rows, lambda r: step_label(r["current_step"])),
                                      key=lambda o: step_order_index(o["name"]))]


def test_small_early_step_sorts_above_a_large_later_one():
    """The point of the change: a queue building at PAN verification must sit
    next to the step before it, not be pushed down by its own size."""
    names = _ordered([_row("disbursement", 5000), _row("pan_verification", 3)])
    assert names == ["Pan verification", "Disbursement"]


def test_order_matches_the_journey():
    names = _ordered([_row(k, 1) for k in reversed(JOURNEY_STEP_ORDER)])
    assert names == [step_label(k) for k in JOURNEY_STEP_ORDER]


def test_every_live_step_is_mapped():
    """Every current_step the warehouse holds must have a position, or it
    would silently fall to the bottom of the table."""
    live = {"assessment_fee_payment", "personal_details", "pan_verification",
            "address_submission", "disbursement", "ekyc_ckyc", "loan_application",
            "selfie_match", "bank_details", "credit_queue", "enach_mandate",
            "professional_details", "agreement_signing", "consent_signing",
            "pdq_check", "consent_terms", "login_signup"}
    assert live <= set(JOURNEY_STEP_ORDER)


def test_unknown_step_goes_last_not_first():
    names = _ordered([_row("brand_new_step", 9), _row("disbursement", 1)])
    assert names == ["Disbursement", "Brand new step"]
    assert step_order_index("Brand new step") == 99


def test_missing_steps_are_simply_absent():
    """A step with nobody on it is not invented as a zero row."""
    names = _ordered([_row("bank_details", 2)])
    assert names == ["Bank details"]


def test_breakdown_totals_are_untouched_by_reordering():
    rows = [_row("disbursement", 5), _row("pan_verification", 3, "af_not_paid")]
    before = {o["name"]: o["total"] for o in breakdown(rows, lambda r: step_label(r["current_step"]))}
    after = {o["name"]: o["total"] for o in sorted(
        breakdown(rows, lambda r: step_label(r["current_step"])),
        key=lambda o: step_order_index(o["name"]))}
    assert before == after
