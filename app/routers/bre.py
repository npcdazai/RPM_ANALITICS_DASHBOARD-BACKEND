"""BRE Performance — thin HTTP shell. See docs/architecture/three-layer-refactor.md §5.

Every route goes through the shared Redis cache (`bre_*` keys). Before, none
did: /summary alone ran ~13 queries on every 30 s poll of every open tab.
"""
from fastapi import APIRouter

from app.core.cache import cached_endpoint
from app.services import bre as svc

router = APIRouter()


@router.get("/summary")
def bre_summary():
    """Aggregate summary endpoint for BrePage.jsx."""
    return cached_endpoint("bre_summary", svc.summary)


@router.get("/kpis")
def bre_kpis():
    """Pre-computed KPIs for BRE performance page."""
    return cached_endpoint("bre_kpis", svc.kpis)


@router.get("/decision-status")
def decision_status():
    """Count by decision status."""
    return cached_endpoint("bre_decision_status", svc.decision_status)


@router.get("/rejection-reasons")
def rejection_reasons():
    """Top 10 rejection reasons."""
    return cached_endpoint("bre_rejection_reasons", svc.rejection_reasons)


@router.get("/limit-distribution")
def limit_distribution():
    """Assigned limit values for histogram (approved evaluations).
    Unbounded raw array — not used by the UI; see the optimization report."""
    return cached_endpoint("bre_limit_distribution", svc.limit_distribution)


@router.get("/processing-time")
def processing_time_distribution():
    """Processing time values for histogram.
    Unbounded raw array — not used by the UI; see the optimization report."""
    return cached_endpoint("bre_processing_time", svc.processing_time_distribution)


@router.get("/rules-summary")
def rules_summary():
    """Average rules passed, failed, red flags by decision status."""
    return cached_endpoint("bre_rules_summary", svc.rules_summary)


@router.get("/red-flags-distribution")
def red_flags_distribution():
    """Distribution of red_flags_count values."""
    return cached_endpoint("bre_red_flags_distribution", svc.red_flags_distribution)


@router.get("/product-distribution")
def product_distribution():
    """Top 8 products used in BRE evaluations."""
    return cached_endpoint("bre_product_distribution", svc.product_distribution)


@router.get("/lender-distribution")
def lender_distribution():
    """Top 8 lenders used in BRE evaluations."""
    return cached_endpoint("bre_lender_distribution", svc.lender_distribution)


@router.get("/monthly-trend")
def monthly_trend():
    """Monthly BRE evaluations with approval/rejection counts."""
    return cached_endpoint("bre_monthly_trend", svc.monthly_trend)


@router.get("/processing-time-trend")
def processing_time_trend():
    """Monthly average BRE processing time."""
    return cached_endpoint("bre_processing_time_trend", svc.processing_time_trend)
