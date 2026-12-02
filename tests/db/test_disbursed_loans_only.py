"""A disbursal counts only when the disbursement row is completed AND its loan
is active / closed / overdue (02-Dec-2026). Cancelled or rejected loans with a
'completed' disbursement row are excluded everywhere: Disbursements page,
Overview, Funnel, the rollup metric and its live tail. Local fixture DB only."""
import pytest

from app.repositories import disbursements, funnel, rollups
from app.services import overview as overview_svc
from app.workers import rollup as worker

_RULE_COUNT = """
    SELECT count(*) AS n, COALESCE(SUM(d.amount), 0) AS amt
    FROM lending_loans l JOIN lending_loan_disbursements d ON d.loan_id = l.loan_id AND d.status = 'completed'
    WHERE l.status IN ('active', 'closed', 'overdue') AND d.disbursed_at IS NOT NULL"""


def _q(conn, sql):
    with conn.cursor() as cur:
        cur.execute(sql)
        rows = cur.fetchall() if cur.description else None
    conn.commit()
    return rows


@pytest.fixture(scope="module")
def db(fixture_db):
    c = fixture_db["conn"]
    # Two loans whose disbursement row says 'completed' but whose loan was
    # cancelled / rejected, one genuine (closed) loan, all disbursed today and
    # 40 days ago (rollup days and the live tail are both exercised).
    _q(c, """
        INSERT INTO lending_loans (loan_id, application_id, borrower_id, customer_id, status, created_at, lender_name)
        VALUES ('dz0000000000000000000001', 'APPDZ1', 'dzb000000000000000000001', 'DZC1', 'cancelled', now() - interval '41 days', 'L'),
               ('dz0000000000000000000002', 'APPDZ2', 'dzb000000000000000000002', 'DZC2', 'rejected',  now() - interval '1 day',   'L'),
               ('dz0000000000000000000003', 'APPDZ3', 'dzb000000000000000000003', 'DZC3', 'closed',    now() - interval '1 day',   'L');
        INSERT INTO lending_loan_disbursements (loan_id, status, amount, net_disbursed_amount, disbursed_at, transaction_id)
        VALUES ('dz0000000000000000000001', 'completed', 5000, 4800, now() - interval '40 days', 'TDZ1'),
               ('dz0000000000000000000002', 'completed', 7000, 6800, now(), 'TDZ2'),
               ('dz0000000000000000000003', 'completed', 3000, 2900, now(), 'TDZ3');
    """)
    w = worker.connect()
    worker.run_backfill(w)
    w.close()
    expected = _q(c, _RULE_COUNT)[0]
    all_completed = _q(c, "SELECT count(*) FROM lending_loan_disbursements "
                          "WHERE status = 'completed' AND disbursed_at IS NOT NULL")[0][0]
    assert all_completed - expected[0] >= 2, "fixture must contain excluded loans"
    return {"conn": c, "n": expected[0], "amt": float(expected[1])}


@pytest.mark.parametrize("on", [False, True], ids=["live", "rollup"])
def test_totals_follow_the_rule(db, monkeypatch, on):
    monkeypatch.setenv("ANALYTICS_ROLLUPS_ENABLED", "1" if on else "0")
    rollups.reset_state()
    if on:
        assert rollups.headline_totals() is not None, "rollup path must be taken"
    assert overview_svc.kpis("all")["total_disb"] == db["n"]
    assert overview_svc.kpis("all")["total_disb_amt"] == pytest.approx(db["amt"])
    assert int(disbursements.fetch_kpi_monthly_agg()["cnt"]) == db["n"]
    assert sum(int(r["cnt"]) for r in disbursements.fetch_monthly()) == db["n"]
    assert sum(int(r["cnt"]) for r in funnel.fetch_monthly_disbursed()) == db["n"]


def test_rollup_metric_matches_rule_per_day(db):
    c = db["conn"]
    diff = _q(c, """
        WITH live AS (
            SELECT (d.disbursed_at AT TIME ZONE 'Asia/Kolkata')::date AS day, count(*) AS n
            FROM lending_loans l JOIN lending_loan_disbursements d ON d.loan_id = l.loan_id AND d.status = 'completed'
            WHERE l.status IN ('active', 'closed', 'overdue') AND d.disbursed_at IS NOT NULL GROUP BY 1),
        roll AS (SELECT day, SUM(cnt) AS n FROM analytics.daily_metrics WHERE metric = 'disbursed' GROUP BY 1)
        SELECT COALESCE(live.day, roll.day) FROM live FULL JOIN roll USING (day)
        WHERE live.n IS DISTINCT FROM roll.n""")
    assert diff == []


def test_funnel_counts_exclude_cancelled(db, monkeypatch):
    monkeypatch.setenv("ANALYTICS_ROLLUPS_ENABLED", "0")
    rollups.reset_state()
    # funnel counts by loan creation date: the rejected (created yesterday) is out, the closed one in
    counts = funnel.fetch_counts_loans(None, None)
    n_rule = _q(db["conn"], """
        SELECT count(DISTINCT l.loan_id) FROM lending_loans l
        JOIN lending_loan_disbursements d ON d.loan_id = l.loan_id AND d.status = 'completed'
        WHERE l.status IN ('active', 'closed', 'overdue')""")[0][0]
    assert counts["disbursed"] == n_rule
    # overview.today() needs the v_repayment_report view, which the fixture
    # schema lacks; its disbursal SQL is covered by tests/test_disbursed_rule.py.


def test_drift_check_clean_after_spec_change(db):
    w = worker.connect()
    out = worker.run_verify(w, fix=False)
    w.close()
    assert "disbursed" not in out["drift"]
