"""Repayments Analytics — thin HTTP shell.

See docs/architecture/three-layer-refactor.md §5.

Gateway collections from the PostgreSQL replica. The lender CSV/Excel
upload path and everything it fed (lender summary, uploaded-report list,
upload history) was removed earlier; this module is read-only against
Postgres.
"""
from fastapi import APIRouter, Query

from app.core.cache import cached_endpoint
from app.services import repayments as svc

router = APIRouter()


@router.get("/summary")
def repayments_summary(date_from: str | None = Query(None), date_to: str | None = Query(None)):
    """Optional IST range (inclusive, YYYY-MM-DD); see services/repayments.summary."""
    svc.parse_range(date_from, date_to)   # 400 before caching a bad key
    return cached_endpoint(f"repayments_summary:{date_from}:{date_to}",
                           lambda: svc.summary(date_from, date_to))
