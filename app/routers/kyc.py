"""KYC Analytics — thin HTTP shell. See docs/architecture/three-layer-refactor.md §5."""
from fastapi import APIRouter

from app.services import kyc as svc

router = APIRouter()


@router.get("/summary")
def kyc_summary():
    """Aggregate summary endpoint for KycPage.jsx."""
    return svc.summary()


@router.get("/kpis")
def kyc_kpis():
    """KPIs: total users, total KYC, KYC rate, not started."""
    return svc.kpis()


@router.get("/monthly-signups")
def monthly_signups():
    """Monthly sign-up counts."""
    return svc.monthly_signups()


@router.get("/monthly-kyc")
def monthly_kyc():
    """Monthly KYC application counts."""
    return svc.monthly_kyc()


@router.get("/monthly-conversion")
def monthly_conversion():
    """Monthly sign-ups vs KYC for conversion table."""
    return svc.monthly_conversion()
