"""UTM / Source Analysis — thin HTTP shell. See docs/architecture/three-layer-refactor.md §5.

Every route goes through the shared Redis cache (`utm_*` keys); previously
none did (the UTM page fires three of these per poll).
"""
from fastapi import APIRouter, Query

from app.core.cache import cached_endpoint
from app.services import utm as svc
from app.utils.dates import parse_range

router = APIRouter()


def _ranged(key, fn, date_from, date_to):
    """N12 (11-Dec-2026): optional IST range on the journey start; none = all history."""
    if not (date_from or date_to):
        return cached_endpoint(key, fn)
    d0, d1 = parse_range(date_from, date_to)
    return cached_endpoint(f"{key}:{d0}:{d1}", lambda: fn(d0, d1))


@router.get("/sources")
def source_overview(date_from: str | None = Query(None), date_to: str | None = Query(None)):
    """Traffic count by UTM source."""
    return _ranged("utm_sources", svc.sources, date_from, date_to)


@router.get("/mediums")
def medium_overview(date_from: str | None = Query(None), date_to: str | None = Query(None)):
    """Top 15 UTM mediums."""
    return _ranged("utm_mediums", svc.mediums, date_from, date_to)


@router.get("/campaigns")
def campaign_analysis(date_from: str | None = Query(None), date_to: str | None = Query(None)):
    """Top 30 campaigns with source."""
    return _ranged("utm_campaigns", svc.campaigns, date_from, date_to)


@router.get("/monthly-source")
def monthly_source_trend():
    """Monthly traffic by source."""
    return cached_endpoint("utm_monthly_source", svc.monthly_source)


@router.get("/source-funnel")
def source_funnel(date_from: str | None = Query(None), date_to: str | None = Query(None)):
    """Source-wise funnel: signups -> active -> loans (top 10 sources)."""
    return _ranged("utm_source_funnel", svc.source_funnel, date_from, date_to)
