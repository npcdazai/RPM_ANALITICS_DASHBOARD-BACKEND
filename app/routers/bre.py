"""BRE Performance — thin HTTP shell. See docs/architecture/three-layer-refactor.md §5.

Every route goes through the shared Redis cache (`bre_*` keys). Before, none
did: /summary alone ran ~13 queries on every 30 s poll of every open tab.
"""
from fastapi import APIRouter, Query

from app.core.cache import cached_endpoint
from app.services import bre as svc
from app.utils.dates import parse_range

router = APIRouter()
_F = Query(None, description="IST day YYYY-MM-DD, inclusive (BRE evaluation date)")


def _ranged(key, fn, date_from, date_to, **kw):
    """N12 (11-Dec-2026): optional IST range on the BRE evaluation date; none = all history."""
    if not (date_from or date_to):
        return cached_endpoint(key, fn, **kw)
    d0, d1 = parse_range(date_from, date_to)
    return cached_endpoint(f"{key}:{d0}:{d1}", lambda: fn(d0, d1))


@router.get("/summary")
def bre_summary(date_from: str | None = _F, date_to: str | None = _F):
    """Aggregate summary endpoint for BrePage.jsx."""
    return _ranged("bre_summary", svc.summary, date_from, date_to)


@router.get("/kpis")
def bre_kpis(date_from: str | None = _F, date_to: str | None = _F):
    """Pre-computed KPIs for BRE performance page."""
    return _ranged("bre_kpis", svc.kpis, date_from, date_to)


@router.get("/decision-status")
def decision_status(date_from: str | None = _F, date_to: str | None = _F):
    """Count by decision status."""
    return _ranged("bre_decision_status", svc.decision_status, date_from, date_to)


@router.get("/rejection-reasons")
def rejection_reasons(date_from: str | None = _F, date_to: str | None = _F):
    """Top 10 rejection reasons."""
    return _ranged("bre_rejection_reasons", svc.rejection_reasons, date_from, date_to)


@router.get("/limit-distribution")
def limit_distribution(date_from: str | None = _F, date_to: str | None = _F):
    """Assigned limit values for histogram (approved evaluations).
    Unbounded raw array — not used by the UI; see the optimization report."""
    return _ranged("bre_limit_distribution", svc.limit_distribution, date_from, date_to)


@router.get("/processing-time")
def processing_time_distribution(date_from: str | None = _F, date_to: str | None = _F):
    """Processing time values for histogram.
    Unbounded raw array — not used by the UI; see the optimization report."""
    return _ranged("bre_processing_time", svc.processing_time_distribution, date_from, date_to)


@router.get("/rules-summary")
def rules_summary(date_from: str | None = _F, date_to: str | None = _F):
    """Average rules passed, failed, red flags by decision status."""
    return _ranged("bre_rules_summary", svc.rules_summary, date_from, date_to)


@router.get("/red-flags-distribution")
def red_flags_distribution(date_from: str | None = _F, date_to: str | None = _F):
    """Distribution of red_flags_count values."""
    return _ranged("bre_red_flags_distribution", svc.red_flags_distribution, date_from, date_to)


@router.get("/product-distribution")
def product_distribution(date_from: str | None = _F, date_to: str | None = _F):
    """Top 8 products used in BRE evaluations."""
    return _ranged("bre_product_distribution", svc.product_distribution, date_from, date_to)


@router.get("/lender-distribution")
def lender_distribution(date_from: str | None = _F, date_to: str | None = _F):
    """Top 8 lenders used in BRE evaluations."""
    return _ranged("bre_lender_distribution", svc.lender_distribution, date_from, date_to)


@router.get("/monthly-trend")
def monthly_trend(date_from: str | None = _F, date_to: str | None = _F):
    """Monthly BRE evaluations with approval/rejection counts."""
    return _ranged("bre_monthly_trend", svc.monthly_trend, date_from, date_to)


@router.get("/processing-time-trend")
def processing_time_trend(date_from: str | None = _F, date_to: str | None = _F):
    """Monthly average BRE processing time."""
    return _ranged("bre_processing_time_trend", svc.processing_time_trend, date_from, date_to)
