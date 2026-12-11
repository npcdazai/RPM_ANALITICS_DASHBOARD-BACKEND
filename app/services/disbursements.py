"""Disbursements — Python logic. See docs/architecture/three-layer-refactor.md §5.

`summary()` calls `kpis()` service-to-service (original fetch called the
route function `disbursement_kpis()` — POR §5 trap 2).

Two slightly different ticket-bucket shapes exist: /ticket-buckets returns
`cnt`, /summary embeds `count`. Repo keeps both aliases as separate SQL
constants to preserve response shapes.

Monthly derivation (deductions, avg_ticket) runs on a FRESH _serialize list
inside summary(); /monthly serves a separate repo call so no sharing.
"""
import datetime

from app.repositories import disbursements as repo
from app.utils.dates import parse_range
from app.utils.serializers import serialize_rows as _serialize


_BUCKET_ORDER_SUMMARY = ['<3K', '3-5K', '5-10K', '10-15K', '15-20K', '20-50K', '50K+']
_BUCKET_ORDER_API = ['<3K', '3-5K', '5-10K', '10-15K', '15-20K', '20-50K', '50K+']


def kpis() -> dict:
    """Backs /kpis; also called by summary()."""
    monthly_agg = repo.fetch_kpi_monthly_agg()
    pending = repo.fetch_kpi_pending()
    ready_rows = repo.fetch_kpi_ready_by_lender()
    pending_approval = repo.fetch_kpi_pending_approval()

    ready_by_lender = [
        {"lender_name": r["lender_name"], "cnt": r["cnt"], "amt": float(r["amt"])}
        for r in ready_rows
    ]
    ready_total_cnt = sum(r["cnt"] for r in ready_by_lender)
    ready_total_amt = sum(r["amt"] for r in ready_by_lender)

    total_disb = monthly_agg["cnt"]
    total_gross = float(monthly_agg["gross"])
    total_net = float(monthly_agg["net"])
    avg_ticket = total_gross / total_disb if total_disb > 0 else 0

    return {
        "total_disb": total_disb,
        "total_gross": total_gross,
        "total_net": total_net,
        "avg_ticket": round(avg_ticket),
        "pending_cnt": pending["cnt"],
        "pending_amt": float(pending["total"]),
        "ready_cnt": ready_total_cnt,
        "ready_amt": ready_total_amt,
        "ready_by_lender": ready_by_lender,
        "pending_approval_cnt": pending_approval["cnt"],
        "pending_approval_amt": float(pending_approval["total"]),
    }


def monthly() -> list[dict]:
    return _serialize(repo.fetch_monthly())


def daily() -> list[dict]:
    return _serialize(repo.fetch_daily())


def status_breakdown() -> list[dict]:
    return _serialize(repo.fetch_status())


def ticket_amounts() -> list[dict]:
    return _serialize(repo.fetch_ticket_amounts())


def ticket_buckets() -> list[dict]:
    """Ordered 7-bucket list, zeros filled, `cnt` alias (as /ticket-buckets)."""
    rows = repo.fetch_ticket_buckets()
    lookup = {r["bucket"]: r["cnt"] for r in rows}
    return [{"bucket": b, "cnt": lookup.get(b, 0)} for b in _BUCKET_ORDER_API]


def hourly() -> list[dict]:
    rows = repo.fetch_hourly()
    return [
        {
            "hour": int(r["hour"]),
            "today": r["today"],
            "yesterday": r["yesterday"],
            "today_amt": float(r["today_amt"]),
            "yesterday_amt": float(r["yesterday_amt"]),
        }
        for r in rows
    ]


def _in_range(day, d0, d1) -> bool:
    day = day if isinstance(day, datetime.date) else datetime.date.fromisoformat(str(day)[:10])
    return (d0 is None or day >= d0) and day <= d1


def summary(date_from: str | None = None, date_to: str | None = None) -> dict:
    """11-Dec-2026: optional IST range [date_from, date_to]. With a range the
    headline totals (count, gross, net, ATS) and daily rows cover it; lender
    buckets end on date_to plus a `range_*` bucket. Pending / ready /
    pending-approval stay point-in-time (now). Without a range: all history."""
    d0, d1 = parse_range(date_from, date_to)

    k = kpis()

    # Fresh _serialize list for in-place derivation; /monthly fetches its own.
    monthly_rows = _serialize(repo.fetch_monthly())
    for row in monthly_rows:
        row["deductions"] = (row.get("gross") or 0) - (row.get("net") or 0)
        row["avg_ticket"] = round(row["gross"] / row["cnt"]) if row["cnt"] > 0 else 0

    daily_rows = [r for r in repo.fetch_daily() if _in_range(r["day"], d0, d1)]
    if d0 is not None:
        ra = repo.fetch_range_agg(d0, d1)
        n, gross = int(ra["cnt"]), float(ra["gross"])
        k = {**k, "total_disb": n, "total_gross": gross, "total_net": float(ra["net"]),
             "avg_ticket": round(gross / n) if n else 0}
    status_rows = repo.fetch_status()

    bucket_rows = repo.fetch_ticket_buckets_count_alias()
    lookup = {r["bucket"]: int(r["count"]) for r in bucket_rows}
    ticket_buckets_summary = [
        {"bucket": b, "count": lookup.get(b, 0)} for b in _BUCKET_ORDER_SUMMARY
    ]

    lender_rows = repo.fetch_lender_rollup(d0=d0, d1=d1)

    return {
        "total_disbursed": k["total_disb"],
        "total_gross": k["total_gross"],
        "total_net": k["total_net"],
        "avg_ticket": k["avg_ticket"],
        "pending_cnt": k["pending_cnt"],
        "pending_amount": k["pending_amt"],
        "ready_cnt": k["ready_cnt"],
        "ready_amount": k["ready_amt"],
        "ready_by_lender": k["ready_by_lender"],
        "pending_approval_cnt": k["pending_approval_cnt"],
        "pending_approval_amount": k["pending_approval_amt"],
        "range": {"from": d0.isoformat() if d0 else None, "to": d1.isoformat()},
        "monthly": monthly_rows,
        "daily": _serialize(daily_rows),
        "status_distribution": _serialize(status_rows),
        "ticket_buckets": ticket_buckets_summary,
        "lenders": _serialize(lender_rows),
    }
