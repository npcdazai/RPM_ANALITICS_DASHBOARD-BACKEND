"""N4 (11-Dec-2026): rejection rates use the same journeys in numerator and
denominator (signups in the range), on both bases (no DB)."""
import inspect

from app.repositories import rejections as repo
from app.services import rejections as svc


def _sql(fn, basis):
    seen = {}
    flt = svc.AnalysisFilter("2026-12-01", "2026-12-09", basis, None, None, [])
    orig = repo.run_query
    repo.run_query = lambda sql, params=None: seen.setdefault("sql", sql) and [{}]
    try:
        fn(flt)
    except Exception:  # noqa: BLE001 — only the SQL text matters
        pass
    finally:
        repo.run_query = orig
    return seen["sql"], flt


def test_denominators_carry_cohort_numerators():
    sql, flt = _sql(repo.fetch_analysis_denominators, "event")
    assert f"WHERE {flt.sig_in} AND cat IS NOT NULL)" in sql
    for k in ("cohort_internal", "cohort_manual", "cohort_lender", "cohort_unattributed"):
        assert k in sql


def test_series_and_channels_carry_cohort_rejected():
    for fn in (repo.fetch_analysis_series, repo.fetch_analysis_channels):
        sql, _ = _sql(fn, "event")
        assert "cohort_rejected" in sql


def test_service_rates_use_cohort_counts():
    src = inspect.getsource(svc.analysis)
    assert '_pct(int(den.get("cohort_rejected") or 0), signups)' in src
    assert '_pct(p["cohort_rejected"], p["signups"])' in src
    assert '_pct(rej, p["signups"])' not in src
