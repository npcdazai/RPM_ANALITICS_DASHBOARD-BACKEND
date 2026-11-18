"""Rejection Analysis — thin HTTP shell.

See docs/architecture/three-layer-refactor.md §5.

Primary source is journey_workflows, which carries the rejection flag/
reason/entity for both internal and lender rejections:
    is_rejected      -> whether the application was rejected
    rejection_reason -> free-text reason (e.g. "pan verification failed")
    rejected_by      -> who rejected it (a lender, or "quickmoney" internally)
    current_step     -> the funnel step the journey was on when rejected

Date filtering (date_from / date_to) is on created_at — the application-cohort
date. workflows carry no dedicated rejected_at, so "rejections in a range" means
"applications created in that range that were rejected".

`clean_date_range` stays in the router (raises HTTPException(400) which is
request semantics).
"""
from fastapi import APIRouter, Query

from app.core.cache import cached_endpoint
from app.services import rejections as svc
from app.utils.validators import clean_date_range

router = APIRouter()


@router.get("/summary")
def rejections_summary(date_from: str = Query(None), date_to: str = Query(None)):
    """Aggregate summary endpoint for RejectionsPage.jsx."""
    date_from, date_to = clean_date_range(date_from, date_to)
    key = f"rejections_summary_{date_from}_{date_to}"
    return cached_endpoint(key, lambda: svc.summary(date_from, date_to))


@router.get("/kpis")
def rejection_kpis(date_from: str = Query(None), date_to: str = Query(None)):
    """Pre-computed KPIs for the rejection analysis page."""
    date_from, date_to = clean_date_range(date_from, date_to)
    return svc.kpis(date_from, date_to)


@router.get("/reasons")
def rejection_reasons(date_from: str = Query(None), date_to: str = Query(None)):
    """Top rejection reasons."""
    date_from, date_to = clean_date_range(date_from, date_to)
    return svc.reasons(date_from, date_to)


@router.get("/by-entity")
def rejection_by_entity(date_from: str = Query(None), date_to: str = Query(None)):
    """Rejections grouped by the entity that rejected (lender / internal)."""
    date_from, date_to = clean_date_range(date_from, date_to)
    return svc.by_entity(date_from, date_to)
