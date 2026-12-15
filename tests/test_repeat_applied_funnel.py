"""'Applied again' funnel on the Repeat page (15-Dec-2026). No DB needed."""
from app.services import intel_repeat as RP


def _c(uid, **flags):
    base = {"user_id": uid, "applied_again": True, "na_journey_id": uid, "na_step": None,
            "na_af_paid": False, "na_kyc_done": False, "na_app_done": False,
            "na_submitted": False, "na_approved": False, "na_disbursed": False,
            "na_rejected": False}
    base.update(flags)
    return base


def test_funnel_never_rises():
    """The flags are not cumulative -- live data has journeys 'Sent to
    lender' without app_done. A stage must count anyone who reached it OR
    anything later, or the funnel goes up in the middle."""
    cust = [_c(1, na_submitted=True), _c(2, na_af_paid=True)]
    rows, _, n, _, _ = RP.applied_again_funnel(cust)
    assert n == 2
    counts = [r["n"] for r in rows]
    assert counts == sorted(counts, reverse=True), counts
    by = {r["stage"]: r["n"] for r in rows}
    # Customer 1 skipped app_done but is past it.
    assert by["Loan application"] == 1
    assert by["Sent to lender"] == 1


def test_signup_row_is_everyone_who_applied():
    cust = [_c(i) for i in range(5)]
    rows, _, n, _, _ = RP.applied_again_funnel(cust)
    assert rows[0]["stage"] == "Signed up again"
    assert rows[0]["n"] == n == 5 and rows[0]["pct"] == 100.0


def test_customers_who_did_not_apply_are_excluded():
    cust = [_c(1), {"user_id": 2, "applied_again": False, "na_journey_id": None}]
    _, _, n, _, _ = RP.applied_again_funnel(cust)
    assert n == 1


def test_applied_flag_without_a_new_journey_is_excluded():
    """applied_again is also true for a new loan whose journey began BEFORE
    the repayment; there is no later journey to place on the funnel."""
    cust = [{"user_id": 9, "applied_again": True, "na_journey_id": None}]
    rows, steps, n, _, live = RP.applied_again_funnel(cust)
    assert n == 0 and live == 0 and steps == []
    assert all(r["n"] == 0 for r in rows)


def test_rejected_counted_at_their_stage_not_as_still_moving():
    cust = [_c(1, na_submitted=True, na_rejected=True), _c(2, na_submitted=True)]
    rows, steps, n, rejected, live = RP.applied_again_funnel(cust)
    by = {r["stage"]: r["n"] for r in rows}
    assert by["Sent to lender"] == 2      # both reached it
    assert rejected == 1 and live == 1    # only one is still moving
    assert sum(s["n"] for s in steps) == 1


def test_disbursed_are_not_still_moving():
    cust = [_c(1, na_disbursed=True), _c(2, na_af_paid=True, na_step="bank_details")]
    _, steps, _, _, live = RP.applied_again_funnel(cust)
    assert live == 1
    assert steps == [{"step": "Bank Details", "n": 1, "pct": 100.0}]


def test_step_label_matches_the_in_funnel_page():
    from app.services.intel_infunnel import step_label
    for raw in ("assessment_fee_payment", "enach_mandate", None):
        assert RP._step_label(raw) == step_label(raw)


def test_furthest_stage_picks_the_latest_flag():
    assert RP._applied_stage(_c(1, na_af_paid=True, na_disbursed=True)) == "Disbursed"
    assert RP._applied_stage(_c(2, na_af_paid=True)) == "AF paid"
    assert RP._applied_stage(_c(3)) == "Signed up again"


def test_unknown_step_is_labelled_not_dropped():
    cust = [_c(1, na_step=None)]
    _, steps, _, _, live = RP.applied_again_funnel(cust)
    assert live == 1 and steps == [{"step": "Unknown", "n": 1, "pct": 100.0}]
