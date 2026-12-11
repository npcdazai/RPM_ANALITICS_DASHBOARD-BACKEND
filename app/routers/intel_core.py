"""Lending Intelligence — core pages: overview, channels, lender, matrix, af, repeat, segments.

Mounted in app/main.py at /api/intel (viewer role). Each route adds its own
`require_permission("dash.<key>")`; writes add the matching `.edit` key.
Request handling: app/routers/_intel_common.py. Logic: app/services/intel_<key>.py.

PAGE_EXTRAS / PAGE_MAX_DAYS declare each page's own query parameters and range
cap, so other callers (the Excel export job) validate exactly like the routes.
"""
from fastapi import APIRouter, Depends, Request

from app.core.cache import cached_endpoint
from app.core.dependencies import require_permission
from app.routers._intel_common import choice, envelope, key_of, require_ready, resolve_filters
from app.services import (
    intel_af, intel_channels, intel_lender, intel_matrix, intel_overview, intel_repeat, intel_segments,
)

router = APIRouter()

# as_of (11-Dec-2026): backlog / book tables as of now (default) or as of the end of the selected range
AS_OF = choice("now", "range_end", default="now")

PAGE_EXTRAS: dict = {
    "overview": {"as_of": AS_OF},
    "channels": {},
    "lender": {"top_mode": choice("count", "pct"), "bottom_mode": choice("count", "pct")},
    "matrix": {},
    "af": {"as_of": AS_OF},
    "repeat": {},
    "segments": {"segment": choice(*intel_segments.DIMS)},
}
PAGE_MAX_DAYS: dict = {}


def _f(request: Request, key: str) -> dict:
    return resolve_filters(request, PAGE_EXTRAS[key], PAGE_MAX_DAYS.get(key, 400))


@router.get("/overview", dependencies=[Depends(require_permission("dash.executive_overview"))])
def get_overview(request: Request):
    """Executive overview (portal metrics.page_overview)."""
    f = _f(request, "overview")
    require_ready("journey_facts")
    # heavy: 5.5-9 s cold (measured 2026-11-25); reads journey_facts (rollup-refreshed).
    return cached_endpoint(f"intel_overview_{key_of(f)}", lambda: envelope(f, intel_overview.page), heavy=True)


@router.get("/channels", dependencies=[Depends(require_permission("dash.channels"))])
def get_channels(request: Request):
    """Channel performance (portal metrics.page_channels)."""
    f = _f(request, "channels")
    require_ready("journey_facts")
    return cached_endpoint(f"intel_channels_{key_of(f)}", lambda: envelope(f, intel_channels.page))


@router.get("/lender", dependencies=[Depends(require_permission("dash.lender"))])
def get_lender(request: Request):
    """Lender (portal metrics.page_lender). `lf` picks the lender; top_mode / bottom_mode = count | pct."""
    f = _f(request, "lender")
    require_ready("journey_facts")
    return cached_endpoint(f"intel_lender_{key_of(f)}", lambda: envelope(f, intel_lender.page))


@router.get("/matrix", dependencies=[Depends(require_permission("dash.matrix"))])
def get_matrix(request: Request):
    """Channel × lender (portal metrics.page_matrix)."""
    f = _f(request, "matrix")
    require_ready("journey_facts")
    return cached_endpoint(f"intel_matrix_{key_of(f)}", lambda: envelope(f, intel_matrix.page))


@router.get("/af", dependencies=[Depends(require_permission("dash.af"))])
def get_af(request: Request):
    """AF & attribution (portal metrics.page_af)."""
    f = _f(request, "af")
    require_ready("journey_facts")
    # heavy: 7-9 s cold (measured 2026-11-25); reads journey_facts (rollup-refreshed).
    return cached_endpoint(f"intel_af_{key_of(f)}", lambda: envelope(f, intel_af.page), heavy=True)


@router.get("/repeat", dependencies=[Depends(require_permission("dash.repeat"))])
def get_repeat(request: Request):
    """Repeated customer (portal metrics.page_repeat)."""
    f = _f(request, "repeat")
    require_ready("journey_facts")
    return cached_endpoint(f"intel_repeat_{key_of(f)}", lambda: envelope(f, intel_repeat.page))


@router.get("/segments", dependencies=[Depends(require_permission("dash.segments"))])
def get_segments(request: Request):
    """Customer segments (portal metrics.page_segments). segment = employment_type | income_range |
    gender | age_band | state | repeat."""
    f = _f(request, "segments")
    require_ready("journey_facts")
    return cached_endpoint(f"intel_segments_{key_of(f)}", lambda: envelope(f, intel_segments.page))
