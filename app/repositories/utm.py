"""UTM — SQL only. See docs/architecture/three-layer-refactor.md §5."""
from app.core.database import run_query
from app.repositories import rollups


_SQL_SOURCES = """
    SELECT COALESCE(NULLIF(TRIM(utm_source), ''), 'Direct / Unknown') AS source,
           COUNT(*) AS cnt
    FROM journey_workflow_utm
    GROUP BY 1 ORDER BY cnt DESC
"""

_SQL_MEDIUMS = """
    SELECT COALESCE(NULLIF(TRIM(utm_medium), ''), 'Unknown') AS medium,
           COUNT(*) AS cnt
    FROM journey_workflow_utm
    WHERE utm_medium IS NOT NULL AND TRIM(utm_medium) != ''
    GROUP BY 1 ORDER BY cnt DESC
    LIMIT 15
"""

_SQL_CAMPAIGNS = """
    SELECT COALESCE(NULLIF(TRIM(utm_campaign), ''), 'No Campaign') AS campaign,
           COALESCE(NULLIF(TRIM(utm_source), ''), 'Unknown') AS source,
           COUNT(*) AS cnt
    FROM journey_workflow_utm
    WHERE utm_campaign IS NOT NULL AND TRIM(utm_campaign) != ''
    GROUP BY 1, 2 ORDER BY cnt DESC
    LIMIT 30
"""

_SQL_MONTHLY_SOURCE = """
    SELECT TO_CHAR(utm_timestamp, 'YYYY-MM') AS month,
           COALESCE(NULLIF(TRIM(utm_source), ''), 'Direct') AS source,
           COUNT(*) AS cnt
    FROM journey_workflow_utm
    WHERE utm_timestamp IS NOT NULL
    GROUP BY 1, 2 ORDER BY 1
"""

_SQL_SOURCE_FUNNEL = """
    SELECT
        COALESCE(NULLIF(TRIM(u.utm_source), ''), 'Direct') AS source,
        COUNT(DISTINCT w.user_id) AS signups,
        COUNT(DISTINCT CASE WHEN w.overall_status IN ('completed', 'in_progress')
                            THEN w.user_id END) AS active,
        COUNT(DISTINCT w.loan_id) AS loans
    FROM journey_workflow_utm u
    JOIN journey_workflows w ON u.workflow_id = w.workflow_id
    GROUP BY 1
    ORDER BY signups DESC
    LIMIT 10
"""


def fetch_sources() -> list[dict]:
    return run_query(_SQL_SOURCES)


def fetch_mediums() -> list[dict]:
    return run_query(_SQL_MEDIUMS)


def fetch_campaigns() -> list[dict]:
    return run_query(_SQL_CAMPAIGNS)


def fetch_monthly_source() -> list[dict]:
    rows = rollups.utm_monthly_source()
    return rows if rows is not None else run_query(_SQL_MONTHLY_SOURCE)


def fetch_source_funnel() -> list[dict]:
    return run_query(_SQL_SOURCE_FUNNEL)
