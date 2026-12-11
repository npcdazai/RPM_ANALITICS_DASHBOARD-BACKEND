"""Dropoff — SQL only. See docs/architecture/three-layer-refactor.md §5.

Optional IST range (N12, 11-Dec-2026): journeys STARTED in [d0, d1]
(journey_workflows.workflow_started_at — same IST day as created_at on every
row, and indexed). Step rows follow their journey.
"""
from app.core.database import run_query
from app.repositories import _date_scope as ds


_SQL_COMBINED = """
    SELECT
        COALESCE(drop_off_step, 'Completed / Active') AS drop_step,
        COALESCE(current_step, 'Unknown') AS cur_step,
        COALESCE(overall_status, 'Unknown') AS status,
        COUNT(*) AS cnt
    FROM journey_workflows
    GROUP BY 1, 2, 3
"""

_SQL_TIME_ANALYSIS_FILTERED = """
    SELECT COALESCE(current_step, 'Unknown') AS step,
           AVG(total_time_spent_seconds) AS avg_time,
           PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY total_time_spent_seconds) AS median_time,
           COUNT(*) AS cnt
    FROM journey_workflows
    WHERE total_time_spent_seconds IS NOT NULL AND total_time_spent_seconds > 0
      AND LOWER(COALESCE(current_step, '')) NOT LIKE '%mpin%'
    GROUP BY 1
    HAVING COUNT(*) > 50
    ORDER BY avg_time DESC
    LIMIT 15
"""

_SQL_STEP_COMPLETION_FILTERED = """
    SELECT step_name,
           COUNT(*) AS total,
           COUNT(CASE WHEN status = 'completed' THEN 1 END) AS completed,
           COUNT(CASE WHEN status = 'failed' THEN 1 END) AS failed
    FROM journey_workflow_steps
    WHERE LOWER(step_name) NOT LIKE '%mpin%'
    GROUP BY step_name
    HAVING COUNT(*) > 100
    ORDER BY total DESC
    LIMIT 20
"""

_SQL_DROPOFF_STEPS = """
    SELECT COALESCE(drop_off_step, 'Completed / Active') AS step, COUNT(*) AS cnt
    FROM journey_workflows
    WHERE LOWER(COALESCE(drop_off_step, '')) NOT LIKE '%mpin%'
    GROUP BY 1 ORDER BY cnt DESC
"""

_SQL_CURRENT_STEPS = """
    SELECT COALESCE(current_step, 'Unknown') AS step, COUNT(*) AS cnt
    FROM journey_workflows
    WHERE LOWER(COALESCE(current_step, '')) NOT LIKE '%mpin%'
    GROUP BY 1 ORDER BY cnt DESC
"""

_SQL_WORKFLOW_STATUS = """
    SELECT COALESCE(overall_status, 'Unknown') AS status, COUNT(*) AS cnt
    FROM journey_workflows GROUP BY 1 ORDER BY cnt DESC
"""

_SQL_TIME_ANALYSIS = """
    SELECT COALESCE(current_step, 'Unknown') AS step,
           AVG(total_time_spent_seconds) AS avg_time,
           PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY total_time_spent_seconds) AS median_time,
           COUNT(*) AS cnt
    FROM journey_workflows
    WHERE total_time_spent_seconds IS NOT NULL AND total_time_spent_seconds > 0
    GROUP BY 1 HAVING COUNT(*) > 50 ORDER BY avg_time DESC LIMIT 15
"""

_SQL_STEP_COMPLETION = """
    SELECT step_name, COUNT(*) AS total,
           COUNT(CASE WHEN status = 'completed' THEN 1 END) AS completed,
           COUNT(CASE WHEN status = 'failed' THEN 1 END) AS failed
    FROM journey_workflow_steps
    GROUP BY step_name HAVING COUNT(*) > 100 ORDER BY total DESC LIMIT 20
"""

_SQL_KPI = """
    SELECT COALESCE(drop_off_step, 'Completed / Active') AS step,
           COALESCE(overall_status, 'Unknown') AS status,
           COUNT(*) AS cnt
    FROM journey_workflows GROUP BY 1, 2
"""


_WF = "journey_workflows"
_STEPS = "journey_workflow_steps"
_WF_RANGE = ds.table_range(_WF, "workflow_started_at")
_STEPS_RANGE = ("SELECT s.* FROM journey_workflow_steps s JOIN journey_workflows w USING (workflow_id) "
                "WHERE " + ds.RANGE.format(col="w.workflow_started_at"))


def _run(sql: str, d0=None, d1=None, table: str = _WF) -> list[dict]:
    """All history when no range; else the same SQL over the journeys started in it."""
    if d1 is None:
        return run_query(sql)
    sub = _STEPS_RANGE if table == _STEPS else _WF_RANGE
    return run_query(ds.scoped(sql, table, sub), ds.params(d0, d1))


def fetch_combined(d0=None, d1=None) -> list[dict]:
    return _run(_SQL_COMBINED, d0, d1)


def fetch_time_analysis_filtered(d0=None, d1=None) -> list[dict]:
    return _run(_SQL_TIME_ANALYSIS_FILTERED, d0, d1)


def fetch_step_completion_filtered(d0=None, d1=None) -> list[dict]:
    return _run(_SQL_STEP_COMPLETION_FILTERED, d0, d1, _STEPS)


def fetch_dropoff_steps(d0=None, d1=None) -> list[dict]:
    return _run(_SQL_DROPOFF_STEPS, d0, d1)


def fetch_current_steps(d0=None, d1=None) -> list[dict]:
    return _run(_SQL_CURRENT_STEPS, d0, d1)


def fetch_workflow_status(d0=None, d1=None) -> list[dict]:
    return _run(_SQL_WORKFLOW_STATUS, d0, d1)


def fetch_time_analysis(d0=None, d1=None) -> list[dict]:
    return _run(_SQL_TIME_ANALYSIS, d0, d1)


def fetch_step_completion(d0=None, d1=None) -> list[dict]:
    return _run(_SQL_STEP_COMPLETION, d0, d1, _STEPS)


def fetch_kpi_rows(d0=None, d1=None) -> list[dict]:
    return _run(_SQL_KPI, d0, d1)
