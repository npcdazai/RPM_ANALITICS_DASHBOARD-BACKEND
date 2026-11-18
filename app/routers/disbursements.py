"""Disbursement Analytics — thin HTTP shell.

See docs/architecture/three-layer-refactor.md §5.
"""
from fastapi import APIRouter

from app.core.cache import cached_endpoint
from app.services import disbursements as svc

router = APIRouter()


@router.get("/summary")
def disbursements_summary():
    return cached_endpoint("disbursements_summary", svc.summary)


@router.get("/hourly")
def hourly_disbursements():
    """Per-hour disbursements for today and yesterday.

    Mirrors /overview/hourly in shape so the chart on Disbursements can
    reuse the same rendering idiom. `created_at` on core_users is timestamptz
    and the pool runs in Asia/Kolkata, so CURRENT_DATE compares in IST — the
    same is true for `disbursed_at` here. Only completed rows contribute, so
    the Today total matches the "Today's Disbursements" KPI exactly.
    """
    return cached_endpoint("disbursements_hourly", svc.hourly)


@router.get("/kpis")
def disbursement_kpis():
    """Pre-computed KPIs for the disbursement page."""
    return svc.kpis()


@router.get("/monthly")
def monthly_disbursements():
    """Monthly disbursement count, gross, and net amounts (completed only)."""
    return svc.monthly()


@router.get("/daily")
def daily_disbursements():
    """Daily disbursement count and total amount (completed only)."""
    return svc.daily()


@router.get("/status")
def status_breakdown():
    """Disbursement count and amount by status."""
    return svc.status_breakdown()


@router.get("/ticket-amounts")
def ticket_amounts():
    """All completed disbursement amounts for histogram rendering."""
    return svc.ticket_amounts()


@router.get("/ticket-buckets")
def ticket_buckets():
    """Ticket size buckets for completed disbursements."""
    return svc.ticket_buckets()
