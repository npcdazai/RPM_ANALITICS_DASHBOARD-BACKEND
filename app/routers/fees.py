"""Fee Collection Analytics — thin HTTP shell.

See docs/architecture/three-layer-refactor.md §5.

SQL lives in app/repositories/fees.py; Python derivations and
`serialize_rows` live in app/services/fees.py. The sibling-route-call
hazard at the original fees.py:27 is now a service-to-service call inside
app/services/fees.py.
"""
from fastapi import APIRouter

from app.core.cache import cached_endpoint
from app.services import fees as svc

router = APIRouter()


@router.get("/summary")
def fees_summary():
    return cached_endpoint("fees_summary", svc.summary)


@router.get("/kpis")
def fee_kpis():
    """Pre-computed KPIs for the fee collection page."""
    return svc.kpis()


@router.get("/monthly")
def monthly_fees():
    """Monthly fee collection count and amount."""
    return svc.monthly()


@router.get("/daily")
def daily_fees():
    """Daily fee collection count and amount."""
    return svc.daily()


@router.get("/detail")
def fee_detail():
    """Daily fee collection detail table (date, count, amount, avg)."""
    return svc.detail()
