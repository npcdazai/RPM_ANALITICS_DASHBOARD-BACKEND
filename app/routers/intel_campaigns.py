"""Lending Intelligence — campaigns page: campaigns.

Mounted in app/main.py at /api/intel (viewer role). Each route adds its own
`require_permission("dash.<key>")`; writes add the matching `.edit` key.
Request handling: app/routers/_intel_common.py. Logic: app/services/intel_campaigns.py.
Data: analytics.campaign_* (app/workers/campaigns_import.py) — the campaign DB
is never read on the request path.

PAGE_EXTRAS / PAGE_MAX_DAYS declare each page's own query parameters and range
cap, so other callers (the Excel export job) validate exactly like the routes.
"""
from fastapi import APIRouter, Depends, Request

from app.core.cache import cached_endpoint
from app.core.dependencies import require_permission
from app.routers._intel_common import envelope, key_of, require_ready, resolve_filters
from app.services import intel_campaigns

router = APIRouter()

PAGE_EXTRAS: dict = {"campaigns": {}}
# "Since start" covers the whole campaign history (portal has no cap); the page
# aggregates per campaign, so a long range is still a small query.
PAGE_MAX_DAYS: dict = {"campaigns": None}


@router.get("/campaigns", dependencies=[Depends(require_permission("dash.campaigns"))])
def get_campaigns(request: Request):
    """WhatsApp campaigns (portal metrics.page_campaigns): campaigns SENT in the
    range, outcomes re-counted for the channel / lender slicers."""
    f = resolve_filters(request, PAGE_EXTRAS["campaigns"], PAGE_MAX_DAYS["campaigns"])
    require_ready("journey_facts")
    return cached_endpoint(f"intel_campaigns_{key_of(f)}", lambda: envelope(f, intel_campaigns.page),
                           heavy=True)
