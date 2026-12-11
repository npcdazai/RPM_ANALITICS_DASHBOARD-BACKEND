"""Funnel Analysis — thin HTTP shell.

See docs/architecture/three-layer-refactor.md §5.

`_parse_range` stays here — raises HTTPException(400), which is request
semantics. All cache keys/TTLs are preserved textually.
"""
import datetime

from fastapi import APIRouter, HTTPException, Query

from app.core.cache import cached_endpoint
from app.services import funnel as svc

router = APIRouter()


MAX_RANGE_DAYS = 400
MODES = ("activity", "cohort")


def _parse_range(date_from: str | None, date_to: str | None):
    """Validate the range. Returns (date_from, date_to) or (None, None) for all-time."""
    if not date_from or not date_to:
        return None, None
    try:
        d_from = datetime.date.fromisoformat(date_from)
        d_to = datetime.date.fromisoformat(date_to)
    except ValueError:
        raise HTTPException(400, "Dates must be YYYY-MM-DD")
    if d_from > d_to:
        raise HTTPException(400, "date_from must not be after date_to")
    if (d_to - d_from).days > MAX_RANGE_DAYS:
        raise HTTPException(400, f"Range exceeds {MAX_RANGE_DAYS} days")
    return d_from.isoformat(), d_to.isoformat()


@router.get("/stages")
def get_funnel_stages(
    date_from: str = Query(None, description="YYYY-MM-DD"),
    date_to:   str = Query(None, description="YYYY-MM-DD"),
    mode:      str = Query("activity", description="activity | cohort"),
):
    """15-stage funnel with Total / Fresh / Repeat, in one of two modes.

    activity (default): each stage counts EVENTS that happened in the range,
        from the same tables as the KPI cards — so Sign-ups, A.F. Paid and
        Disbursed tie to the dashboard exactly. A throughput view: a stage can
        exceed the one before it, because a journey that reached NACH yesterday
        can disburse today.
    cohort: JOURNEYS started in the range (journey_workflows.created_at,
        IST) — the MIS portal's signup — each at the furthest point it
        reached (step, AF payment, disbursed loan). Answers "of these
        sign-ups, how many reached each stage".

    In both, fresh + repeat always equals the total.
    """
    if mode not in MODES:
        raise HTTPException(400, f"mode must be one of {', '.join(MODES)}")
    d_from, d_to = _parse_range(date_from, date_to)
    key = f"funnel_stages_v6_{mode}_{d_from or 'all'}_{d_to or 'all'}"   # v5: cohort = furthest journey + AF payments + disbursed loans (02-Dec-2026)
    return cached_endpoint(key,
                           lambda: svc.stages(d_from, d_to, mode),
                           heavy=True)


@router.get("/standing")
def get_funnel_standing(
    date_from: str = Query(None, description="YYYY-MM-DD"),
    date_to:   str = Query(None, description="YYYY-MM-DD"),
):
    """Where applications that paid an assessment fee in the range stand NOW.

    Snapshot, not throughput: every application is counted exactly once, at the
    step it is currently sitting on. The /stages funnels answer "how many got
    through"; this one answers "where is the live pipeline stuck". Each
    application appears once, so the stage counts sum to the population.
    """
    d_from, d_to = _parse_range(date_from, date_to)
    key = f"funnel_standing_v2_{d_from or 'all'}_{d_to or 'all'}"   # v2: + cohort_funnel (02-Dec-2026)
    return cached_endpoint(key, lambda: svc.standing(d_from, d_to))


@router.get("/months")
def get_months():
    """Distinct months for the filter dropdown."""
    return svc.months()


@router.get("/data")
def get_funnel_data(month: str = Query(None, description="YYYY-MM or omit for all time")):
    """Alias for /counts — used by FunnelPage.jsx.

    Preserves the original passthrough: `month` lands in `date_from`, `date_to`
    is None, so `_parse_range` returns (None, None) and counts are all-time.
    """
    date_from, date_to = _parse_range(month, None)
    return svc.counts(date_from, date_to)


@router.get("/counts")
def get_funnel_counts(
    date_from: str = Query(None, description="YYYY-MM-DD"),
    date_to:   str = Query(None, description="YYYY-MM-DD"),
):
    """Stage-wise funnel counts with optional date range filter."""
    date_from, date_to = _parse_range(date_from, date_to)
    cache_key = f"funnel_counts_{date_from}_{date_to}"
    return cached_endpoint(cache_key, lambda: svc.counts(date_from, date_to))


@router.get("/monthly")
def get_funnel_monthly():
    """Monthly funnel comparison — signups, kyc, fees_paid, loans per month."""
    return cached_endpoint("funnel_monthly", svc.monthly)
