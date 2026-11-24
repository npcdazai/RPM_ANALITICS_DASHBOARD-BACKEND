"""Rejections — SQL only. See docs/architecture/three-layer-refactor.md §5.

F-string SQL: every fetch_* here takes an already-interpolated date clause
`d` (e.g. "AND created_at >= '2026-10-01'::date AND created_at < ...") built
by `_date_clause` in services/. Repo keeps the f-string template; caller
MUST ensure the date values were sanitized through `clean_date_range`.
"""
from app.core.database import run_query
from app.repositories import rollups


def fetch_reasons(d: str, limit: int = 15) -> list[dict]:
    """Top rejection reasons, filtered by the pre-built date clause `d`."""
    return run_query(f"""
        SELECT COALESCE(NULLIF(TRIM(rejection_reason), ''), 'Unspecified') AS reason,
               COUNT(*) AS cnt
        FROM journey_workflows
        WHERE is_rejected = true {d}
        GROUP BY 1 ORDER BY cnt DESC
        LIMIT {limit}
    """)


def fetch_by_entity(d: str) -> list[dict]:
    return run_query(f"""
        SELECT COALESCE(NULLIF(TRIM(rejected_by), ''), 'Unspecified') AS entity,
               COUNT(*) AS cnt
        FROM journey_workflows
        WHERE is_rejected = true {d}
        GROUP BY 1 ORDER BY cnt DESC
        LIMIT 15
    """)


def fetch_by_stage(d: str) -> list[dict]:
    return run_query(f"""
        SELECT COALESCE(NULLIF(TRIM(current_step), ''), 'Unknown') AS stage,
               COUNT(*) AS cnt
        FROM journey_workflows
        WHERE is_rejected = true {d}
        GROUP BY 1 ORDER BY cnt DESC
        LIMIT 15
    """)


def fetch_monthly(d: str, date_from=None, date_to=None) -> list[dict]:
    """`d` is the pre-built clause for the live query; `date_from`/`date_to`
    are the same validated dates, used to answer from the rollup when ready."""
    rows = rollups.workflows_monthly(date_from, date_to)
    if rows is not None:
        return rows
    return run_query(f"""
        SELECT TO_CHAR(created_at, 'YYYY-MM') AS month,
               COUNT(*) AS total,
               COUNT(*) FILTER (WHERE is_rejected = true) AS rejected
        FROM journey_workflows
        WHERE created_at IS NOT NULL {d}
        GROUP BY 1 ORDER BY 1
    """)


def fetch_kpi_row(d: str) -> dict:
    return run_query(f"""
        SELECT
            COUNT(*)                                        AS total,
            COUNT(*) FILTER (WHERE is_rejected = true)      AS rejected,
            COUNT(DISTINCT NULLIF(TRIM(rejection_reason), ''))
                FILTER (WHERE is_rejected = true)           AS distinct_reasons,
            COUNT(DISTINCT NULLIF(TRIM(rejected_by), ''))
                FILTER (WHERE is_rejected = true)           AS distinct_entities
        FROM journey_workflows
        WHERE 1=1 {d}
    """)[0]
