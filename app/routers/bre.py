"""BRE Performance — thin HTTP shell. See docs/architecture/three-layer-refactor.md §5."""
from fastapi import APIRouter

from app.services import bre as svc

router = APIRouter()


@router.get("/summary")
def bre_summary():
    """Aggregate summary endpoint for BrePage.jsx."""
    return svc.summary()


@router.get("/kpis")
def bre_kpis():
    """Pre-computed KPIs for BRE performance page."""
    return svc.kpis()


@router.get("/decision-status")
def decision_status():
    """Count by decision status."""
    return svc.decision_status()


@router.get("/rejection-reasons")
def rejection_reasons():
    """Top 10 rejection reasons."""
    return svc.rejection_reasons()


@router.get("/limit-distribution")
def limit_distribution():
    """Assigned limit values for histogram (approved evaluations)."""
    return svc.limit_distribution()


@router.get("/processing-time")
def processing_time_distribution():
    """Processing time values for histogram."""
    return svc.processing_time_distribution()


@router.get("/rules-summary")
def rules_summary():
    """Average rules passed, failed, red flags by decision status."""
    return svc.rules_summary()


@router.get("/red-flags-distribution")
def red_flags_distribution():
    """Distribution of red_flags_count values."""
    return svc.red_flags_distribution()


@router.get("/product-distribution")
def product_distribution():
    """Top 8 products used in BRE evaluations."""
    return svc.product_distribution()


@router.get("/lender-distribution")
def lender_distribution():
    """Top 8 lenders used in BRE evaluations."""
    return svc.lender_distribution()


@router.get("/monthly-trend")
def monthly_trend():
    """Monthly BRE evaluations with approval/rejection counts."""
    return svc.monthly_trend()


@router.get("/processing-time-trend")
def processing_time_trend():
    """Monthly average BRE processing time."""
    return svc.processing_time_trend()
