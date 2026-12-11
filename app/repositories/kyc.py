"""KYC — SQL only. See docs/architecture/three-layer-refactor.md §5."""
from app.core.database import run_query
from app.repositories import rollups


def _rollup_or_live(rows, sql: str):
    """Rollup rows when the rollup is ready, else the original live query."""
    return rows if rows is not None else run_query(sql)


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
    return _rollup_or_live(rollups.monthly_count("signups"), _SQL_MONTHLY_SIGNUPS)


def fetch_monthly_kyc() -> list[dict]:
    return _rollup_or_live(rollups.monthly_count("kyc_profiles"), _SQL_MONTHLY_KYC)


def fetch_total_users() -> int:
    t = rollups.headline_totals()
    return t["signups"] if t else run_query(_SQL_TOTAL_USERS)[0]["cnt"]


def fetch_user_kyc_totals() -> tuple[int, int]:
    """(total users, total KYC) from ONE headline query (same snapshot)."""
    t = rollups.headline_totals()
    if t:
        return t["signups"], t["kyc"]
    return run_query(_SQL_TOTAL_USERS)[0]["cnt"], run_query(_SQL_TOTAL_KYC)[0]["cnt"]


def fetch_total_kyc() -> int:
    t = rollups.headline_totals()
    return t["kyc"] if t else run_query(_SQL_TOTAL_KYC)[0]["cnt"]


def fetch_range_totals(d0, d1) -> tuple[int, int]:
    """N12 (11-Dec-2026): (users signed up, KYC profiles created) on IST days [d0, d1]."""
    r = run_query("""
        SELECT (SELECT COUNT(*) FROM core_users
                 WHERE created_at >= %(d0)s::date AND created_at < %(d1)s::date + 1) AS users,
               (SELECT COUNT(*) FROM kyc_profiles
                 WHERE created_at >= %(d0)s::date AND created_at < %(d1)s::date + 1) AS kyc""",
                  {"d0": d0, "d1": d1})[0]
    return int(r["users"]), int(r["kyc"])
