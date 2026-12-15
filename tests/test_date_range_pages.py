"""11-Dec-2026: Fees / Disbursements / Repayments take an IST date range, the
lender buckets end on the selected day and MTD is never clipped (no DB)."""
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

from app.repositories import _lender_buckets as LB
from app.repositories import disbursements as drepo, fees as frepo, repayments as rrepo
from app.services import disbursements as dsvc, fees as fsvc, repayments as rsvc
from app.utils import dates


def test_mtd_on_the_31st_keeps_the_1st():
    p = LB.bucket_params(None, date(2026, 10, 31))
    assert p["b_mtd"] == date(2026, 10, 1)
    assert p["b_last_30"] == date(2026, 10, 2)
    assert p["b_lo"] == date(2026, 10, 1)          # scan covers MTD, not only the 30-day window


def test_range_start_widens_scan():
    p = LB.bucket_params(date(2026, 6, 1), date(2026, 12, 10))
    assert p["b_lo"] == date(2026, 6, 1) and p["b_range"] == date(2026, 6, 1) and p["b_end"] == date(2026, 12, 10)


@pytest.mark.parametrize("mod,fn", [(frepo, "fetch_lender_fees"), (drepo, "fetch_lender_rollup"),
                                    (rrepo, "fetch_lender_rollup")])
def test_lender_sql_uses_bucket_window(monkeypatch, mod, fn):
    seen = {}
    monkeypatch.setattr(mod, "run_query", lambda sql, params=None: seen.update(sql=sql, params=params) or [])
    getattr(mod, fn)(d0=date(2026, 10, 1), d1=date(2026, 10, 31))
    sql = seen["sql"]
    assert "%(b_lo)s" in sql and "%(b_end)s" in sql and "range_cnt" in sql
    assert "last_30_str" not in sql
    assert seen["params"]["b_lo"] == date(2026, 10, 1)


def test_fees_lender_definition_matches_page(monkeypatch):
    seen = {}
    monkeypatch.setattr(frepo, "run_query", lambda sql, params=None: seen.setdefault("sql", sql) and [])
    frepo.fetch_lender_fees(d0=None, d1=date(2026, 12, 2))
    assert "payment_time" not in seen["sql"] and "is_simulation" in seen["sql"]


def test_disb_lender_no_transaction_id_filter(monkeypatch):
    seen = {}
    monkeypatch.setattr(drepo, "run_query", lambda sql, params=None: seen.setdefault("sql", sql) and [])
    drepo.fetch_lender_rollup(d0=None, d1=date(2026, 12, 2))
    assert "transaction_id" not in seen["sql"]
    assert "l.status IN ('active', 'closed', 'overdue')" in seen["sql"]


def test_repay_lender_uses_completed_at(monkeypatch):
    seen = {}
    monkeypatch.setattr(rrepo, "run_query", lambda sql, params=None: seen.setdefault("sql", sql) and [])
    rrepo.fetch_lender_rollup(d0=None, d1=date(2026, 12, 2))
    assert "p.completed_at" in seen["sql"] and "paid_at" not in seen["sql"]


def test_parse_range():
    assert dates.parse_range("2026-12-01", "2026-12-09") == (date(2026, 12, 1), date(2026, 12, 9))
    d0, d1 = dates.parse_range(None, None)
    assert d0 is None and d1 == dates.today_ist()
    with pytest.raises(HTTPException):
        dates.parse_range("2026-12-09", "2026-12-01")
    with pytest.raises(HTTPException):
        dates.parse_range("bad", None)


def test_today_ist_not_utc(monkeypatch):
    class FakeDT(datetime):
        @classmethod
        def now(cls, tz=None):        # 20:00 UTC on 30-Nov = 01:30 IST on 1-Dec
            return datetime(2026, 11, 30, 20, 0, tzinfo=timezone.utc).astimezone(tz)
    monkeypatch.setattr(dates, "datetime", FakeDT)
    assert dates.today_ist() == date(2026, 12, 1)


def test_fees_summary_range(monkeypatch):
    monkeypatch.setattr(frepo, "fetch_range_agg", lambda d0, d1: {"cnt": 10, "total": 990})
    monkeypatch.setattr(frepo, "fetch_journeys_started", lambda d0, d1: 100)
    monkeypatch.setattr(frepo, "fetch_monthly", lambda: [])
    monkeypatch.setattr(frepo, "fetch_daily_full", lambda: [
        {"day": date(2026, 11, 30), "cnt": 1, "total": 99}, {"day": date(2026, 12, 1), "cnt": 10, "total": 990}])
    got = {}
    monkeypatch.setattr(frepo, "fetch_lender_fees", lambda **k: got.update(k) or [])
    monkeypatch.setattr(fsvc, "kpis", lambda: pytest.fail("all-time kpis must not run for a range"))
    out = fsvc.summary("2026-12-01", "2026-12-01")
    assert out["total_fees_count"] == 10 and out["fee_rate"] == 10.0 and out["total_signups"] == 100
    assert [r["day"] for r in out["daily"]] == ["2026-12-01"]
    assert got == {"d0": date(2026, 12, 1), "d1": date(2026, 12, 1)}


def test_disb_summary_range(monkeypatch):
    monkeypatch.setattr(dsvc, "kpis", lambda *a, **k: {"signups": 1000, "signup_to_disb_pct": 99.9,
                                               "total_disb": 999, "total_gross": 1, "total_net": 1, "avg_ticket": 1,
                                               "pending_cnt": 0, "pending_amt": 0, "ready_cnt": 0, "ready_amt": 0,
                                               "ready_by_lender": [], "pending_approval_cnt": 0,
                                               "pending_approval_amt": 0})
    monkeypatch.setattr(drepo, "fetch_range_agg", lambda d0, d1, lender=None: {"cnt": 4, "gross": 20000, "net": 18000})
    for f in ("fetch_monthly", "fetch_daily", "fetch_status", "fetch_ticket_buckets_count_alias"):
        monkeypatch.setattr(drepo, f, lambda *a, **k: [])
    monkeypatch.setattr(drepo, "fetch_lender_rollup", lambda **k: [])
    out = dsvc.summary("2026-12-01", "2026-12-09")
    assert (out["total_disbursed"], out["total_gross"], out["avg_ticket"]) == (4, 20000.0, 5000)


def test_repay_summary_range(monkeypatch):
    monkeypatch.setattr(rrepo, "fetch_kpis", lambda: {"total_cnt": 999, "total_amt": 1, "pending_cnt": 2,
                                                      "pending_amt": 5, "today_cnt": 9, "today_amt": 9,
                                                      "yesterday_cnt": 9, "yesterday_amt": 9})
    monkeypatch.setattr(rrepo, "fetch_range_kpis", lambda d0, d1: {"total_cnt": 3, "total_amt": 300, "today_cnt": 1,
                                                                   "today_amt": 100, "yesterday_cnt": 2,
                                                                   "yesterday_amt": 200})
    monkeypatch.setattr(rrepo, "fetch_daily_range", lambda d0, d1: [])
    for f in ("fetch_monthly", "fetch_payment_methods", "fetch_ticket_buckets"):
        monkeypatch.setattr(rrepo, f, lambda: [])
    monkeypatch.setattr(rrepo, "fetch_lender_rollup", lambda **k: [])
    out = rsvc.summary("2026-12-01", "2026-12-09")
    assert (out["total_cnt"], out["today_cnt"], out["pending_cnt"], out["avg_ticket"]) == (3, 1, 2, 100)


def test_signups_mom_matched_days():
    from app.services import signups as ssvc
    rows = [{"day": date(2026, 11, d), "cnt": 10} for d in range(1, 31)] + \
           [{"day": date(2026, 12, d), "cnt": 12} for d in range(1, 12)]
    this, last, first = ssvc._matched_mom(rows, date(2026, 12, 11))
    assert (this, last, first) == (132, 110, date(2026, 11, 1))    # 11 days vs 11 days, not vs 300


def test_signups_mom_clamps_short_month():
    from app.services import signups as ssvc
    rows = [{"day": date(2026, 2, d), "cnt": 1} for d in range(1, 29)] + [{"day": date(2026, 3, 31), "cnt": 5}]
    this, last, _ = ssvc._matched_mom(rows, date(2026, 3, 31))
    assert (this, last) == (5, 28)


def test_signups_summary_range(monkeypatch):
    from app.repositories import signups as srepo
    from app.services import signups as ssvc
    monkeypatch.setattr(ssvc, "today_ist", lambda: date(2026, 12, 11))
    monkeypatch.setattr(srepo, "fetch_monthly", lambda: [{"month": "2026-11", "cnt": 300}, {"month": "2026-12", "cnt": 132}])
    asked = {}
    monkeypatch.setattr(srepo, "fetch_daily_since", lambda d0: asked.setdefault("d0", d0) and (
        [{"day": date(2026, 11, d), "cnt": 10} for d in range(1, 31)]
        + [{"day": date(2026, 12, d), "cnt": 12} for d in range(1, 12)]))
    monkeypatch.setattr(srepo, "fetch_sources_top10", lambda: [])
    out = ssvc.summary("2026-12-01", "2026-12-09")
    assert out["range_total"] == 108 and len(out["daily"]) == 9
    assert out["mom_growth"] == 20.0 and out["last_month"] == 300
    assert asked["d0"] == date(2026, 11, 1)


def test_kyc_summary_range(monkeypatch):
    from app.repositories import kyc as krepo
    from app.services import kyc as ksvc
    monkeypatch.setattr(ksvc, "kpis", lambda: {"total_users": 1, "total_kyc": 1, "kyc_rate": 100.0, "not_started": 0})
    monkeypatch.setattr(krepo, "fetch_range_totals", lambda d0, d1: (200, 50))
    rows = [{"month": "2026-11", "cnt": 10}, {"month": "2026-12", "cnt": 20}]
    monkeypatch.setattr(krepo, "fetch_monthly_kyc", lambda: rows)
    monkeypatch.setattr(krepo, "fetch_monthly_signups", lambda: rows)
    out = ksvc.summary("2026-12-01", "2026-12-09")
    assert (out["total_users"], out["total_kyc"], out["kyc_rate"]) == (200, 50, 25.0)
    assert [r["month"] for r in out["monthly_comparison"]] == ["2026-12"]
    assert ksvc.summary()["total_users"] == 1
