"""UTM / Source Analysis — thin HTTP shell. See docs/architecture/three-layer-refactor.md §5.

Every route goes through the shared Redis cache (`utm_*` keys); previously
none did (the UTM page fires three of these per poll).
"""
from fastapi import APIRouter

from app.core.cache import cached_endpoint
from app.services import utm as svc

router = APIRouter()


@router.get("/sources")
def source_overview():
    """Traffic count by UTM source."""
    return cached_endpoint("utm_sources", svc.sources)


@router.get("/mediums")
def medium_overview():
    """Top 15 UTM mediums."""
    return cached_endpoint("utm_mediums", svc.mediums)


@router.get("/campaigns")
def campaign_analysis():
    """Top 30 campaigns with source."""
    return cached_endpoint("utm_campaigns", svc.campaigns)


@router.get("/monthly-source")
def monthly_source_trend():
    """Monthly traffic by source."""
    return cached_endpoint("utm_monthly_source", svc.monthly_source)


@router.get("/source-funnel")
def source_funnel():
    """Source-wise funnel: signups -> active -> loans (top 10 sources)."""
    return cached_endpoint("utm_source_funnel", svc.source_funnel)
