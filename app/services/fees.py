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


def summary() -> dict:
    """Backs /summary. Calls kpis() service-to-service (not the route fn)."""
    today = datetime.date.today()

    # Boundary dates normalized for IST query evaluation. Derived here so
    # the repository stays pure (POR §5: SQL only).
    today_str = str(today)
    yesterday_str = str(today - datetime.timedelta(days=1))
    last_7_str = str(today - datetime.timedelta(days=6))
    last_30_str = str(today - datetime.timedelta(days=29))
    mtd_str = str(today.replace(day=1))

    k = kpis()

    monthly_rows = repo.fetch_monthly()
    daily_rows = repo.fetch_daily_full()
    lender_fee_rows = repo.fetch_lender_fees(
        today_str=today_str,
        yesterday_str=yesterday_str,
        last_7_str=last_7_str,
        last_30_str=last_30_str,
        mtd_str=mtd_str,
    )

    return {
        "total_fees_count": k["total_fees_count"],
        "total_fees_amount": k["total_fees_amt"],
        "avg_fee": k["avg_fee"],
        "fee_rate": k["fee_rate"],
        "total_signups": k["total_signups"],
        "monthly": _serialize(monthly_rows),
        "daily": _serialize(daily_rows),
        "lenders": _serialize(lender_fee_rows),
    }
