"""'Applied again' funnel on the Repeat page (15-Dec-2026).

One table: the funnel, with the customers still moving hung off the stage
they actually reached and the pages they are sitting on. No DB needed."""
from app.services import intel_repeat as RP


def _c(uid, **flags):
    base = {"user_id": uid, "applied_again": True, "na_journey_id": uid, "na_step": None,
            "na_af_paid": False, "na_kyc_done": False, "na_app_done": False,
            "na_submitted": False, "na_approved": False, "na_disbursed": False,
            "na_rejected": False}
    base.update(flags)
    return base


def _by_stage(rows):
    return {r["stage"]: r for r in rows}


def test_funnel_never_rises():
    """The flags are not cumulative -- live data has journeys 'Sent to
    lender' without app_done. A stage must count anyone who reached it OR
    anything later, or the funnel goes up in the middle."""
    rows, n, _, _ = RP.applied_again_funnel([_c(1, na_submitted=True), _c(2, na_af_paid=True)])
    assert n == 2
    counts = [r["n"] for r in rows]
    assert counts == sorted(counts, reverse=True), counts
    by = _by_stage(rows)
    assert by["Loan application"]["n"] == 1      # customer 1 skipped it but is past it
    assert by["Sent to lender"]["n"] == 1


def test_signup_row_is_everyone_who_applied():
    rows, n, _, _ = RP.applied_again_funnel([_c(i) for i in range(5)])
    assert rows[0]["stage"] == "Signed up again"
    assert rows[0]["n"] == n == 5 and rows[0]["pct"] == 100.0


def test_waiting_column_accounts_for_every_moving_customer():
    """The merge's invariant: nobody still moving may fall out of the table."""
    cust = [_c(1), _c(2, na_af_paid=True), _c(3, na_disbursed=True),
            _c(4, na_submitted=True, na_rejected=True)]
    rows, _, rejected, live = RP.applied_again_funnel(cust)
    assert live == 2 and rejected == 1
    assert sum(r["live"] for r in rows) == live


def test_waiting_is_the_furthest_stage_not_the_page():
    """Grouping is by the stage reached. Mapping a page onto a stage would be
    guesswork -- the journey has seventeen steps and the funnel seven."""
    cust = [_c(1, na_af_paid=True, na_step="address_submission")]
    rows, _, _, _ = RP.applied_again_funnel(cust)
    by = _by_stage(rows)
    assert by["AF paid"]["live"] == 1              # the stage they reached
    assert by["KYC complete"]["live"] == 0         # not where the page sits
    assert by["AF paid"]["live_page"] == "Address 1"


def test_pages_are_busiest_first_with_the_tail_summarised():
    cust = ([_c(i, na_step="address_submission") for i in range(5)]
            + [_c(10 + i, na_step="selfie_match") for i in range(3)]
            + [_c(20, na_step="bank_details"), _c(21, na_step="agreement_signing")])
    rows, _, _, _ = RP.applied_again_funnel(cust)
    page = _by_stage(rows)["Signed up again"]["live_page"]
    assert page == "Address 5, Selfie 3, +2 more"


def test_finished_journeys_are_not_waiting():
    cust = [_c(1, na_disbursed=True), _c(2, na_submitted=True, na_rejected=True)]
    rows, n, rejected, live = RP.applied_again_funnel(cust)
    assert n == 2 and rejected == 1 and live == 0
    assert all(r["live"] == 0 and r["live_page"] == "" for r in rows)
    # ... but both still count towards how far they got.
    assert _by_stage(rows)["Sent to lender"]["n"] == 2


def test_customers_who_did_not_apply_are_excluded():
    _, n, _, _ = RP.applied_again_funnel(
        [_c(1), {"user_id": 2, "applied_again": False, "na_journey_id": None}])
    assert n == 1


def test_applied_flag_without_a_new_journey_is_excluded():
    """applied_again is also true for a new loan whose journey began BEFORE
    the repayment; there is no later journey to place on the funnel."""
    rows, n, _, live = RP.applied_again_funnel(
        [{"user_id": 9, "applied_again": True, "na_journey_id": None}])
    assert n == 0 and live == 0
    assert all(r["n"] == 0 for r in rows)


def test_step_label_matches_the_in_funnel_page():
    from app.services.intel_infunnel import step_label
    for raw in ("assessment_fee_payment", "enach_mandate", None):
        assert RP._step_label(raw) == step_label(raw)


def test_furthest_stage_picks_the_latest_flag():
    assert RP._applied_stage(_c(1, na_af_paid=True, na_disbursed=True)) == "Disbursed"
    assert RP._applied_stage(_c(2, na_af_paid=True)) == "AF paid"
    assert RP._applied_stage(_c(3)) == "Signed up again"


def test_unknown_step_is_named_not_dropped():
    rows, _, _, live = RP.applied_again_funnel([_c(1, na_step=None)])
    assert live == 1
    assert _by_stage(rows)["Signed up again"]["live_page"] == "Unknown 1"
