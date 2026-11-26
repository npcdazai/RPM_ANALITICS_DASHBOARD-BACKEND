"""Unit tests for the period / target / forecast intel pages (no DB).

Cross-checked against the portal's pandas behaviour: pd.DateOffset month
clamping, Period('Q-MAR') financial-year quarters, metrics._delta, the
target-sheet chain, and the forecast's bincount / convolution / pipeline maths.
"""
from datetime import date

import pytest
from fastapi import HTTPException

from app.services import intel_forecast as F
from app.services import intel_period as P
from app.services import intel_target as T


# ── data-anchored "now" (portal now = d["built_at"]) ─────────────────────────

def test_data_now_uses_rollup_build_time_not_wall_clock(monkeypatch):
    from datetime import datetime, timezone
    built = datetime(2026, 11, 25, 12, 32, tzinfo=timezone.utc)          # 25 Nov 18:02 IST
    monkeypatch.setattr(P, "run_query", lambda sql, *a: [{"last_success_at": built}])
    monkeypatch.setattr(P, "now_ist", lambda: datetime(2026, 11, 26, 17, 48, tzinfo=P.IST))
    got = P.data_now()
    assert got.date() == date(2026, 11, 25) and (got.hour, got.minute) == (18, 2)


def test_data_now_falls_back_to_request_time(monkeypatch):
    from datetime import datetime
    wall = datetime(2026, 11, 26, 17, 48, tzinfo=P.IST)
    monkeypatch.setattr(P, "now_ist", lambda: wall)
    monkeypatch.setattr(P, "run_query", lambda sql, *a: [])
    assert P.data_now() == wall

    def boom(*a):
        raise RuntimeError("no table")
    monkeypatch.setattr(P, "run_query", boom)
    assert P.data_now() == wall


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


def test_upload_header_only_is_no_valid_dates_like_the_portal():
    # portal: a 'date' column with no rows passes the column check and fails on dates
    with pytest.raises(ValueError, match="no valid dates found"):
        T.upload("﻿date,signups,af,disb_count,disb_amount,coll_amount\n".encode(), None)
    with pytest.raises(ValueError, match="first column must be 'date'"):
        T.upload(b"", None)


# ── target page (Target vs Actual) ───────────────────────────────────────────

def test_counts_sql_uses_one_range_scan_per_event_column(monkeypatch):
    seen = {}

    def fake_query(sql, params=None):
        seen["sql"], seen["params"] = sql, params
        return [{"k": "s", "d": date(2026, 11, 1), "n": 5, "amt": 0},
                {"k": "a", "d": date(2026, 11, 1), "n": 2, "amt": 0},
                {"k": "d", "d": date(2026, 11, 1), "n": 1, "amt": 5000}]
    monkeypatch.setattr(T, "run_query", fake_query)
    out = T._counts({"channel": "Meta", "dim": "channel"}, date(2026, 11, 1), date(2026, 11, 3))
    assert out == {date(2026, 11, 1): {"s": 5, "a": 2, "d": 1, "amt": 5000.0}}
    sql = " ".join(seen["sql"].split())
    assert "WITH x" not in sql                          # no materialised full copy of the facts
    assert sql.count("FROM analytics.journey_facts f") == 3
    assert "f.af_paid AND" in sql and "f.disbursed AND" in sql
    assert seen["params"]["d0"] == "2026-11-01" and "Meta" in seen["params"].values()


def _fake_page_env(monkeypatch, rules, uploads=(), now=(2026, 11, 3, 15, 0)):
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    ist = timezone(timedelta(hours=5, minutes=30))
    monkeypatch.setattr(T, "R", SimpleNamespace(current=lambda: rules))
    monkeypatch.setattr(T, "now_ist", lambda: datetime(*now, tzinfo=ist))
    monkeypatch.setattr(T, "_as_of", lambda: datetime(*now, tzinfo=ist))
    monkeypatch.setattr(T.repo, "fetch_range", lambda d0, d1: list(uploads))
    # Nov 1: 100 signups, 30 AF, 10 disbursals ₹50,000; Nov 2: 50 / 10 / 4 ₹16,000; Nov 3 (today): 7 / 1 / 1 ₹6,000
    C = {date(2026, 11, 1): {"s": 100, "a": 30, "d": 10, "amt": 50000.0},
         date(2026, 11, 2): {"s": 50, "a": 10, "d": 4, "amt": 16000.0},
         date(2026, 11, 3): {"s": 7, "a": 1, "d": 1, "amt": 6000.0}}
    monkeypatch.setattr(T, "_counts", lambda f, lo, hi: C)
    monkeypatch.setattr(T, "_mtd_groups", lambda f, key, s, l: [{"k": "FINTREE X", "disb": 15, "amt": 72000, "ats": 4800}])
    monkeypatch.setattr(T, "_af_by_lender", lambda f, s, l: {"FINTREE X": 41})


_NOV = {"targets": {"2026-11": {"disb_amount": 600000.0, "ats": 5000.0, "af_to_disb_pct": 40.0, "signup_to_af_pct": 25.0}}}


def test_page_target_monthly_split(monkeypatch):
    _fake_page_env(monkeypatch, _NOV)
    out = T.page({"month": "2026-11", "dim": "channel", "dim_label": "Channel"})
    assert out["has_target"] and out["plan"]["daily_disb_amount"] == 20000 and out["plan"]["daily_disb"] == 4
    k = {x["label"]: x["value"] for x in out["kpis"]}
    assert k["MTD disbursed"] == 72000 and k["MTD disbursals"] == 15 and k["ATS MTD"] == 4800
    assert k["vs pace to date"] == 165.0                 # 2 full days: 66,000 vs 40,000
    assert k["Needed per remaining day"] == pytest.approx(534000 / 28)   # unrounded, like the portal's kpi()
    days = next(s for s in out["sections"] if s["title"] == "Daily — target vs actual")
    assert [d["status"] for d in days["rows"][:4]] == ["met", "short", "running", "upcoming"]
    assert "src" not in days["rows"][0] and all(c[0] != "src" for c in days["columns"])
    assert days["columns"][0] == ["date", "Day", "text"]               # portal column spec shape
    assert set(out["kpis"][0]) == {"label", "value", "fmt", "note"}    # portal kpi() keys
    ov = {x["metric"]: x for x in out["sections"][0]["rows"]}
    # last 3 complete days before today = 31 Oct, 1 & 2 Nov (31 Oct has no events)
    assert ov["AF → disbursal ratio % (last 3 days)"]["actual"] == 35.0
    assert ov["AF → disbursal ratio % (last 3 days)"]["gap_pp"] == -5.0
    assert [n["item"] for n in out["needs"]] == ["Monthly collection target"]


def test_page_target_uploaded_day_overrides_daily_table_not_chart(monkeypatch):
    up = [{"day": date(2026, 11, 2), "metric": "disb_amount", "value": 15000.0}]
    _fake_page_env(monkeypatch, _NOV, up)
    out = T.page({"month": "2026-11", "dim": "channel", "dim_label": "Channel"})
    days = next(s for s in out["sections"] if s["title"] == "Daily — target vs actual")["rows"]
    assert days[1]["t_amt"] == 15000 and days[1]["src"] == "uploaded" and days[1]["status"] == "met"
    assert days[0]["src"] == "monthly ÷ days" and days[1]["t_cum_amt"] == 35000
    chart = next(s for s in out["sections"] if s["type"] == "lines")["rows"]
    assert chart[1]["target"] == 0.4                     # chart keeps the monthly split (portal order)


def test_page_without_target_asks_for_one(monkeypatch):
    _fake_page_env(monkeypatch, {"targets": {}})
    out = T.page({"month": "2026-11", "dim": "channel", "dim_label": "Channel"})
    assert out["has_target"] is False and out["kpis"] == [] and out["needs"][0]["item"] == "Monthly target"


def test_target_inputs_payload_matches_portal_save(monkeypatch):
    from app.routers import intel_period as RT
    from app.services import _intel_rules as Rules
    seen = {}

    def fake_update(patch, who=None, note=None):
        seen["patch"] = patch
        clean = Rules.validate({"targets": patch["targets"]})    # the real validation
        return clean
    monkeypatch.setattr(RT.R, "update", fake_update)
    monkeypatch.setattr(RT.R, "version", lambda: 7)
    monkeypatch.setattr(RT.audit, "write", lambda *a, **k: None)
    who = type("P", (), {"username": "ops"})()
    full = {"month": "2026-11", "disb_amount": 600000, "ats": 5000, "af_to_disb_pct": 40, "signup_to_af_pct": 25}
    res = RT.target_inputs(None, dict(full), who)
    assert res["target"] == {"disb_amount": 600000.0, "ats": 5000.0, "af_to_disb_pct": 40.0, "signup_to_af_pct": 25.0}
    assert seen["patch"]["targets"]["2026-11"]["coll_amount"] == 0          # blank collection → removed
    # a blank input is sent as 0 (portal `+''`) → refused, never saved as a partial target
    with pytest.raises(HTTPException) as e:
        RT.target_inputs(None, {**full, "ats": ""}, who)
    assert e.value.status_code == 400 and "positive" in e.value.detail


def test_target_month_default_is_ist(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from app.routers import intel_period as RT
    monkeypatch.setattr(RT, "now_ist", lambda: datetime(2026, 12, 1, 2, 0, tzinfo=timezone(timedelta(hours=5, minutes=30))))
    assert RT._month_or_400(None) == "2026-12"
    assert RT._month_or_400("2026-11-15") == "2026-11"
    with pytest.raises(HTTPException) as e:
        RT._month_or_400("2026-13")
    assert e.value.status_code == 400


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


# ── default target (month without a saved target) ───────────────────────────

_T = {"disb_amount": 600000.0, "ats": 5000.0, "af_to_disb_pct": 40.0, "signup_to_af_pct": 25.0}


def test_effective_target_rules():
    rules = {"targets": {"2026-09": dict(_T, ats=4000.0), "2026-10": _T,
                         "2026-12": dict(_T, disb_amount=900000.0), "2026-11": {"coll_amount": 70000.0}}}
    t, src = T.effective_target(rules, "2026-10")
    assert src is None and t == _T                                   # saved target always wins
    t, src = T.effective_target(rules, "2026-11")
    assert src == "2026-10" and t["ats"] == 5000.0 and t["coll_amount"] == 70000.0   # latest earlier + own coll
    t, src = T.effective_target(rules, "2026-08")
    assert src == "2026-09"                                          # nothing earlier → nearest later
    assert T.effective_target({"targets": {}}, "2026-11") == (None, None)
    assert T.effective_target({"targets": {"2026-11": {"coll_amount": 5.0}}}, "2026-11") == (None, None)


def test_page_shows_default_target_for_unsaved_month(monkeypatch):
    _fake_page_env(monkeypatch, {"targets": {"2026-10": _T}})
    out = T.page({"month": "2026-11", "dim": "channel", "dim_label": "Channel"})
    assert out["has_target"] and out["target_default"] == {"from": "2026-10", "label": "October 2026"}
    assert out["target_inputs"] == _T and out["plan"]["daily_disb_amount"] == 20000      # November: 30 days
    assert "default: October 2026's target" in out["sections"][0]["title"]
    assert out["needs"][0]["item"] == "November 2026 target"
    saved = T.page({"month": "2026-10", "dim": "channel", "dim_label": "Channel"})
    assert saved["target_default"] is None
