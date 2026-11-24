"""Lending Intelligence — funnel pages: funnel, dayfunnel.

Mounted in app/main.py at /api/intel (viewer role). Each route adds its own
`require_permission("dash.<key>")`. The funnel page uses `dash.funnel_tat`
because `dash.funnel` already gates the older /api/funnel page (migration 011).
Request handling: app/routers/_intel_common.py. Logic: app/services/intel_<key>.py.
"""
from fastapi import APIRouter, Depends, Request

from app.core.cache import cached_endpoint
from app.core.dependencies import require_permission
from app.routers._intel_common import choice, envelope, key_of, require_ready, resolve_filters
from app.services import intel_dayfunnel, intel_funnel

router = APIRouter()

# Page-specific query parameters (reused by the Excel export job).
PAGE_EXTRAS = {
    "funnel": {},
    "dayfunnel": {"dview": choice("current", "reached", default="current")},
}
PAGE_MAX_DAYS: dict = {}


@router.get("/funnel", dependencies=[Depends(require_permission("dash.funnel_tat"))])
def get_funnel(request: Request):
    """Funnel & turnaround (portal metrics.page_funnel + wrapper)."""
    f = resolve_filters(request, PAGE_EXTRAS["funnel"], PAGE_MAX_DAYS.get("funnel", 400))
    require_ready("journey_facts")
    return cached_endpoint(f"intel_funnel_{key_of(f)}", lambda: envelope(f, intel_funnel.page))


@router.get("/dayfunnel", dependencies=[Depends(require_permission("dash.dayfunnel"))])
def get_dayfunnel(request: Request):
    """Daily funnel by application date (portal metrics.page_dayfunnel)."""
    f = resolve_filters(request, PAGE_EXTRAS["dayfunnel"], PAGE_MAX_DAYS.get("dayfunnel", 400))
    require_ready("journey_facts")
    return cached_endpoint(f"intel_dayfunnel_{key_of(f)}", lambda: envelope(f, intel_dayfunnel.page))
