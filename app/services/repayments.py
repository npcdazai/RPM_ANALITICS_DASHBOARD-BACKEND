"""Repayments — Python logic. See docs/architecture/three-layer-refactor.md §5.

Single page, single orchestrator (`summary`). `datetime.date.today()` and
`serialize_rows` live here; repo stays pure.
"""
import datetime

from app.repositories import repayments as repo
from app.utils.serializers import serialize_rows as _serialize


_BUCKET_ORDER = ['<2K', '2-5K', '5-10K', '10-20K', '20-50K', '50K+']


def summary() -> dict:
    today = datetime.date.today()

    # Boundary strings for IST date comparison. Derived here so the repo
    # stays free of datetime.*.
    today_str = str(today)
    yesterday_str = str(today - datetime.timedelta(days=1))
    last_7_str = str(today - datetime.timedelta(days=6))
    last_30_str = str(today - datetime.timedelta(days=29))
    mtd_str = str(today.replace(day=1))

    kpis = repo.fetch_kpis()
    monthly_rows = repo.fetch_monthly()
    daily_rows = repo.fetch_daily_90d()
    method_rows = repo.fetch_payment_methods()
    bucket_rows = repo.fetch_ticket_buckets()
    lender_rows = repo.fetch_lender_rollup(
        today_str=today_str,
        yesterday_str=yesterday_str,
        last_7_str=last_7_str,
        last_30_str=last_30_str,
        mtd_str=mtd_str,
    )

    lookup = {r["bucket"]: int(r["cnt"]) for r in bucket_rows}
    total_cnt = kpis["total_cnt"]
    total_amt = float(kpis["total_amt"])

    return {
        "today_cnt":       kpis["today_cnt"],
        "today_amt":       float(kpis["today_amt"]),
        "yesterday_cnt":   kpis["yesterday_cnt"],
        "yesterday_amt":   float(kpis["yesterday_amt"]),
        "total_cnt":       total_cnt,
        "total_amt":       total_amt,
        "pending_cnt":     kpis["pending_cnt"],
        "pending_amt":     float(kpis["pending_amt"]),
        "avg_ticket":      round(total_amt / total_cnt) if total_cnt > 0 else 0,
        "monthly":         _serialize(monthly_rows),
        "daily":           _serialize(daily_rows),
        "payment_methods": _serialize(method_rows),
        "ticket_buckets":  [{"bucket": b, "cnt": lookup.get(b, 0)} for b in _BUCKET_ORDER],
        "lenders":         _serialize(lender_rows),
    }
