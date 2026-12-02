"""Every disbursal count carries the 02-Dec-2026 rule (no database needed):
completed disbursement row AND loan status active/closed/overdue."""
import pytest

from app.repositories import disbursements, funnel, overview, rollups
from app.services._sql import disbursed
from app.workers import rollup as worker

RULE = "dl_.status IN ('active', 'closed', 'overdue')"


def test_predicate_shape():
    p = disbursed.completed_disbursal("d")
    assert p.startswith("d.status = 'completed' AND EXISTS (")
    assert "dl_.loan_id = d.loan_id" in p and RULE in p
    assert "lending_loan_disbursements.loan_id" in disbursed.completed_disbursal()
    assert disbursed.DISBURSED_LOAN_STATUSES == ("active", "closed", "overdue")


@pytest.mark.parametrize("sql", [
    disbursements._SQL_MONTHLY, disbursements._SQL_DAILY, disbursements._SQL_TICKET_BUCKETS,
    disbursements._SQL_TICKET_BUCKETS_COUNT_ALIAS, disbursements._SQL_TICKET_AMOUNTS,
    disbursements._SQL_HOURLY, disbursements._SQL_KPI_MONTHLY_AGG,
    overview._SQL_MONTHLY_DISB, funnel._SQL_MONTHLY_DISBURSED,
], ids=["disb_monthly", "disb_daily", "ticket_buckets", "ticket_buckets_count", "ticket_amounts",
        "disb_hourly", "disb_kpi_agg", "overview_monthly", "funnel_monthly"])
def test_static_queries_apply_rule(sql):
    assert RULE in sql


def test_rollup_metric_and_headline_tail_apply_rule():
    spec = next(s for s in worker.SPECS if s.metric == "disbursed")
    assert spec.source == "lending_loan_disbursements"     # watermark source unchanged
    assert RULE in spec.where
    assert RULE in rollups.HEADLINE_KPIS["disbursed"][3]
    assert RULE in rollups._HEADLINE_SQL


def test_today_and_range_queries_apply_rule(monkeypatch):
    from app.services import overview as svc
    seen = []
    monkeypatch.setattr(overview, "run_query", lambda sql, *a, **k: seen.append(sql) or [{}])
    for call in (lambda: overview.fetch_today("WITH x AS (SELECT 1)", "", "", ""),
                 lambda: overview.fetch_range("WITH x AS (SELECT 1)", "TRUE", "TRUE", "TRUE",
                                              svc.completed_disbursal() + " AND TRUE", "TRUE")):
        try:
            call()
        except Exception:  # noqa: BLE001 — only the SQL text matters here
            pass
    assert seen and all(RULE in s for s in seen)


def test_lender_rollup_applies_rule(monkeypatch):
    seen = {}
    monkeypatch.setattr(disbursements, "run_query", lambda sql, *a, **k: seen.setdefault("sql", sql) and [])
    disbursements.fetch_lender_rollup(today_str="2026-12-02", yesterday_str="2026-12-01",
                                      last_7_str="2026-11-26", last_30_str="2026-11-03", mtd_str="2026-12-01")
    assert "l.status IN ('active', 'closed', 'overdue')" in seen["sql"]
