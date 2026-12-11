"""Repayments — Python logic. See docs/architecture/three-layer-refactor.md §5.

Single page, single orchestrator (`summary`). `datetime.date.today()` and
`serialize_rows` live here; repo stays pure.
"""
from app.repositories import repayments as repo
from app.utils.dates import parse_range
from app.utils.serializers import serialize_rows as _serialize


_BUCKET_ORDER = ['<2K', '2-5K', '5-10K', '10-20K', '20-50K', '50K+']


def summary(date_from: str | None = None, date_to: str | None = None) -> dict:
    """11-Dec-2026: optional IST range [date_from, date_to]. With a range the
    totals, ATS and daily rows cover it and "today" / "yesterday" are the
    selected end day and the day before; lender buckets end on date_to plus
    a `range_*` bucket. Pending stays point-in-time. Without a range: all
    history, today = today in IST."""
    d0, d1 = parse_range(date_from, date_to)

    kpis = repo.fetch_kpis()
    if d0 is not None:
        kpis = {**kpis, **repo.fetch_range_kpis(d0, d1)}
        daily_rows = repo.fetch_daily_range(d0, d1)
    else:
        daily_rows = repo.fetch_daily_90d()
    monthly_rows = repo.fetch_monthly()
    method_rows = repo.fetch_payment_methods()
    bucket_rows = repo.fetch_ticket_buckets()
    lender_rows = repo.fetch_lender_rollup(d0=d0, d1=d1)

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
        "range":           {"from": d0.isoformat() if d0 else None, "to": d1.isoformat()},
        "monthly":         _serialize(monthly_rows),
        "daily":           _serialize(daily_rows),
        "payment_methods": _serialize(method_rows),
        "ticket_buckets":  [{"bucket": b, "cnt": lookup.get(b, 0)} for b in _BUCKET_ORDER],
        "lenders":         _serialize(lender_rows),
    }
