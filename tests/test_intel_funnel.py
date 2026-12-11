"""Unit tests for the pure-Python parts of the funnel pages (no DB)."""
from app.services import intel_funnel as F


def test_screening_groups_first_match_and_order():
    counts = {
        "PAN verification failed": 3,
        "pan name mismatch (rejection flag passed)": 2,
        "Request limit exceeded": 2,
        "Age not in range": 1,
        "  ": 1,
        None: 2,
        "something odd": 1,
    }
    out = F.screening_groups(counts)
    labels = [x[0] for x in out]
    assert out[0] == ("(no reason recorded)", 3, 0)          # blank + None, ties broken by label
    assert ("PAN–name mismatch", 2, 2) in out                  # lender-flag count
    assert ("PAN verification failed", 3, 0) in out
    assert "Age outside 21–58" in labels and "Other" in labels
    assert [x[1] for x in out] == sorted((x[1] for x in out), reverse=True)


def test_funnel_rows_pct_of_signups_and_previous():
    seg = {"n": 10, "r_af_paid": 5, "r_kyc_done": 4, "r_app_done": 4, "r_submitted": 2,
           "r_approved": 1, "r_rfd": 1, "r_disbursed": 0}
    rows = F._funnel_rows([("all", seg)])
    assert [r["all_n"] for r in rows] == [10, 5, 4, 4, 2, 1, 1, 0]
    assert rows[1]["all_pct"] == 50.0 and rows[1]["all_prev"] == 50.0
    assert rows[2]["all_prev"] == 80.0
    assert rows[6]["stage"] == "Ready for disbursal" and rows[6]["all_prev"] == 100.0
    assert rows[7]["all_prev"] == 0.0
    empty = F._funnel_rows([("x", {k: 0 for k in seg})])
    assert empty[0]["x_pct"] is None


def test_lender_reason_key_falls_back_to_journey_reason():
    assert F._lender_reason_key("Rejected", "low score") == "low score"
    assert F._lender_reason_key(" ", None) == " "
    assert F._lender_reason_key("bureau", "x") == "bureau"
    assert F._lender_reason_key(None, None) is None


def test_rfd_stage_and_reach():
    assert [k for k, _ in F.STAGES][-3:] == ["approved", "rfd", "disbursed"]
    assert "c.rfd" in F._reach_expr("approved") and "c.disbursed" in F._reach_expr("rfd")
    assert "WHEN c.rfd THEN 'Ready for disbursal (RFD)'" in F._stage_expr()
    from app.services._sql import intel as I
    sql = I.rfd_sql("f")
    assert "f.current_step = 'disbursement'" in sql and "NOT COALESCE(f.disbursed, FALSE)" in sql
    assert "COALESCE(f.af_paid, FALSE)" in sql and "'cancelled'" in sql
