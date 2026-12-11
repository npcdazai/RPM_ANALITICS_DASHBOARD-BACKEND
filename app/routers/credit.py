"""Credit Score Distribution — thin HTTP shell.

See docs/architecture/three-layer-refactor.md §5. Every route goes through the
shared Redis cache (`credit_*` keys); previously none did (/summary = 9 queries
per poll per tab).
"""
from fastapi import APIRouter, Query

from app.core.cache import cached_endpoint
from app.services import credit as svc
from app.utils.dates import parse_range

router = APIRouter()
_F = Query(None, description="IST day YYYY-MM-DD, inclusive (bureau pull date)")


def _ranged(key, fn, date_from, date_to, **kw):
    """N12 (11-Dec-2026): optional IST range on the bureau pull date; none = all history."""
    if not (date_from or date_to):
        return cached_endpoint(key, fn, **kw)
    d0, d1 = parse_range(date_from, date_to)
    return cached_endpoint(f"{key}:{d0}:{d1}", lambda: fn(d0, d1))


@router.get("/summary")
def credit_summary(date_from: str | None = _F, date_to: str | None = _F):
    """Aggregate summary endpoint for CreditScorePage.jsx."""
    # heavy: all-time bureau stats (percentiles over kyc_credit_scores), 5.5-6.8 s cold.
    return _ranged("credit_summary", svc.summary, date_from, date_to, heavy=True)


@router.get("/scores")
def credit_scores(date_from: str | None = _F, date_to: str | None = _F):
    """All credit scores with bureau and month info.
    Unbounded raw array — not used by the UI; see the optimization report."""
    return _ranged("credit_scores", svc.scores, date_from, date_to)


@router.get("/bureau-distribution")
def bureau_distribution(date_from: str | None = _F, date_to: str | None = _F):
    """Count by bureau."""
    return _ranged("credit_bureau_distribution", svc.bureau_distribution, date_from, date_to)


@router.get("/verification-status")
def verification_status(date_from: str | None = _F, date_to: str | None = _F):
    """Count by verification status."""
    return _ranged("credit_verification_status", svc.verification_status, date_from, date_to)


@router.get("/kpis")
def credit_kpis(date_from: str | None = _F, date_to: str | None = _F):
    """Pre-computed KPIs for the credit score page."""
    return _ranged("credit_kpis", svc.kpis, date_from, date_to)


@router.get("/score-buckets")
def score_buckets(date_from: str | None = _F, date_to: str | None = _F):
    """Score bucket distribution."""
    return _ranged("credit_score_buckets", svc.score_buckets, date_from, date_to)


@router.get("/monthly-trend")
def monthly_trend(date_from: str | None = _F, date_to: str | None = _F):
    """Monthly credit check volume and average score."""
    return _ranged("credit_monthly_trend", svc.monthly_trend, date_from, date_to)


@router.get("/monthly-quality")
def monthly_quality(date_from: str | None = _F, date_to: str | None = _F):
    """Monthly good (>=700) vs below-700 score counts."""
    return _ranged("credit_monthly_quality", svc.monthly_quality, date_from, date_to)


@router.get("/bureau-scores")
def bureau_score_stats(date_from: str | None = _F, date_to: str | None = _F):
    """Per-bureau score statistics for box-plot rendering."""
    return _ranged("credit_bureau_scores", svc.bureau_scores, date_from, date_to)
