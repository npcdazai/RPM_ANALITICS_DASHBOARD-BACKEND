"""A.F. paid cohort funnel (02-Dec-2026): stage arithmetic on /standing rows."""
from app.services.funnel import cohort_funnel


def _row(code, ip=0, rej=0, comp=0):
    return {"step_code": code, "applications": ip + rej + comp, "in_progress": ip, "rejected": rej, "completed": comp}


ROWS = [  # 2026-12-02 live snapshot (QuickMoney)
    _row("assessment_fee_payment", rej=7), _row("pan_verification", 1384, 100), _row("professional_details", 31),
    _row("ekyc_ckyc", 8, 1), _row("selfie_match", 13), _row("address_submission", 16, 27),
    _row("loan_application", 9, 10), _row("bank_details", 1, 3), _row("enach_mandate", 5), _row("pdq_check", 3),
    _row("disbursement", 30, 0, 6),
]


def test_totals_add_up_and_never_climb():
    f = cohort_funnel(ROWS)
    assert f["total"] == sum(r["applications"] for r in ROWS)
    rows = f["rows"]
    assert sum(r["wip"] + r["rejected"] for r in rows) + rows[-1]["completed"] == f["total"]
    assert rows[0]["base"] == f["total"]
    for a, b in zip(rows, rows[1:]):
        assert b["base"] == a["passed"]          # AF Base = previous Passed Forward
        assert b["base"] <= a["base"]            # never climbs back up
    assert rows[-1]["stage"] == "Disbursement" and rows[-1]["passed"] is None
    assert f["disbursed"] == 6


def test_first_rows():
    rows = cohort_funnel(ROWS)["rows"]
    af, pan = rows[0], rows[1]
    assert (af["stage"], af["base"], af["passed"], af["rejected"]) == ("AF", 1654, 1647, 7)
    assert (pan["base"], pan["wip"], pan["rejected"], pan["passed"]) == (1647, 1384, 100, 163)


def test_unlisted_steps_get_their_own_row():
    f = cohort_funnel(ROWS + [_row("personal_details", 2), {"step_code": None, "applications": 3,
                                                             "in_progress": 0, "rejected": 0, "completed": 0}])
    assert f["rows"][0]["stage"] == "Other / earlier step" and f["rows"][0]["wip"] == 5
    rows = f["rows"]
    assert sum(r["wip"] + r["rejected"] for r in rows) + rows[-1]["completed"] == f["total"]
