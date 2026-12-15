"""/disbursements/status-range (15-Dec-2026): the date-filtered status
breakdown with application and customer counts. No database needed -- the
repo call is stubbed, so these pin the SHAPE and the arithmetic."""
import pytest

from app.services import disbursements as svc


def _rows(completed=10, completed_cust=9, counted=10, pending=4, pending_cust=4):
    """Repo shape: detail rows plus a GROUPING SETS subtotal per `dated`."""
    done = {"status": "completed", "applications": completed, "customers": completed_cust,
            "amount": 1000, "net_amount": 900, "counted": counted,
            "counted_amount": 950, "counted_net": 850, "dated": True, "is_subtotal": 0}
    pend = {"status": "pending", "applications": pending, "customers": pending_cust,
            "amount": 400, "net_amount": 380, "counted": 0,
            "counted_amount": 0, "counted_net": 0, "dated": False, "is_subtotal": 0}
    return [done, {**done, "status": None, "is_subtotal": 1},
            pend, {**pend, "status": None, "is_subtotal": 1}]


@pytest.fixture
def stub(monkeypatch):
    def _apply(rows):
        monkeypatch.setattr(svc.repo, "fetch_status_range",
                            lambda d0, d1, lender=None: rows)
    return _apply


def test_dated_rows_and_backlog_are_separated(stub):
    stub(_rows())
    out = svc.status_breakdown_range("2026-12-01", "2026-12-15")
    assert [r["status"] for r in out["rows"]] == ["completed"]
    assert [r["status"] for r in out["backlog"]["rows"]] == ["pending"]
    # Backlog is point-in-time and must NOT be folded into the range total.
    assert out["total"]["applications"] == 10
    assert out["backlog"]["total"]["applications"] == 4


def test_customers_are_not_summed_across_statuses(stub):
    """One customer can hold both a completed and a pending loan, so the
    total carries its own DISTINCT count from the same scan."""
    stub(_rows(completed=10, completed_cust=9, pending=4, pending_cust=4))
    out = svc.status_breakdown_range("2026-12-01", "2026-12-15")
    assert out["total"]["customers"] == 9          # the subtotal, not 9 + 4
    assert out["total"]["customers"] <= out["total"]["applications"]


def test_counted_is_the_reconciliation_figure(stub):
    """`counted` applies the one disbursal rule, so it can be lower than the
    raw completed count -- a completed row whose loan was cancelled."""
    stub(_rows(completed=10, counted=9))
    out = svc.status_breakdown_range("2026-12-01", "2026-12-15")
    assert out["rows"][0]["applications"] == 10
    assert out["rows"][0]["counted"] == 9
    assert out["reconciliation"]["counted"] == 9
    assert out["reconciliation"]["counted_amount"] == 950


def test_percentages_use_the_matching_denominator(stub):
    stub(_rows(completed=10, completed_cust=9))
    out = svc.status_breakdown_range("2026-12-01", "2026-12-15")
    row = out["rows"][0]
    assert row["pct_applications"] == 100.0
    assert row["pct_customers"] == 100.0


def test_empty_range_does_not_divide_by_zero(stub):
    stub([])
    out = svc.status_breakdown_range("2026-12-01", "2026-12-15")
    assert out["rows"] == [] and out["total"]["applications"] == 0
    assert out["backlog"]["rows"] == []
    assert out["reconciliation"]["counted"] == 0


def test_range_echoes_back_and_open_start_is_none(stub):
    stub(_rows())
    out = svc.status_breakdown_range("2026-12-01", "2026-12-15")
    assert out["range"] == {"from": "2026-12-01", "to": "2026-12-15"}
    assert svc.status_breakdown_range(None, "2026-12-15")["range"]["from"] is None


def test_bad_range_is_rejected(stub):
    from fastapi import HTTPException
    stub(_rows())
    with pytest.raises(HTTPException):
        svc.status_breakdown_range("2026-12-15", "2026-12-01")   # reversed


def test_legacy_status_endpoint_is_untouched():
    """/status must keep its all-history, rows-only shape."""
    import inspect
    assert "fetch_status()" in inspect.getsource(svc.status_breakdown)


def test_lender_is_passed_through_and_echoed(monkeypatch):
    """The dropdown sends the exact lender_name from /summary's `lenders`."""
    seen = {}

    def fake(d0, d1, lender=None):
        seen["lender"] = lender
        return _rows()

    monkeypatch.setattr(svc.repo, "fetch_status_range", fake)
    out = svc.status_breakdown_range("2026-12-01", "2026-12-15", "FINTREE FINANCE PVT LTD")
    assert seen["lender"] == "FINTREE FINANCE PVT LTD"
    assert out["lender"] == "FINTREE FINANCE PVT LTD"


@pytest.mark.parametrize("value", [None, "", "   "])
def test_blank_lender_means_every_lender(monkeypatch, value):
    """'All Partners' sends nothing; whitespace must not become a filter that
    matches no lender and silently empties the page."""
    seen = {}

    def fake(d0, d1, lender=None):
        seen["lender"] = lender
        return _rows()

    monkeypatch.setattr(svc.repo, "fetch_status_range", fake)
    out = svc.status_breakdown_range("2026-12-01", "2026-12-15", value)
    assert seen["lender"] is None
    assert out["lender"] is None


# ── page-wide lender filter (15-Dec-2026) ────────────────────────────────────

def test_rollups_are_bypassed_when_a_lender_is_given():
    """analytics rollups carry no lender dimension, so a filtered call MUST
    hit live SQL -- otherwise the page shows all-lender numbers under a
    lender's name, which looks right and is wrong."""
    from app.repositories import disbursements as drepo
    assert drepo._live_only("FINTREE FINANCE PVT LTD") is True
    assert drepo._live_only(None) is False
    assert drepo._live_only("") is False


def test_lender_predicate_is_an_exists_on_the_loan_pk():
    """Shape matters: an EXISTS keyed on lending_loans.loan_id cannot
    multiply rows, so counts and sums stay correct when it is added."""
    from app.services._sql.disbursed import lender_matches
    p = lender_matches("d")
    assert "%(lender_names)s::text[] IS NULL OR EXISTS" in p
    assert "ll_.loan_id = d.loan_id" in p
    assert "ll_.lender_name = ANY(%(lender_names)s)" in p


def test_summary_does_not_filter_the_lenders_dropdown(monkeypatch):
    """`lenders` populates the control itself. Filtering it would strand the
    user on one option with no way back to All Partners."""
    from app.repositories import disbursements as drepo
    every = [{"lender_name": "A"}, {"lender_name": "B"}]
    monkeypatch.setattr(svc, "kpis", lambda *a, **k: {
        "signups": 10, "signup_to_disb_pct": 10.0,
        "total_disb": 1, "total_gross": 1.0, "total_net": 1.0, "avg_ticket": 1,
        "pending_cnt": 0, "pending_amt": 0.0, "ready_cnt": 0, "ready_amt": 0.0,
        "ready_by_lender": [], "pending_approval_cnt": 0, "pending_approval_amt": 0.0})
    for f in ("fetch_monthly", "fetch_daily", "fetch_status", "fetch_ticket_buckets_count_alias"):
        monkeypatch.setattr(drepo, f, lambda *a, **k: [])
    monkeypatch.setattr(drepo, "fetch_lender_rollup", lambda **k: every)
    out = svc.summary(lender="A")
    assert [r["lender_name"] for r in out["lenders"]] == ["A", "B"]
    assert out["lender"] == "A"


def test_ready_by_lender_is_filtered_on_rows(monkeypatch):
    from app.repositories import disbursements as drepo
    rows = [{"lender_name": "A", "cnt": 3, "amt": 30}, {"lender_name": "B", "cnt": 5, "amt": 50}]
    monkeypatch.setattr(drepo, "fetch_kpi_ready_by_lender", lambda: rows)
    monkeypatch.setattr(drepo, "fetch_kpi_monthly_agg", lambda *a, **k: {"cnt": 1, "gross": 1, "net": 1})
    monkeypatch.setattr(drepo, "fetch_kpi_pending", lambda *a, **k: {"cnt": 0, "total": 0})
    monkeypatch.setattr(drepo, "fetch_kpi_pending_approval", lambda *a, **k: {"cnt": 0, "total": 0})
    assert svc.kpis("A")["ready_cnt"] == 3
    assert svc.kpis(None)["ready_cnt"] == 8


# ── sign-up KPI (15-Dec-2026) ────────────────────────────────────────────────

def test_signup_conversion_is_disbursals_over_signups(monkeypatch):
    from app.repositories import disbursements as drepo
    monkeypatch.setattr(drepo, "fetch_signups_total", lambda: 1000)
    monkeypatch.setattr(drepo, "fetch_kpi_monthly_agg", lambda *a, **k: {"cnt": 25, "gross": 1, "net": 1})
    monkeypatch.setattr(drepo, "fetch_kpi_pending", lambda *a, **k: {"cnt": 0, "total": 0})
    monkeypatch.setattr(drepo, "fetch_kpi_ready_by_lender", lambda: [])
    monkeypatch.setattr(drepo, "fetch_kpi_pending_approval", lambda *a, **k: {"cnt": 0, "total": 0})
    k = svc.kpis()
    assert k["signups"] == 1000
    assert k["signup_to_disb_pct"] == 2.5


def test_no_rollup_means_no_figure_rather_than_a_wrong_one(monkeypatch):
    """signups_count returns None when the rollup is not ready. The card must
    show nothing, not a conversion computed against a missing denominator."""
    from app.repositories import disbursements as drepo
    monkeypatch.setattr(drepo, "fetch_signups_total", lambda: None)
    monkeypatch.setattr(drepo, "fetch_kpi_monthly_agg", lambda *a, **k: {"cnt": 25, "gross": 1, "net": 1})
    monkeypatch.setattr(drepo, "fetch_kpi_pending", lambda *a, **k: {"cnt": 0, "total": 0})
    monkeypatch.setattr(drepo, "fetch_kpi_ready_by_lender", lambda: [])
    monkeypatch.setattr(drepo, "fetch_kpi_pending_approval", lambda *a, **k: {"cnt": 0, "total": 0})
    k = svc.kpis()
    assert k["signups"] is None and k["signup_to_disb_pct"] is None


def test_zero_signups_does_not_divide_by_zero(monkeypatch):
    from app.repositories import disbursements as drepo
    monkeypatch.setattr(drepo, "fetch_signups_total", lambda: 0)
    monkeypatch.setattr(drepo, "fetch_kpi_monthly_agg", lambda *a, **k: {"cnt": 0, "gross": 0, "net": 0})
    monkeypatch.setattr(drepo, "fetch_kpi_pending", lambda *a, **k: {"cnt": 0, "total": 0})
    monkeypatch.setattr(drepo, "fetch_kpi_ready_by_lender", lambda: [])
    monkeypatch.setattr(drepo, "fetch_kpi_pending_approval", lambda *a, **k: {"cnt": 0, "total": 0})
    assert svc.kpis()["signup_to_disb_pct"] is None


def test_signups_ignore_the_lender_filter(monkeypatch):
    """A sign-up carries no lender, so the denominator cannot narrow. The
    card says so; this pins that it does not silently change."""
    from app.repositories import disbursements as drepo
    seen = []
    monkeypatch.setattr(drepo, "fetch_signups_total", lambda: (seen.append(1), 500)[1])
    monkeypatch.setattr(drepo, "fetch_kpi_monthly_agg", lambda *a, **k: {"cnt": 5, "gross": 1, "net": 1})
    monkeypatch.setattr(drepo, "fetch_kpi_pending", lambda *a, **k: {"cnt": 0, "total": 0})
    monkeypatch.setattr(drepo, "fetch_kpi_ready_by_lender", lambda: [])
    monkeypatch.setattr(drepo, "fetch_kpi_pending_approval", lambda *a, **k: {"cnt": 0, "total": 0})
    assert svc.kpis("FINTREE FINANCE PVT LTD")["signups"] == 500
    assert svc.kpis(None)["signups"] == 500
