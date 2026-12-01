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
import re

from fastapi import APIRouter, HTTPException, Query

from app.core.cache import cached_endpoint
from app.services import rejections as svc
from app.utils.validators import clean_choice, clean_date_range

router = APIRouter()


@router.get("/summary")
def rejections_summary(date_from: str = Query(None), date_to: str = Query(None)):
    """Aggregate summary endpoint for RejectionsPage.jsx."""
    date_from, date_to = clean_date_range(date_from, date_to)
    key = f"rejections_summary_{date_from}_{date_to}"
    return cached_endpoint(key, lambda: svc.summary(date_from, date_to))


_FREE_TEXT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._&/()+:-]{0,119}$")


def _clean_free_text(value, field: str):
    """Exact-match filter value (bound as a SQL parameter, never interpolated).
    Charset/length limited so clients cannot mint unbounded cache keys."""
    if value is None or str(value).strip() == "":
        return None
    v = str(value).strip()
    if not _FREE_TEXT_RE.match(v):
        raise HTTPException(400, f"Invalid {field}")
    return v


@router.get("/analysis")
def rejections_analysis(
    date_from: str = Query(None), date_to: str = Query(None),
    basis: str = Query("cohort", description="cohort = by signup date; event = by rejection date"),
    lender: str = Query(None, description="full lender name, or 'none' for journeys without a lender"),
    channel: str = Query(None, description="exact utm_source"),
    categories: str = Query(None, description="comma list of internal,manual,lender,unattributed"),
):
    """Rejection Analysis v2 (journey_facts): categories, reasons, stages,
    lenders, channels, segments, trends. Backs RejectionsPage.jsx."""
    date_from, date_to = clean_date_range(date_from, date_to)
    if bool(date_from) != bool(date_to):
        raise HTTPException(400, "date_from and date_to must be given together")
    basis = clean_choice(basis, ("cohort", "event"), "basis", "cohort")
    lender = _clean_free_text(lender, "lender")
    channel = _clean_free_text(channel, "channel")
    cats = []
    for c in (categories or "").split(","):
        c = c.strip().lower()
        if not c:
            continue
        if c not in svc.KEY_CAT:
            raise HTTPException(400, f"categories must be from: {', '.join(svc.KEY_CAT)}")
        if c not in cats:
            cats.append(c)
    cats = [c for c in svc.KEY_CAT if c in cats]          # canonical order → stable cache key
    key = f"rejections_analysis_v2_{date_from}_{date_to}_{basis}_{lender}_{channel}_{','.join(cats)}"
    # heavy: an all-time view scans ~700k journeys (tens of seconds on the shared
    # DB); serve the cached copy and refresh it in the background.
    return cached_endpoint(key, lambda: svc.analysis(date_from, date_to, basis, lender, channel, cats),
                           heavy=True)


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
