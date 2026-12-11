"""Fees — Python logic. See docs/architecture/three-layer-refactor.md §5.

Scope boundary (hard):
  * All SQL is in app/repositories/fees.py.
  * `datetime.date.today()` and `serialize_rows` live here.
  * `summary()` calls `kpis()` **service-to-service** — the original router
    had `_fees_summary_fetch` calling the sibling route function `fee_kpis()`
    (fees.py:27). POR §5 trap 2: that becomes a service import, never a
    router import, so this module composes itself without the HTTP layer.
"""
import datetime

from app.repositories import fees as repo
from app.utils.dates import parse_range
from app.utils.serializers import serialize_rows as _serialize


def kpis() -> dict:
    """Backs /kpis and is also called by summary()."""
    total_signups = repo.fetch_total_signups()
    agg = repo.fetch_fees_agg()
    total_fees_count = agg["cnt"]
    total_fees_amt = float(agg["total"])
    avg_fee = total_fees_amt / total_fees_count if total_fees_count > 0 else 0
    fee_rate = total_fees_count / total_signups * 100 if total_signups > 0 else 0

    return {
        "total_fees_count": total_fees_count,
        "total_fees_amt": total_fees_amt,
        "avg_fee": round(avg_fee, 2),
        "fee_rate": round(fee_rate, 1),
        "total_signups": total_signups,
    }


def monthly() -> list[dict]:
    """Backs /monthly."""
    return _serialize(repo.fetch_monthly())


def daily() -> list[dict]:
    """Backs /daily — no avg_amount column (shape preserved from original)."""
    return _serialize(repo.fetch_daily_simple())


def detail() -> list[dict]:
    """Backs /detail — fee_date/fee_count/fee_amount aliases, DESC order."""
    return _serialize(repo.fetch_detail())


def _in_range(day, d0, d1) -> bool:
    day = day if isinstance(day, datetime.date) else datetime.date.fromisoformat(str(day)[:10])
    return (d0 is None or day >= d0) and day <= d1


def summary(date_from: str | None = None, date_to: str | None = None) -> dict:
    """Backs /summary. Calls kpis() service-to-service (not the route fn).

    11-Dec-2026: optional IST range [date_from, date_to]. With a range the
    headline totals, fee rate and daily rows cover that range; the lender
    buckets (today / yesterday / 7d / 30d / MTD) end on date_to and a
    `range_*` bucket covers the whole range. Without one: all history, as of
    today (IST)."""
    d0, d1 = parse_range(date_from, date_to)

    if d0 is None:
        k = kpis()
    else:
        agg = repo.fetch_range_agg(d0, d1)
        cnt, amt = int(agg["cnt"]), float(agg["total"])
        signups = repo.fetch_journeys_started(d0, d1)
        k = {"total_fees_count": cnt, "total_fees_amt": amt,
             "avg_fee": round(amt / cnt, 2) if cnt else 0,
             "fee_rate": round(cnt / signups * 100, 1) if signups else 0,
             "total_signups": signups}

    monthly_rows = repo.fetch_monthly()
    daily_rows = [r for r in repo.fetch_daily_full() if _in_range(r["day"], d0, d1)]
    lender_fee_rows = repo.fetch_lender_fees(d0=d0, d1=d1)

    return {
        "total_fees_count": k["total_fees_count"],
        "total_fees_amount": k["total_fees_amt"],
        "avg_fee": k["avg_fee"],
        "fee_rate": k["fee_rate"],
        "total_signups": k["total_signups"],
        "range": {"from": d0.isoformat() if d0 else None, "to": d1.isoformat()},
        "monthly": _serialize(monthly_rows),
        "daily": _serialize(daily_rows),
        "lenders": _serialize(lender_fee_rows),
    }
