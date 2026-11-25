"""Campaign Analysis — thin HTTP shell.

See docs/architecture/three-layer-refactor.md §5 (Phase 6).

Source: public.campaignportal_campaigns on the LeadOps DB, one row per
campaign blast with aggregate counts. The 503-when-unconfigured path is
preserved: `LeadopsUnavailable` bubbles up from the repository through the
service and is caught here.

Enum validation (`entity`/`segment`) stays in the router — raises
HTTPException(400), which is request semantics.
"""
import logging

from fastapi import APIRouter, HTTPException, Query, Request

from app.core.cache import cached_endpoint
from app.core.leadops import LeadopsUnavailable
from app.services import _paging as PG, campaign as svc
from app.services.campaign import ENTITIES, SEGMENTS
from app.utils.validators import clean_date_range

logger = logging.getLogger("rpm.campaign")

router = APIRouter()


@router.get("/summary")
def campaign_summary(
    date_from: str = Query(None),
    date_to: str = Query(None),
    entity: str = Query(None),
    segment: str = Query(None),
    campaigns: bool = Query(True, description="include the full campaign list (the page uses /list instead)"),
):
    """KPIs, segment/entity/account breakdowns, daily trend and campaign list."""
    date_from, date_to = clean_date_range(date_from, date_to)
    _check(entity, segment)
    key = f"campaign_summary_{date_from}_{date_to}_{entity}_{segment}_{int(campaigns)}"
    try:
        return cached_endpoint(
            key,
            fn=lambda: svc.summary(date_from, date_to, entity, segment, include_campaigns=campaigns),
        )
    except LeadopsUnavailable as exc:
        _unavailable(exc)


@router.get("/list")
def campaign_list(request: Request,
                  date_from: str = Query(None), date_to: str = Query(None),
                  entity: str = Query(None), segment: str = Query(None)):
    """The campaign list, one page at a time, paged in the LeadOps database.
    Paging contract (app/services/_paging.py): page, page_size (10|25|50|100)
    or limit/offset, sort (date|entity|account|name|status|segment|audience|
    sent|delivered|read|clicked|failed|cost), dir, q (name/account/entity/status).
    → {rows, total, page, page_size, pages, offset, limit, has_next, has_previous, sort, dir, q}"""
    date_from, date_to = clean_date_range(date_from, date_to)
    _check(entity, segment)
    req = PG.parse(request.query_params, svc.LIST_SPEC)
    key = (f"campaign_list_{date_from}_{date_to}_{entity}_{segment}_"
           f"{req.page}_{req.page_size}_{req.sort}_{req.dir}_{req.q}")
    try:
        return cached_endpoint(key, fn=lambda: svc.campaign_page(date_from, date_to, entity, segment, req))
    except LeadopsUnavailable as exc:
        _unavailable(exc)


def _check(entity, segment):
    if entity and entity not in ENTITIES:
        raise HTTPException(400, f"entity must be one of {', '.join(ENTITIES)}")
    if segment and segment not in SEGMENTS:
        raise HTTPException(400, f"segment must be one of {', '.join(SEGMENTS)}")


def _unavailable(exc):
    # The psycopg2 message carries host, port, user and database name, so it
    # is logged rather than returned. The client gets a stable, actionable
    # sentence instead.
    logger.warning("Campaign data unavailable: %s", exc)
    raise HTTPException(
        503,
        "Campaign data source is unavailable. It is reachable only from the "
        "production network — check LeadOps connectivity.",
    )
