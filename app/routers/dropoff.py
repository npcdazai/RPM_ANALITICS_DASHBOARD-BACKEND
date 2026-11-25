"""Drop-off Analysis — thin HTTP shell. See docs/architecture/three-layer-refactor.md §5."""
from fastapi import APIRouter

from app.core.cache import cached_endpoint
from app.services import dropoff as svc

router = APIRouter()


@router.get("/summary")
def dropoff_summary():
    # heavy: all-time step aggregates over journey_workflow_steps (10.9M rows),
    # 14-22 s cold (measured 2026-11-25) -> stale-while-revalidate, <= CACHE_HEAVY_TTL old.
    return cached_endpoint("dropoff_summary", svc.summary, heavy=True)


@router.get("/steps")
def dropoff_steps():
    return svc.steps()


@router.get("/current-steps")
def current_steps():
    return svc.current_steps()


@router.get("/workflow-status")
def workflow_status():
    return svc.workflow_status()


@router.get("/time-analysis")
def time_analysis():
    return svc.time_analysis()


@router.get("/step-completion")
def step_completion():
    return svc.step_completion()


@router.get("/kpis")
def dropoff_kpis():
    return svc.kpis()
