"""Executive overview API — thin HTTP shell.

One endpoint: GET `""` — JSON payload (kpis + sections + meta), cached per
(d0, d1, channel, lender, basis) tuple through the shared Redis watermark
cache.

An Excel download used to live here under `/export.xlsx`; it was removed on
17-Nov-2026. No export surface is being added anywhere until explicitly
asked for.
"""
from datetime import date

from fastapi import APIRouter, Query

from app.core.cache import cached_endpoint
from app.services import executive_overview as svc
from app.utils.validators import clean_date_range

router = APIRouter()


def _resolve_filters(date_from, date_to, basis):
    d0, d1 = clean_date_range(date_from, date_to)
    today = date.today().isoformat()
    d0 = d0 or today
    d1 = d1 or today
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
    d0, d1, basis = _resolve_filters(date_from, date_to, basis)
    key = f"executive_overview_{d0}_{d1}_{channel}_{lender}_{basis}"
    return cached_endpoint(key, lambda: svc.overview(d0, d1, channel, lender, basis))
