"""UTM — SQL only. See docs/architecture/three-layer-refactor.md §5."""
from app.core.database import run_query
from app.repositories import rollups
from app.services._sql.disbursed import LOAN_STATUS_SQL

# N12 (11-Dec-2026): optional IST range on the journey start; NULL bounds = all history
RANGE_W = ("(%(d0)s::date IS NULL OR w.created_at >= %(d0)s::date) "
           "AND (%(d1)s::date IS NULL OR w.created_at < %(d1)s::date + 1)")
_IN_RANGE = f"EXISTS (SELECT 1 FROM journey_workflows w WHERE w.workflow_id = journey_workflow_utm.workflow_id AND {RANGE_W})"


_SQL_SOURCES = f"""
    SELECT COALESCE(NULLIF(TRIM(utm_source), ''), 'Direct / Unknown') AS source,
           COUNT(*) AS cnt
    FROM journey_workflow_utm
    WHERE {_IN_RANGE}
    GROUP BY 1 ORDER BY cnt DESC
"""

_SQL_MEDIUMS = f"""
    SELECT COALESCE(NULLIF(TRIM(utm_medium), ''), 'Unknown') AS medium,
           COUNT(*) AS cnt
    FROM journey_workflow_utm
    WHERE utm_medium IS NOT NULL AND TRIM(utm_medium) != '' AND {_IN_RANGE}
    GROUP BY 1 ORDER BY cnt DESC
    LIMIT 15
"""

_SQL_CAMPAIGNS = f"""
    SELECT COALESCE(NULLIF(TRIM(utm_campaign), ''), 'No Campaign') AS campaign,
           COALESCE(NULLIF(TRIM(utm_source), ''), 'Unknown') AS source,
           COUNT(*) AS cnt
    FROM journey_workflow_utm
    WHERE utm_campaign IS NOT NULL AND TRIM(utm_campaign) != '' AND {_IN_RANGE}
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

_SQL_SOURCE_FUNNEL = f"""
    SELECT
        COALESCE(NULLIF(TRIM(u.utm_source), ''), 'Direct') AS source,
        COUNT(DISTINCT w.user_id) AS signups,
        COUNT(DISTINCT CASE WHEN w.overall_status IN ('completed', 'in_progress')
                            THEN w.user_id END) AS active,
        -- N12 (11-Dec-2026): journeys whose application has a DISBURSED loan (completed disbursal AND
        -- loan active/closed/overdue). journey_workflows.loan_id is never filled (0 of 35k rows since
        -- 1-Dec), so the old distinct-loan_id count was always 0; loans hang off application_id.
        COUNT(*) FILTER (WHERE EXISTS (
            SELECT 1 FROM lending_loans l JOIN lending_loan_disbursements d
                     ON d.loan_id = l.loan_id AND d.status = 'completed'
            WHERE l.application_id = w.application_id AND l.status IN {LOAN_STATUS_SQL})) AS loans
    FROM journey_workflow_utm u
    JOIN journey_workflows w ON u.workflow_id = w.workflow_id
    WHERE {RANGE_W}
    GROUP BY 1
    ORDER BY signups DESC
    LIMIT 10
"""


def _p(d0, d1) -> dict:
    return {"d0": d0, "d1": d1}


def fetch_sources(d0=None, d1=None) -> list[dict]:
    return run_query(_SQL_SOURCES, _p(d0, d1))


def fetch_mediums(d0=None, d1=None) -> list[dict]:
    return run_query(_SQL_MEDIUMS, _p(d0, d1))


def fetch_campaigns(d0=None, d1=None) -> list[dict]:
    return run_query(_SQL_CAMPAIGNS, _p(d0, d1))


def fetch_monthly_source() -> list[dict]:
    rows = rollups.utm_monthly_source()
    return rows if rows is not None else run_query(_SQL_MONTHLY_SOURCE)


def fetch_source_funnel(d0=None, d1=None) -> list[dict]:
    return run_query(_SQL_SOURCE_FUNNEL, _p(d0, d1))
