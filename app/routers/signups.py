"""Sign Up Analytics — thin HTTP shell. See docs/architecture/three-layer-refactor.md §5.

The router carries only:
  * the decorator, path, and (for cached routes) the cache key + ttl
  * `cached_endpoint(...)` wiring to the service function

SQL lives in app/repositories/signups.py; Python derivations and
`serialize_rows` live in app/services/signups.py.
"""
from fastapi import APIRouter, Query

from app.core.cache import cached_endpoint
from app.services import signups as svc

router = APIRouter()


@router.get("/summary")
def signups_summary(date_from: str | None = Query(None), date_to: str | None = Query(None)):
    """Optional IST range for the daily chart / range_total (default: 90 days)."""
    svc.parse_range(date_from, date_to)
    return cached_endpoint(f"signups_summary:{date_from}:{date_to}", lambda: svc.summary(date_from, date_to))


@router.get("/monthly")
def monthly_signups():
    return svc.monthly()


@router.get("/daily")
def daily_signups():
    return svc.daily()


@router.get("/by-source")
def signups_by_source():
    return svc.by_source()


@router.get("/kpis")
def signup_kpis():
    return svc.kpis()
