"""Sign Up Analytics — thin HTTP shell. See docs/architecture/three-layer-refactor.md §5.

The router carries only:
  * the decorator, path, and (for cached routes) the cache key + ttl
  * `cached_endpoint(...)` wiring to the service function

SQL lives in app/repositories/signups.py; Python derivations and
`serialize_rows` live in app/services/signups.py.
"""
from fastapi import APIRouter

from app.core.cache import cached_endpoint
from app.services import signups as svc

router = APIRouter()


@router.get("/summary")
def signups_summary():
    return cached_endpoint("signups_summary", svc.summary)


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
