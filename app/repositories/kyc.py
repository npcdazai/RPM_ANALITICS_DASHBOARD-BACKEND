"""KYC — SQL only. See docs/architecture/three-layer-refactor.md §5."""
from app.core.database import run_query


_SQL_MONTHLY_SIGNUPS = """
    SELECT TO_CHAR(created_at, 'YYYY-MM') AS month, COUNT(*) AS cnt
    FROM core_users
    WHERE created_at IS NOT NULL
    GROUP BY 1 ORDER BY 1
"""

_SQL_MONTHLY_KYC = """
    SELECT TO_CHAR(created_at, 'YYYY-MM') AS month, COUNT(*) AS cnt
    FROM kyc_profiles
    WHERE created_at IS NOT NULL
    GROUP BY 1 ORDER BY 1
"""

_SQL_TOTAL_USERS = "SELECT COUNT(*) AS cnt FROM core_users"
_SQL_TOTAL_KYC = "SELECT COUNT(*) AS cnt FROM kyc_profiles"


def fetch_monthly_signups() -> list[dict]:
    return run_query(_SQL_MONTHLY_SIGNUPS)


def fetch_monthly_kyc() -> list[dict]:
    return run_query(_SQL_MONTHLY_KYC)


def fetch_total_users() -> int:
    return run_query(_SQL_TOTAL_USERS)[0]["cnt"]


def fetch_total_kyc() -> int:
    return run_query(_SQL_TOTAL_KYC)[0]["cnt"]
