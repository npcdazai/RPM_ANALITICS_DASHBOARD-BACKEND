"""KPI explorer endpoints (Overview -> KPI detail -> drill-down).

    GET /api/kpis/summary            every KPI: value, previous period, change, status, sparkline
    GET /api/kpis/options            values for the global filters (region, channel, segment)
    GET /api/kpis/{kpi}              one KPI: trend vs previous period, breakdowns, insights
    GET /api/kpis/{kpi}/drill        the same, filtered to one breakdown item, plus a data table

Common query params: date_from, date_to (IST days; default last 30 days),
region, segment, channel (global filters). Mounted with dash.overview.
"""
from fastapi import APIRouter, HTTPException, Query

from app.core.cache import cached_endpoint
from app.repositories.kpis import DIMS
from app.services import kpis as svc
from app.utils.validators import clean_date_range

router = APIRouter()

_SEGMENTS = ("New customer", "Repeat customer")


def _text(value: str | None, field: str, limit: int = 120) -> str | None:
    if value is None:
        return None
    v = value.strip()
    if not v:
        return None
    if len(v) > limit:
        raise HTTPException(400, f"{field} is too long")
    return v


def _filters(region, segment, channel) -> dict:
    segment = _text(segment, "segment")
    if segment and segment not in _SEGMENTS:
        raise HTTPException(400, f"segment must be one of: {', '.join(_SEGMENTS)}")
    return {"region": _text(region, "region"), "segment": segment, "channel": _text(channel, "channel")}


def _key(*parts) -> str:
    return "kpis_" + "|".join("" if p is None else str(p) for p in parts)


@router.get("/summary")
def get_summary(date_from: str = None, date_to: str = None,
                region: str = None, segment: str = None, channel: str = None):
    date_from, date_to = clean_date_range(date_from, date_to)
    flt = _filters(region, segment, channel)
    return cached_endpoint(_key("summary", date_from, date_to, *flt.values()),
                           lambda: svc.summary(date_from, date_to, flt), heavy=True)


@router.get("/options")
def get_options(date_from: str = None, date_to: str = None):
    date_from, date_to = clean_date_range(date_from, date_to)
    return cached_endpoint(_key("options", date_from, date_to),
                           lambda: svc.filter_options(date_from, date_to), heavy=True)


@router.get("/{kpi}")
def get_detail(kpi: str, date_from: str = None, date_to: str = None,
               region: str = None, segment: str = None, channel: str = None):
    svc.get_kpi(kpi)
    date_from, date_to = clean_date_range(date_from, date_to)
    flt = _filters(region, segment, channel)
    return cached_endpoint(_key("detail", kpi, date_from, date_to, *flt.values()),
                           lambda: svc.detail(kpi, date_from, date_to, flt), heavy=True)


@router.get("/{kpi}/drill")
def get_drill(kpi: str, dim: str = Query(...), value: str = Query(...),
              date_from: str = None, date_to: str = None,
              region: str = None, segment: str = None, channel: str = None):
    svc.get_kpi(kpi)
    if dim not in DIMS:
        raise HTTPException(400, f"dim must be one of: {', '.join(DIMS)}")
    value = _text(value, "value", 200)
    if not value:
        raise HTTPException(400, "value is required")
    date_from, date_to = clean_date_range(date_from, date_to)
    flt = _filters(region, segment, channel)
    return cached_endpoint(_key("drill", kpi, dim, value, date_from, date_to, *flt.values()),
                           lambda: svc.detail(kpi, date_from, date_to, flt, drill=(dim, value)), heavy=True)
