"""Credit Score Distribution — thin HTTP shell.

See docs/architecture/three-layer-refactor.md §5. Every route goes through the
shared Redis cache (`credit_*` keys); previously none did (/summary = 9 queries
per poll per tab).
"""
from fastapi import APIRouter

from app.core.cache import cached_endpoint
from app.services import credit as svc

router = APIRouter()


@router.get("/summary")
def credit_summary():
    """Aggregate summary endpoint for CreditScorePage.jsx."""
    # heavy: all-time bureau stats (percentiles over kyc_credit_scores), 5.5-6.8 s cold.
    return cached_endpoint("credit_summary", svc.summary, heavy=True)


@router.get("/scores")
def credit_scores():
    """All credit scores with bureau and month info.
    Unbounded raw array — not used by the UI; see the optimization report."""
    return cached_endpoint("credit_scores", svc.scores)


@router.get("/bureau-distribution")
def bureau_distribution():
    """Count by bureau."""
    return cached_endpoint("credit_bureau_distribution", svc.bureau_distribution)


@router.get("/verification-status")
def verification_status():
    """Count by verification status."""
    return cached_endpoint("credit_verification_status", svc.verification_status)


@router.get("/kpis")
def credit_kpis():
    """Pre-computed KPIs for the credit score page."""
    return cached_endpoint("credit_kpis", svc.kpis)


@router.get("/score-buckets")
def score_buckets():
    """Score bucket distribution."""
    return cached_endpoint("credit_score_buckets", svc.score_buckets)


@router.get("/monthly-trend")
def monthly_trend():
    """Monthly credit check volume and average score."""
    return cached_endpoint("credit_monthly_trend", svc.monthly_trend)


@router.get("/monthly-quality")
def monthly_quality():
    """Monthly good (>=700) vs below-700 score counts."""
    return cached_endpoint("credit_monthly_quality", svc.monthly_quality)


@router.get("/bureau-scores")
def bureau_score_stats():
    """Per-bureau score statistics for box-plot rendering."""
    return cached_endpoint("credit_bureau_scores", svc.bureau_scores)
