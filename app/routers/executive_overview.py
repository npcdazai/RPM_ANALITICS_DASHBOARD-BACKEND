"""Executive overview API — thin HTTP shell.

One endpoint: GET `""` — JSON payload (kpis + sections + meta), cached per
(d0, d1, channel, lender, basis) tuple through the shared Redis watermark
cache.

An Excel download used to live here under `/export.xlsx`; it was removed on
17-Nov-2026. No export surface is being added anywhere until explicitly
asked for.
"""

from fastapi import APIRouter, Query

from app.core.cache import cached_endpoint
from app.services import executive_overview as svc
from app.utils.dates import today_ist
from app.utils.validators import (
    PLATFORMS, check_max_range, clean_choice, clean_date_range, clean_lender,
)

router = APIRouter()


def _resolve_filters(date_from, date_to, basis):
    d0, d1 = clean_date_range(date_from, date_to)
    today = today_ist().isoformat()
    d0 = d0 or today
    d1 = d1 or today
    if d0 > d1:  # only one side given and it lies after today
        d0, d1 = d1, d0
    check_max_range(d0, d1)
    basis = "event" if basis == "event" else "cohort"
    return d0, d1, basis


@router.get("")
def get_executive_overview(
    date_from: str | None = Query(None),
    date_to: str | None = Query(None),
    channel: str = Query("all"),
    lender: str = Query("all"),
    basis: str = Query("cohort"),
):
    """Validated inputs only reach the cache key and the SQL:
    channel ∈ {all, web, app}, lender = 'all' or a short token, range ≤ 400
    days. `heavy=True`: after the first computation users are served the
    cached copy immediately while one background refresh runs."""
    d0, d1, basis = _resolve_filters(date_from, date_to, basis)
    channel = clean_choice(channel, PLATFORMS, "channel", "all")
    lender = clean_lender(lender)
    key = f"executive_overview_{d0}_{d1}_{channel}_{lender}_{basis}"
    return cached_endpoint(key, lambda: svc.overview(d0, d1, channel, lender, basis),
                           heavy=True)
