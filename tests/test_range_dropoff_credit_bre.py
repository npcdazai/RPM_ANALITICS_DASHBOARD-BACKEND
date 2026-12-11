"""N12 (11-Dec-2026): Drop-off / Credit Score / BRE take an optional IST range (no DB)."""
from datetime import date

import pytest
from fastapi import HTTPException

from app.repositories import _date_scope as ds
from app.repositories import bre as brepo, credit as crepo, dropoff as drepo, rollups

D0, D1 = date(2026, 12, 1), date(2026, 12, 9)


def _capture(monkeypatch, mod, rows=None):
    seen = []
    monkeypatch.setattr(mod, "run_query", lambda sql, params=None, *a, **k: seen.append((sql, params)) or (
        rows if rows is not None else [{"cnt": 0, "v": 0, "total": 0}]))
    return seen


def test_scoped_rewrites_from_and_escapes_percent():
    sql = "SELECT 1 FROM journey_workflows WHERE x NOT LIKE '%mpin%'"
    out = ds.scoped(sql, "journey_workflows", ds.table_range("journey_workflows", "workflow_started_at"))
    assert "FROM (SELECT * FROM journey_workflows WHERE" in out and out.endswith("'%%mpin%%'")
    assert "workflow_started_at < %(d1)s::date + 1" in out
    # psycopg-style interpolation must not choke on the escaped literal
    assert (out % {"d0": "'2026-12-01'", "d1": "'2026-12-09'"}).endswith("'%mpin%'")
    with pytest.raises(ValueError):
        ds.scoped("SELECT 1 FROM other", "journey_workflows", "SELECT 1")


@pytest.mark.parametrize("fn", ["fetch_combined", "fetch_time_analysis_filtered", "fetch_dropoff_steps",
                                "fetch_current_steps", "fetch_workflow_status", "fetch_time_analysis",
                                "fetch_kpi_rows"])
def test_dropoff_journey_queries_use_journey_start(monkeypatch, fn):
    seen = _capture(monkeypatch, drepo)
    getattr(drepo, fn)(D0, D1)
    sql, params = seen[-1]
    assert "workflow_started_at >= %(d0)s::date" in sql and params == {"d0": D0, "d1": D1}
    getattr(drepo, fn)()
    assert seen[-1][1] is None and "workflow_started_at" not in seen[-1][0]     # all history unchanged


@pytest.mark.parametrize("fn", ["fetch_step_completion_filtered", "fetch_step_completion"])
def test_dropoff_steps_follow_their_journey(monkeypatch, fn):
    seen = _capture(monkeypatch, drepo)
    getattr(drepo, fn)(D0, D1)
    sql, _ = seen[-1]
    assert "JOIN journey_workflows w USING (workflow_id)" in sql and "w.workflow_started_at" in sql


def test_credit_range_uses_fetched_at_and_skips_rollups(monkeypatch):
    seen = _capture(monkeypatch, crepo)
    monkeypatch.setattr(rollups, "headline_totals", lambda: pytest.fail("rollup must not serve a range"))
    monkeypatch.setattr(rollups, "credit_monthly_trend", lambda: pytest.fail("rollup must not serve a range"))
    crepo.fetch_bureau_total(D0, D1)
    crepo.fetch_monthly_trend(D0, D1)
    crepo.fetch_stats(D0, D1)
    assert all("fetched_at >= %(d0)s::date" in s and p == {"d0": D0, "d1": D1} for s, p in seen)


def test_bre_range_uses_evaluation_date_and_skips_rollups(monkeypatch):
    seen = _capture(monkeypatch, brepo)
    monkeypatch.setattr(rollups, "bre_monthly_trend", lambda: pytest.fail("rollup must not serve a range"))
    brepo.fetch_monthly_trend(D0, D1)
    brepo.fetch_kpis_row(D0, D1)
    brepo.fetch_avg_rules_passed(D0, D1)
    assert len(seen) == 3
    assert all("evaluation_date >= %(d0)s::date" in s and p == {"d0": D0, "d1": D1} for s, p in seen)


def test_open_start_range_is_null_safe():
    assert "%(d0)s::date IS NULL OR" in ds.RANGE


@pytest.mark.parametrize("svc_name", ["dropoff", "credit", "bre"])
def test_summary_threads_range_to_every_query(monkeypatch, svc_name):
    import importlib
    repo = importlib.import_module(f"app.repositories.{svc_name}")
    svc = importlib.import_module(f"app.services.{svc_name}")
    seen = _capture(monkeypatch, repo, rows=[])
    one = {"total": 0, "approved": 0, "rejected": 0, "manual_review": 0, "avg_processing": 0, "avg_limit": 0,
           "avg_red_flags": 0, "avg_score": 0, "median_score": 0, "good_count": 0, "cnt": 0, "v": 0}
    monkeypatch.setattr(repo, "_run", lambda sql, d0=None, d1=None, *a: seen.append((sql, (d0, d1))) or (
        [] if "GROUP BY" in sql else [one]))     # aggregate rows vs single-row KPIs
    svc.summary(D0, D1)
    assert seen and all(p == (D0, D1) for _, p in seen)


@pytest.mark.parametrize("router_mod,route", [("dropoff", "dropoff_summary"), ("credit", "credit_summary"),
                                              ("bre", "bre_summary")])
def test_router_rejects_reversed_range(router_mod, route):
    import importlib
    r = importlib.import_module(f"app.routers.{router_mod}")
    with pytest.raises(HTTPException):
        getattr(r, route)(date_from="2026-12-09", date_to="2026-12-01")
