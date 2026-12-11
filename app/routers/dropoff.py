"""Drop-off Analysis — thin HTTP shell. See docs/architecture/three-layer-refactor.md §5."""
from fastapi import APIRouter, Query

from app.core.cache import cached_endpoint
from app.services import dropoff as svc
from app.utils.dates import parse_range

router = APIRouter()
_F = Query(None, description="IST day YYYY-MM-DD, inclusive (journey started)")


def _range(date_from, date_to):
    """N12 (11-Dec-2026): (d0, d1) or (None, None) = all history."""
    return parse_range(date_from, date_to) if (date_from or date_to) else (None, None)


@router.get("/summary")
def dropoff_summary(date_from: str | None = _F, date_to: str | None = _F):
    # heavy: all-time step aggregates over journey_workflow_steps (10.9M rows),
    # 14-22 s cold (measured 2026-11-25) -> stale-while-revalidate, <= CACHE_HEAVY_TTL old.
    d0, d1 = _range(date_from, date_to)
    if d1 is None:
        return cached_endpoint("dropoff_summary", svc.summary, heavy=True)
    return cached_endpoint(f"dropoff_summary:{d0}:{d1}", lambda: svc.summary(d0, d1))


@router.get("/steps")
def dropoff_steps(date_from: str | None = _F, date_to: str | None = _F):
    return svc.steps(*_range(date_from, date_to))


@router.get("/current-steps")
def current_steps(date_from: str | None = _F, date_to: str | None = _F):
    return svc.current_steps(*_range(date_from, date_to))


@router.get("/workflow-status")
def workflow_status(date_from: str | None = _F, date_to: str | None = _F):
    return svc.workflow_status(*_range(date_from, date_to))


@router.get("/time-analysis")
def time_analysis(date_from: str | None = _F, date_to: str | None = _F):
    return svc.time_analysis(*_range(date_from, date_to))


@router.get("/step-completion")
def step_completion(date_from: str | None = _F, date_to: str | None = _F):
    return svc.step_completion(*_range(date_from, date_to))


@router.get("/kpis")
def dropoff_kpis(date_from: str | None = _F, date_to: str | None = _F):
    return svc.kpis(*_range(date_from, date_to))
