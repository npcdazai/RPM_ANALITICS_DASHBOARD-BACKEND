"""Credit Score Distribution — thin HTTP shell.

See docs/architecture/three-layer-refactor.md §5.
"""
from fastapi import APIRouter

from app.services import credit as svc

router = APIRouter()


@router.get("/summary")
def credit_summary():
    """Aggregate summary endpoint for CreditScorePage.jsx."""
    return svc.summary()


@router.get("/scores")
def credit_scores():
    """All credit scores with bureau and month info."""
    return svc.scores()


@router.get("/bureau-distribution")
def bureau_distribution():
    """Count by bureau."""
    return svc.bureau_distribution()


@router.get("/verification-status")
def verification_status():
    """Count by verification status."""
    return svc.verification_status()


@router.get("/kpis")
def credit_kpis():
    """Pre-computed KPIs for the credit score page."""
    return svc.kpis()


@router.get("/score-buckets")
def score_buckets():
    """Score bucket distribution."""
    return svc.score_buckets()


@router.get("/monthly-trend")
def monthly_trend():
    """Monthly credit check volume and average score."""
    return svc.monthly_trend()


@router.get("/monthly-quality")
def monthly_quality():
    """Monthly good (>=700) vs below-700 score counts."""
    return svc.monthly_quality()


@router.get("/bureau-scores")
def bureau_score_stats():
    """Per-bureau score statistics for box-plot rendering."""
    return svc.bureau_scores()
