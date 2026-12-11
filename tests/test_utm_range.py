"""N12 (11-Dec-2026): UTM endpoints take an IST range; 'loans' = disbursed (no DB)."""
from datetime import date

from app.repositories import utm


def test_loans_are_disbursed_via_application():
    sql = utm._SQL_SOURCE_FUNNEL
    assert "COUNT(DISTINCT w.loan_id)" not in sql
    assert "l.application_id = w.application_id" in sql and "l.status IN ('active', 'closed', 'overdue')" in sql


def test_every_ranged_query_binds_range(monkeypatch):
    seen = []
    monkeypatch.setattr(utm, "run_query", lambda sql, params=None: seen.append((sql, params)) or [])
    for fn in (utm.fetch_sources, utm.fetch_mediums, utm.fetch_campaigns, utm.fetch_source_funnel):
        fn(date(2026, 12, 1), date(2026, 12, 9))
    for sql, params in seen:
        assert "%(d0)s" in sql and params == {"d0": date(2026, 12, 1), "d1": date(2026, 12, 9)}
