"""Rollups vs live queries — identical results, before and after incremental
updates, deletes and corrected history. Local disposable fixture DB only.

Tests run in file order (one scenario):
  1. backfill → every rollup-backed repository function returns exactly what
     its live SQL returns (same keys, same Python types, same values);
  2. inserts + updates → one incremental pass → still identical;
  3. a hard DELETE and a moved date (both invisible to incremental passes)
     → `verify` reports the drift → `verify --fix` repairs it → identical;
  4. a retried pass changes nothing (idempotent, no double counting).
"""
import json

import pytest

from app.repositories import (bre, credit, disbursements, fees, funnel, kyc,
                              overview, rejections, repayments, rollups, signups, utm)
from app.services import overview as overview_svc
from app.workers import rollup as worker

# (name, callable, order-insensitive?)
FUNCS = [
    ("overview.monthly_signups", overview.fetch_monthly_signups, False),
    ("overview.monthly_kyc", overview.fetch_monthly_kyc, False),
    ("overview.monthly_fees", overview.fetch_monthly_fees, False),
    ("overview.monthly_disb", overview.fetch_monthly_disb, False),
    ("funnel.months", funnel.fetch_months, False),
    ("funnel.monthly_signups", funnel.fetch_monthly_signups, False),
    ("funnel.monthly_kyc", funnel.fetch_monthly_kyc, False),
    ("funnel.monthly_fees", funnel.fetch_monthly_fees, False),
    ("funnel.monthly_loans", funnel.fetch_monthly_loans, False),
    ("signups.monthly", signups.fetch_monthly, False),
    ("signups.daily_90d", signups.fetch_daily_90d, False),
    ("kyc.monthly_signups", kyc.fetch_monthly_signups, False),
    ("kyc.monthly_kyc", kyc.fetch_monthly_kyc, False),
    ("fees.monthly", fees.fetch_monthly, False),
    ("fees.daily_full", fees.fetch_daily_full, False),
    ("fees.daily_simple", fees.fetch_daily_simple, False),
    ("fees.detail", fees.fetch_detail, False),
    ("fees.agg", lambda: [fees.fetch_fees_agg()], False),
    ("disb.monthly", disbursements.fetch_monthly, False),
    ("disb.daily", disbursements.fetch_daily, False),
    ("disb.kpi_agg", lambda: [disbursements.fetch_kpi_monthly_agg()], False),
    ("repay.monthly", repayments.fetch_monthly, False),
    ("repay.daily_90d", repayments.fetch_daily_90d, False),
    ("rejections.monthly_all", lambda: rejections.fetch_monthly(""), False),
    ("rejections.monthly_range", lambda: rejections.fetch_monthly(
        "AND created_at >= '2026-09-10'::date AND created_at < '2026-10-20'::date + INTERVAL '1 day'",
        "2026-09-10", "2026-10-20"), False),
    ("bre.monthly_trend", bre.fetch_monthly_trend, False),
    ("bre.pt_trend_summary", bre.fetch_processing_time_trend_summary, False),
    ("bre.pt_trend", bre.fetch_processing_time_trend, False),
    ("credit.monthly_trend", credit.fetch_monthly_trend, False),
    ("credit.monthly_quality", credit.fetch_monthly_quality, False),
    ("kyc.total_users", lambda: [{"cnt": kyc.fetch_total_users()}], False),
    ("kyc.total_kyc", lambda: [{"cnt": kyc.fetch_total_kyc()}], False),
    ("fees.total_signups", lambda: [{"cnt": fees.fetch_total_signups()}], False),
    ("credit.bureau_total", lambda: [{"cnt": credit.fetch_bureau_total()}], False),
    # Service output (floats for amounts), so int vs Decimal sums compare equal.
    ("overview.kpis_all", lambda: [overview_svc.kpis("all")], False),
    # Live SQL orders only by month (sources within a month are unordered).
    ("utm.monthly_source", utm.fetch_monthly_source, True),
]


def _typed(rows, unordered):
    """Rows with (type, value) pairs so int vs Decimal mismatches are caught."""
    out = [{k: (type(v).__name__, v) for k, v in r.items()} for r in rows]
    if unordered:
        out.sort(key=lambda r: json.dumps(r, default=str, sort_keys=True))
    return out


def _snapshot(monkeypatch, enabled: bool):
    monkeypatch.setenv("ANALYTICS_ROLLUPS_ENABLED", "1" if enabled else "0")
    rollups.reset_state()
    return {name: _typed(fn(), unordered) for name, fn, unordered in FUNCS}


def _assert_parity(monkeypatch):
    live = _snapshot(monkeypatch, False)
    roll = _snapshot(monkeypatch, True)
    # The rollup path must actually have been taken.
    assert rollups.ready("core_users"), "rollups not ready — test would compare live with live"
    mismatched = [n for n in live if live[n] != roll[n]]
    assert not mismatched, {n: (live[n][:3], roll[n][:3]) for n in mismatched}
    assert all(live[n] for n in ("overview.monthly_signups", "fees.daily_full", "disb.monthly"))


@pytest.fixture(scope="module")
def wconn(fixture_db):
    conn = worker.connect()
    yield conn
    conn.close()


def test_1_backfill_then_parity(fixture_db, wconn, monkeypatch):
    out = worker.run_backfill(wconn)
    assert out["core_users"] > 0 and out["journey_facts"] > 0
    _assert_parity(monkeypatch)


def _exec(conn, sql, params=None):
    with conn.cursor() as cur:
        cur.execute(sql, params)
    conn.commit()


def test_2_incremental_inserts_and_updates(fixture_db, wconn, monkeypatch):
    c = fixture_db["conn"]
    # New signup + journey + KYC + paid AF today (all with fresh _synced_at).
    _exec(c, """
        INSERT INTO core_users (user_id, phone_number, created_at, platform, _synced_at)
        VALUES ('zz0000000000000000000001', '9999000001', now(), 'web', now());
        INSERT INTO journey_workflows (workflow_id, user_id, application_id, created_at, current_step,
                                       overall_status, is_rejected, last_activity_at, updated_at, _synced_at)
        VALUES ('zw0000000000000000000001', 'zz0000000000000000000001', 'APPZZ1', now(), 'ekyc_ckyc',
                'in_progress', false, now(), now(), now());
        INSERT INTO kyc_profiles (kyc_id, user_id, application_id, created_at, lender_name, _synced_at)
        VALUES ('zk0000000000000000000001', 'zz0000000000000000000001', 'APPZZ1', now(), 'Fintree', now());
        INSERT INTO billing_assessment_fees (kyc_id, user_id, assessment_fee_confirmed,
                                             processing_fee_paid_at, assessment_fee_amount, created_at, _synced_at)
        VALUES ('zk0000000000000000000001', 'zz0000000000000000000001', true, now(), 149, now(), now());
        INSERT INTO billing_payments (payment_id, kyc_id, user_id, payment_type, status, amount,
                                      completed_at, is_simulation, _synced_at)
        VALUES ('zp0000000000000000000001', 'zk0000000000000000000001', 'zz0000000000000000000001',
                'assessment_fee', 'completed', 149, now(), false, now());
    """)
    # Correct an OLD disbursement's amount (historical correction, date unchanged).
    _exec(c, """
        UPDATE lending_loan_disbursements SET amount = amount + 1000, _synced_at = now()
        WHERE loan_id = (SELECT loan_id FROM lending_loan_disbursements
                         WHERE status = 'completed' AND disbursed_at IS NOT NULL AND amount IS NOT NULL
                         ORDER BY disbursed_at LIMIT 1)
    """)
    # Flip an old journey to rejected-by-lender (affects workflows + journey facts).
    _exec(c, """
        UPDATE journey_workflows SET is_rejected = true, rejected_by = 'Fintree',
               overall_status = 'rejected', _synced_at = now()
        WHERE workflow_id = (SELECT workflow_id FROM journey_workflows
                             WHERE NOT is_rejected ORDER BY created_at LIMIT 1)
    """)
    res = worker.run_incremental(wconn)
    assert not res.failed, res.failed
    assert {"signups", "fees", "disbursements", "rejections"} <= res.families
    _assert_parity(monkeypatch)


def test_3_delete_and_moved_date_repaired_by_verify(fixture_db, wconn, monkeypatch):
    c = fixture_db["conn"]
    # Make all existing rows "old history": their change stamps fall outside the
    # incremental overlap window, as they would in production.
    for table in ("core_users", "kyc_profiles", "billing_assessment_fees", "billing_payments",
                  "journey_workflows", "lending_loans", "lending_loan_disbursements",
                  "lending_loan_terms", "lending_lender_integrations",
                  "lending_loan_bre_evaluations", "kyc_credit_scores", "comms_firebase_logs"):
        _exec(c, f"UPDATE {table} SET _synced_at = now() - interval '2 days'")
    _exec(c, "UPDATE journey_workflow_utm SET updated_at = now() - interval '2 days'")
    worker.run_incremental(wconn)
    # Hard delete of an old AF row — no _synced_at to detect.
    _exec(c, """DELETE FROM billing_assessment_fees WHERE kyc_id = (
                 SELECT kyc_id FROM billing_assessment_fees
                 WHERE assessment_fee_confirmed AND processing_fee_paid_at IS NOT NULL
                 ORDER BY processing_fee_paid_at LIMIT 1)""")
    # An old signup's date moved to an even older month WITHOUT touching
    # _synced_at (simulates a sync clock skew larger than the overlap).
    _exec(c, """UPDATE core_users SET created_at = created_at - interval '35 days'
                WHERE user_id = (SELECT user_id FROM core_users ORDER BY created_at DESC OFFSET 50 LIMIT 1)""")
    worker.run_incremental(wconn)
    report = worker.run_verify(wconn, fix=False)
    assert "af_paid" in report["drift"] and "signups" in report["drift"]
    fixed = worker.run_verify(wconn, fix=True)
    assert fixed["fixed"]
    assert worker.run_verify(wconn, fix=False)["drift"] == {}
    _assert_parity(monkeypatch)


def test_4_retry_is_idempotent(fixture_db, wconn, monkeypatch):
    from app.core.database import run_query
    before = run_query("SELECT metric, day, dim1, cnt, cnt_a, cnt_b, amount, amount2, amount_n "
                       "FROM analytics.daily_metrics ORDER BY 1, 2, 3")
    for _ in range(2):
        res = worker.run_incremental(wconn)
        assert not res.failed
    worker.run_reconcile(wconn, days=10)
    after = run_query("SELECT metric, day, dim1, cnt, cnt_a, cnt_b, amount, amount2, amount_n "
                      "FROM analytics.daily_metrics ORDER BY 1, 2, 3")
    assert before == after
    _assert_parity(monkeypatch)


def test_5_facts_follow_incremental_changes(fixture_db, wconn):
    """journey_facts after the mutations above still matches the live frame."""
    from app.repositories import executive_overview as repo
    from tests.db.test_exec_overview_parity import _canon
    worker.run_incremental(wconn)
    for basis in ("cohort", "event"):
        for channel in ("all", "web"):
            live = repo.fetch_overview_bundle("2026-08-20", "2026-12-31", channel, "all", basis)
            facts = repo.fetch_overview_bundle("2026-08-20", "2026-12-31", channel, "all", basis,
                                               source="facts")
            assert _canon(facts) == _canon(live)


def test_6_deleted_journey_purged_by_reconcile(fixture_db, wconn):
    from app.core.database import run_query
    c = fixture_db["conn"]
    victim = run_query("SELECT journey_id FROM analytics.journey_facts ORDER BY journey_id LIMIT 1")[0]["journey_id"]
    _exec(c, "DELETE FROM journey_workflow_utm WHERE workflow_id = %s", (victim,))
    _exec(c, "DELETE FROM journey_workflows WHERE workflow_id = %s", (victim,))
    out = worker.run_reconcile(wconn, days=2)
    assert out["facts_purged"] >= 1
    assert not run_query("SELECT 1 FROM analytics.journey_facts WHERE journey_id = %s", (victim,))


def test_7_not_ready_falls_back_to_live(fixture_db, monkeypatch):
    """Stale watermarks → readers return None → live SQL is used."""
    from app.core.database import run_write
    monkeypatch.setenv("ANALYTICS_ROLLUPS_ENABLED", "1")
    run_write("UPDATE analytics.rollup_watermarks SET last_success_at = now() - interval '1 day' "
              "WHERE source = 'core_users'")
    rollups.reset_state()
    assert rollups.monthly_count("signups") is None
    assert overview.fetch_monthly_signups()  # served live
    run_write("UPDATE analytics.rollup_watermarks SET last_success_at = now() WHERE source = 'core_users'")
    rollups.reset_state()
    assert rollups.monthly_count("signups") is not None
