"""Signups — SQL only. See docs/architecture/three-layer-refactor.md §5.

Rules observed here:
  * Module-level `_SQL_*` constants + thin `fetch_*` functions.
  * Returns raw psycopg2 rows (dates/Decimals intact). Serialization is a
    payload-shape concern and lives in app/services/signups.py.
  * No caching, no HTTPException, no datetime.* — those belong one layer up.
"""
from app.core.database import run_query
from app.repositories import rollups


def _rollup_or_live(rows, sql: str):
    """Rollup rows when the rollup is ready, else the original live query."""
    return rows if rows is not None else run_query(sql)


_SQL_MONTHLY = """
    SELECT TO_CHAR(created_at, 'YYYY-MM') AS month, COUNT(*) AS cnt
    FROM core_users
    WHERE created_at IS NOT NULL
    GROUP BY 1 ORDER BY 1
"""

_SQL_DAILY_90D = """
    SELECT created_at::date AS day, COUNT(*) AS cnt
    FROM core_users
    WHERE created_at >= CURRENT_DATE - INTERVAL '90 days'
    GROUP BY 1 ORDER BY 1
"""

_SQL_SOURCES_TOP10 = """
    SELECT COALESCE(NULLIF(TRIM(utm_source), ''), 'Direct / Unknown') AS source,
           COUNT(*) AS cnt
    FROM journey_workflow_utm
    GROUP BY 1 ORDER BY cnt DESC
    LIMIT 10
"""


def fetch_monthly() -> list[dict]:
    return _rollup_or_live(rollups.monthly_count("signups"), _SQL_MONTHLY)


def fetch_daily_90d() -> list[dict]:
    return _rollup_or_live(rollups.daily_count_since("signups", 90), _SQL_DAILY_90D)


_SQL_DAILY_SINCE = """
    SELECT (created_at AT TIME ZONE 'Asia/Kolkata')::date AS day, COUNT(*) AS cnt
    FROM core_users
    WHERE created_at >= (%(d0)s::date)::timestamp AT TIME ZONE 'Asia/Kolkata'
    GROUP BY 1 ORDER BY 1
"""


def fetch_daily_since(d0) -> list[dict]:
    """Daily sign-ups (core_users, IST days) from d0 to now."""
    from app.utils.dates import today_ist
    rows = rollups.daily_count_since("signups", (today_ist() - d0).days)
    return rows if rows is not None else run_query(_SQL_DAILY_SINCE, {"d0": d0})


def fetch_sources_top10() -> list[dict]:
    return run_query(_SQL_SOURCES_TOP10)
