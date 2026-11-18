"""Overview API — thin HTTP shell. See docs/architecture/three-layer-refactor.md §5.

7 cache keys kept textually, in their original forms:
    kpis_{platform}
    hourly_{platform}
    hourly_fees_{platform}
    today_{platform}
    range_{date_from}_{date_to}_{platform}
    platform_summary_{date_from}_{date_to}
    monthly

The old private `_cached` shim has been retired in favor of the standard
`cached_endpoint(key, fn)` import — same backing cache, consistent with
every other router in the service.
"""
from fastapi import APIRouter, Query

from app.core.cache import cached_endpoint
from app.services import overview as svc
from app.utils.validators import clean_date_range

router = APIRouter()


@router.get("/kpis")
def get_kpis(platform: str = Query("all")):
    return cached_endpoint(f"kpis_{platform}", lambda: svc.kpis(platform))


@router.get("/hourly")
def get_hourly(platform: str = Query("all")):
    return cached_endpoint(f"hourly_{platform}", lambda: svc.hourly(platform))


@router.get("/hourly-fees")
def get_hourly_fees(platform: str = Query("all")):
    return cached_endpoint(f"hourly_fees_{platform}",
                           lambda: svc.hourly_fees(platform))


@router.get("/today")
def get_today(platform: str = Query("all")):
    return cached_endpoint(f"today_{platform}", lambda: svc.today(platform))


@router.get("/range")
def get_range_summary(
    date_from: str = None,
    date_to: str = None,
    platform: str = Query("all"),
):
    date_from, date_to = clean_date_range(date_from, date_to)
    cache_key = f"range_{date_from}_{date_to}_{platform}"
    return cached_endpoint(cache_key,
                           lambda: svc.range_summary(date_from, date_to, platform))


@router.get("/platform-summary")
def get_platform_summary(date_from: str = None, date_to: str = None):
    """All/Web/App breakdown in ONE query — guarantees All = Web + App."""
    date_from, date_to = clean_date_range(date_from, date_to)
    cache_key = f"platform_summary_{date_from}_{date_to}"
    return cached_endpoint(cache_key,
                           lambda: svc.platform_summary(date_from, date_to))


@router.get("/monthly")
def get_monthly():
    return cached_endpoint("monthly", svc.monthly)
