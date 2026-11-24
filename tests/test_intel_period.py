"""Unit tests for the period / target / forecast intel pages (no DB).

Cross-checked against the portal's pandas behaviour: pd.DateOffset month
clamping, Period('Q-MAR') financial-year quarters, metrics._delta, the
target-sheet chain, and the forecast's bincount / convolution / pipeline maths.
"""
from datetime import date

import pytest

from app.services import intel_forecast as F
from app.services import intel_period as P
from app.services import intel_target as T


# ── period date maths ────────────────────────────────────────────────────────

@pytest.mark.parametrize("d, n, want", [
    (date(2026, 10, 7), -1, date(2026, 9, 7)),
    (date(2026, 10, 31), -1, date(2026, 9, 30)),      # 31st -> last day of shorter month
    (date(2026, 3, 31), -1, date(2026, 2, 28)),
    (date(2024, 2, 29), -12, date(2023, 2, 28)),      # leap day one year back
    (date(2026, 1, 15), -1, date(2025, 12, 15)),
    (date(2026, 11, 30), 3, date(2027, 2, 28)),
])
def test_add_months_clamps_like_dateoffset(d, n, want):
    assert P.add_months(d, n) == want


@pytest.mark.parametrize("d, start, end, qn, qyear", [
    (date(2026, 4, 1), date(2026, 4, 1), date(2026, 6, 30), 1, 2027),
    (date(2026, 9, 30), date(2026, 7, 1), date(2026, 9, 30), 2, 2027),
    (date(2026, 11, 24), date(2026, 10, 1), date(2026, 12, 31), 3, 2027),
    (date(2027, 2, 10), date(2027, 1, 1), date(2027, 3, 31), 4, 2027),
    (date(2026, 3, 31), date(2026, 1, 1), date(2026, 3, 31), 4, 2026),
])
def test_fy_quarter_matches_q_mar_periods(d, start, end, qn, qyear):
    assert P.fy_quarter(d) == (start, end, qn, qyear)


def test_quarter_label():
    assert P.qlab(date(2026, 10, 1)) == "Q3 FY26-27 (Oct–Dec 2026)"
    assert P.qlab(date(2026, 1, 1)) == "Q4 FY25-26 (Jan–Mar 2026)"


def test_delta_semantics():
    assert P.delta(None, 5) == (None, None)
    assert P.delta(5, None) == (None, None)
    assert P.delta(15, 10) == (5, 50.0)
    assert P.delta(3, 0) == (3, None)            # no % change against a zero base
    assert P.delta(-2, -4) == (2, None)          # negative base: no %


def test_fmt_range():
    assert P.fmt_range((date(2026, 10, 1), date(2026, 10, 1))) == "01 Oct 2026"
    assert P.fmt_range((date(2026, 10, 1), date(2026, 10, 7))) == "01 Oct 2026 – 07 Oct 2026"


def test_wa_cost_for_range_is_inclusive():
    rows = [{"date": date(2026, 10, 1), "cost": 10}, {"date": "2026-10-05", "cost": 5.5},
            {"date": date(2026, 10, 9), "cost": 100}]
    assert P.wa_cost_for(rows, (date(2026, 10, 1), date(2026, 10, 5))) == 15.5


# ── target sheet ─────────────────────────────────────────────────────────────

def test_target_plan_chain():
    t = T.target_plan({"disb_amount": 3_000_000, "ats": 5000, "af_to_disb_pct": 25, "signup_to_af_pct": 20}, 30)
    assert t["disb_count"] == 600
    assert t["daily_disb"] == 20
    assert t["daily_disb_amount"] == 100_000
    assert t["daily_af"] == 80
    assert t["daily_signups"] == 400


def test_monthly_from_rules_and_daily_split(monkeypatch):
    rules = {"targets": {"2026-11": {"disb_amount": 300000, "ats": 10000, "af_to_disb_pct": 25,
                                     "signup_to_af_pct": 50, "coll_amount": 60000}}}
    m = T.monthly_from_rules(rules, "2026-11")
    assert m["disb_count"] == 30 and m["af"] == pytest.approx(120) and m["signups"] == pytest.approx(240)
    assert T.monthly_from_rules(rules, "2026-12") == {}
    monkeypatch.setattr(T.repo, "fetch_range", lambda d0, d1: [
        {"day": date(2026, 11, 2), "metric": "disb_amount", "value": 50000}])
    dt = T.daily_targets("2026-11", m)
    assert dt[date(2026, 11, 1)]["disb_amount"] == pytest.approx(10000) and not dt[date(2026, 11, 1)]["_uploaded"]
    assert dt[date(2026, 11, 2)]["disb_amount"] == 50000 and dt[date(2026, 11, 2)]["_uploaded"]
    assert dt[date(2026, 11, 2)]["coll_amount"] == pytest.approx(2000)


def test_upload_parses_csv_skips_bad_dates_and_blanks(monkeypatch):
    seen = {}

    def fake_upsert(rows, who, month, note):
        seen.update(rows=rows, who=who, month=month, note=note)
        return len(rows)
    monkeypatch.setattr(T.repo, "upsert", fake_upsert)
    csv = ("﻿Date , Signups,af,disb_count,disb_amount,coll_amount\n"
           "2026-11-12,9,3,1,20000,\n"
           "11/13/2026,10,,2,25000,7000\n"
           "not a date,1,1,1,1,1\n").encode()
    res = T.upload(csv, "ops")
    assert res == {"days": 2, "values": 8, "bad_dates": 1, "from": "12 Nov 2026", "to": "13 Nov 2026"}
    assert (date(2026, 11, 13), "coll_amount", 7000.0) in seen["rows"]
    assert seen["month"] == "2026-11" and seen["who"] == "ops" and seen["note"].startswith("1 rows")


def test_upload_rejects_missing_date_column():
    with pytest.raises(ValueError):
        T.upload(b"day,signups\n2026-11-01,3\n", None)


# ── forecast maths ───────────────────────────────────────────────────────────

def test_bincount_lag_keeps_only_0_to_mat():
    lag = F.bincount_lag({-1: 5, 0: 2, 3: 4, 14: 9, 70: 1}, mat=14, denom=10)
    assert len(lag) == 61
    assert lag[0] == 0.2 and lag[3] == 0.4 and lag[14] == 0 and sum(lag) == pytest.approx(0.6)


def test_convolve_matches_numpy_definition():
    leads, lag = [10.0, 20.0, 0.0], [0.5, 0.25] + [0.0] * 59
    assert F.convolve(leads, lag, 3) == [5.0, 12.5, 5.0]


def test_pipeline_rescales_by_remaining_probability():
    lag = [0.5, 0.25, 0.25] + [0.0] * 58
    cum = F.cumsum(lag)
    # 4 journeys aged 1 day: remaining mass 0.5 → expected 4·0.25/0.5 on each of the next two days
    assert F.pipeline({1: 4}, lag, cum, 3) == [2.0, 2.0, 0.0]
    # fully converted cohort (remaining ≤ 1e-9) contributes nothing
    assert F.pipeline({3: 7}, lag, cum, 3) == [0.0, 0.0, 0.0]
