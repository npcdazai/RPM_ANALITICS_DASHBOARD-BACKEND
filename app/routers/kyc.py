"""KYC Analytics — thin HTTP shell. See docs/architecture/three-layer-refactor.md §5.

Every route goes through the shared Redis cache (`kyc_*` keys); previously
none did.
"""
from fastapi import APIRouter

from app.core.cache import cached_endpoint
from app.services import kyc as svc

router = APIRouter()


@router.get("/summary")
def kyc_summary():
    """Aggregate summary endpoint for KycPage.jsx."""
    return cached_endpoint("kyc_summary", svc.summary)


@router.get("/kpis")
def kyc_kpis():
    """KPIs: total users, total KYC, KYC rate, not started."""
    return cached_endpoint("kyc_kpis", svc.kpis)


@router.get("/monthly-signups")
def monthly_signups():
    """Monthly sign-up counts."""
    return cached_endpoint("kyc_monthly_signups", svc.monthly_signups)


@router.get("/monthly-kyc")
def monthly_kyc():
    """Monthly KYC application counts."""
    return cached_endpoint("kyc_monthly_kyc", svc.monthly_kyc)


@router.get("/monthly-conversion")
def monthly_conversion():
    """Monthly sign-ups vs KYC for conversion table."""
    return cached_endpoint("kyc_monthly_conversion", svc.monthly_conversion)
