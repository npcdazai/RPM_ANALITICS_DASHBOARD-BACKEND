"""Drop-off Analysis — thin HTTP shell. See docs/architecture/three-layer-refactor.md §5."""
from fastapi import APIRouter

from app.core.cache import cached_endpoint
from app.services import dropoff as svc

router = APIRouter()


@router.get("/summary")
def dropoff_summary():
    return cached_endpoint("dropoff_summary", svc.summary)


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
