"""Overview API — thin HTTP shell. See docs/architecture/three-layer-refactor.md §5.

7 cache keys kept textually, in their original forms:
    kpis_{platform}
    hourly_{platform}
    hourly_fees_{platform}
    today_{platform}
    range_{date_from}_{date_to}_{platform}
    platform_summary_{date_from}_{date_to}
    monthly

`platform` is validated to {all, web, app} (400 otherwise). Previously any
other value silently ran the `web` SQL under a new cache key, so junk values
could mint unlimited keys and cold computations.
"""
from fastapi import APIRouter, Depends, Query

from app.auth.middleware import check_any_permission, check_permission

from app.core.cache import cached_endpoint
from app.services import overview as svc
from app.utils.validators import PLATFORMS, clean_choice, clean_date_range

router = APIRouter()


def _platform(value: str) -> str:
    return clean_choice(value, PLATFORMS, "platform", "all")


@router.get("/kpis", dependencies=[Depends(check_permission("dash.overview"))])
def get_kpis(platform: str = Query("all")):
    platform = _platform(platform)
    return cached_endpoint(f"kpis_{platform}", lambda: svc.kpis(platform))


@router.get("/hourly", dependencies=[Depends(check_permission("dash.overview"))])
def get_hourly(platform: str = Query("all")):
    platform = _platform(platform)
    return cached_endpoint(f"hourly_{platform}", lambda: svc.hourly(platform))


@router.get("/hourly-fees",  # also drawn on the Fees page
            dependencies=[Depends(check_any_permission("dash.overview", "dash.fees"))])
def get_hourly_fees(platform: str = Query("all")):
    platform = _platform(platform)
    return cached_endpoint(f"hourly_fees_{platform}",
                           lambda: svc.hourly_fees(platform))


@router.get("/today", dependencies=[Depends(check_permission("dash.overview"))])
def get_today(platform: str = Query("all")):
    platform = _platform(platform)
    # heavy: stale-while-revalidate. The first request computes; afterwards the
    # cached result is served at once while ONE background refresh runs when the
    # data generation moves (it used to recompute in the request: 2-16 s).
    return cached_endpoint(f"today_{platform}", lambda: svc.today(platform), heavy=True)


@router.get("/range", dependencies=[Depends(check_permission("dash.overview"))])
def get_range_summary(
    date_from: str = None,
    date_to: str = None,
    platform: str = Query("all"),
):
    platform = _platform(platform)
    date_from, date_to = clean_date_range(date_from, date_to)
    cache_key = f"range_{date_from}_{date_to}_{platform}"
    return cached_endpoint(cache_key,
                           lambda: svc.range_summary(date_from, date_to, platform))


@router.get("/platform-summary", dependencies=[Depends(check_permission("dash.overview"))])
def get_platform_summary(date_from: str = None, date_to: str = None):
    """All/Web/App breakdown in ONE query — guarantees All = Web + App."""
    date_from, date_to = clean_date_range(date_from, date_to)
    cache_key = f"platform_summary_{date_from}_{date_to}"
    return cached_endpoint(cache_key,
                           lambda: svc.platform_summary(date_from, date_to))


@router.get("/monthly", dependencies=[Depends(check_permission("dash.overview"))])
def get_monthly():
    return cached_endpoint("monthly", svc.monthly)
