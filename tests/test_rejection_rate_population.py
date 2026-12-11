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


# ── per-reason / category deep-dive (drill) ─────────────────────────────────

def _drill_sql(fn):
    seen = {}
    flt = svc.AnalysisFilter("2026-12-01", "2026-12-09", "event", None, None, [])
    flt.params.update({"rcat": "Lender", "rj": ["x"], "rl": [""]})
    orig = repo.run_query
    repo.run_query = lambda sql, params=None: seen.setdefault("sql", sql) and [{}]
    try:
        fn(flt, repo.drill_where(cat=True, pairs=True, subset=None))
    finally:
        repo.run_query = orig
    return seen["sql"], flt


def test_drill_sql_counts_the_slice_within_the_signup_cohort():
    for fn in (repo.fetch_drill, repo.fetch_drill_extra):
        sql, flt = _drill_sql(fn)
        assert f"_xc AS MATERIALIZED (\n            SELECT r.* FROM _r r\n            WHERE r.cat IS NOT NULL" in sql
        assert f"AND {flt.sig_in}\n        )" in sql and "cohort_n" in sql
    sql, _ = _drill_sql(repo.fetch_drill)
    assert "AS cohort_series" in sql and "FROM _xc GROUP BY 1" in sql


def _drill_payload(**over):
    d = {"totals": {"n": 30, "af_n": 0, "af_amount": 0}, "signups": 100, "cohort_n": 20,
         "all_rejected": 50, "cat_rejected": 40,
         "series": [{"period": "2026-12-01", "n": 30, "af_amount": 0, "med_hrs": 1}],
         "sig_series": [{"period": "2026-12-01", "n": 100}],
         "cohort_series": [{"period": "2026-12-01", "n": 20}],
         "cats": [], "lenders": [], "pairs": [], "steps": [], "ttr": [],
         "channels": [{"utm_source": "cready", "n": 30, "signups": 100, "cohort_n": 20}]}
    d.update(over)
    return d


def test_drill_rates_use_cohort_rejections_on_event_basis(monkeypatch):
    # event basis: 30 rejections dated in the range, but only 20 of the 100 signups were rejected
    monkeypatch.setattr(repo, "fetch_drill", lambda flt, where: _drill_payload())
    out = svc.drill("2026-12-01", "2026-12-01", "event", cat_key="lender")
    assert out["totals"]["n"] == 30                       # the count stays event-dated
    assert out["totals"]["pct_of_signups"] == 20.0        # 20 / 100, not 30 / 100
    assert out["series"][0]["rate"] == 20.0 and out["series"][0]["n"] == 30
    assert out["channels"][0]["rate"] == 20.0


def test_drill_extra_segment_rate_uses_cohort(monkeypatch):
    monkeypatch.setattr(repo, "fetch_drill_extra", lambda flt, where: {
        "n": 30, "score_bands": [],
        "segments": [{"dim": svc.SEGMENT_DIMS[0], "seg": "x", "n": 30, "signups": 100, "cohort_n": 20}]})
    out = svc.drill_extra("2026-12-01", "2026-12-01", "event", cat_key="lender")
    seg = out["segments"][svc.SEGMENT_DIMS[0]][0]
    assert seg["rate"] == 20.0 and seg["n"] == 30


def test_drill_reason_label_resolved_over_both_populations(monkeypatch):
    bases = []

    def reasons(flt):
        bases.append(flt.basis)
        jrr = "only in cohort rows" if flt.basis == "cohort" else "event text"
        return [{"cat": "Lender", "jrr": jrr, "lrr": None}]
    monkeypatch.setattr(repo, "fetch_analysis_reasons", reasons)
    monkeypatch.setattr(svc, "classify", lambda cat, jrr, lrr: ("Same label", [], None))
    flt, where, _ = svc._drill_slice("2026-12-01", "2026-12-09", "event", None, None, "lender", "Same label", None)
    assert bases == ["event", "cohort"]
    assert sorted(flt.params["rj"]) == ["event text", "only in cohort rows"]
