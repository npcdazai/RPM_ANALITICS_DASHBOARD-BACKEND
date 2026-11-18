"""UTM / Source Analysis — thin HTTP shell. See docs/architecture/three-layer-refactor.md §5."""
from fastapi import APIRouter

from app.services import utm as svc

router = APIRouter()


@router.get("/sources")
def source_overview():
    """Traffic count by UTM source."""
    return svc.sources()


@router.get("/mediums")
def medium_overview():
    """Top 15 UTM mediums."""
    return svc.mediums()


@router.get("/campaigns")
def campaign_analysis():
    """Top 30 campaigns with source."""
    return svc.campaigns()


@router.get("/monthly-source")
def monthly_source_trend():
    """Monthly traffic by source."""
    return svc.monthly_source()


@router.get("/source-funnel")
def source_funnel():
    """Source-wise funnel: signups -> active -> loans (top 10 sources)."""
    return svc.source_funnel()
