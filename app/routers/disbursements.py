"""Disbursement Analytics — thin HTTP shell.

See docs/architecture/three-layer-refactor.md §5.
"""
from fastapi import APIRouter, Query

from app.core.cache import cached_endpoint
from app.services import disbursements as svc

router = APIRouter()


@router.get("/summary")
def disbursements_summary(date_from: str | None = Query(None), date_to: str | None = Query(None),
                          lender: str | None = Query(None)):
    """Optional IST range (inclusive, YYYY-MM-DD): totals, daily rows and the
    lender `range_*` bucket follow it; lender buckets end on date_to."""
    svc.parse_range(date_from, date_to)   # 400 before caching a bad key
    return cached_endpoint(f"disbursements_summary:{date_from}:{date_to}:{lender}",
                           lambda: svc.summary(date_from, date_to, lender))


@router.get("/hourly")
def hourly_disbursements(lender: str | None = Query(None)):
    """Per-hour disbursements for today and yesterday.

    Mirrors /overview/hourly in shape so the chart on Disbursements can
    reuse the same rendering idiom. `created_at` on core_users is timestamptz
    and the pool runs in Asia/Kolkata, so CURRENT_DATE compares in IST — the
    same is true for `disbursed_at` here. Only completed rows contribute, so
    the Today total matches the "Today's Disbursements" KPI exactly.
    """
    return cached_endpoint(f"disbursements_hourly:{lender}", lambda: svc.hourly(lender))


@router.get("/kpis")
def disbursement_kpis(lender: str | None = Query(None)):
    """Pre-computed KPIs for the disbursement page."""
    return svc.kpis(lender)


@router.get("/monthly")
def monthly_disbursements(lender: str | None = Query(None)):
    """Monthly disbursement count, gross, and net amounts (completed only)."""
    return svc.monthly(lender)


@router.get("/daily")
def daily_disbursements(lender: str | None = Query(None)):
    """Daily disbursement count and total amount (completed only)."""
    return svc.daily(lender)


@router.get("/status")
def status_breakdown():
    """Disbursement count and amount by status."""
    return svc.status_breakdown()


@router.get("/status-range")
def status_breakdown_range(date_from: str | None = Query(None), date_to: str | None = Query(None),
                           lender: str | None = Query(None)):
    """Status breakdown over an optional IST range, with application AND
    distinct-customer counts per status.

    15-Dec-2026. /status is unchanged (all history, rows only); this is the
    filtered view. `counted` reconciles with /summary's range total_disbursed.
    Rows with no disbursed_at (today: every pending row) come back under
    `backlog` as point-in-time counts, not range-filtered.
    """
    svc.parse_range(date_from, date_to)   # 400 before caching a bad key
    return cached_endpoint(f"disbursements_status_range:{date_from}:{date_to}:{lender}",
                           lambda: svc.status_breakdown_range(date_from, date_to, lender))


@router.get("/ticket-amounts")
def ticket_amounts(lender: str | None = Query(None)):
    """All completed disbursement amounts for histogram rendering."""
    return svc.ticket_amounts(lender)


@router.get("/ticket-buckets")
def ticket_buckets(lender: str | None = Query(None)):
    """Ticket size buckets for completed disbursements."""
    return svc.ticket_buckets(lender)
