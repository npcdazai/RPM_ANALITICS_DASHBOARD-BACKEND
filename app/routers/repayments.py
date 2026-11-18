"""Repayments Analytics — thin HTTP shell.

See docs/architecture/three-layer-refactor.md §5.

Gateway collections from the PostgreSQL replica. The lender CSV/Excel
upload path and everything it fed (lender summary, uploaded-report list,
upload history) was removed earlier; this module is read-only against
Postgres.
"""
from fastapi import APIRouter

from app.core.cache import cached_endpoint
from app.services import repayments as svc

router = APIRouter()


@router.get("/summary")
def repayments_summary():
    return cached_endpoint("repayments_summary", svc.summary)
