"""Dropoff — SQL only. See docs/architecture/three-layer-refactor.md §5."""
from app.core.database import run_query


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


def fetch_combined() -> list[dict]:
    return run_query(_SQL_COMBINED)


def fetch_time_analysis_filtered() -> list[dict]:
    return run_query(_SQL_TIME_ANALYSIS_FILTERED)


def fetch_step_completion_filtered() -> list[dict]:
    return run_query(_SQL_STEP_COMPLETION_FILTERED)


def fetch_dropoff_steps() -> list[dict]:
    return run_query(_SQL_DROPOFF_STEPS)


def fetch_current_steps() -> list[dict]:
    return run_query(_SQL_CURRENT_STEPS)


def fetch_workflow_status() -> list[dict]:
    return run_query(_SQL_WORKFLOW_STATUS)


def fetch_time_analysis() -> list[dict]:
    return run_query(_SQL_TIME_ANALYSIS)


def fetch_step_completion() -> list[dict]:
    return run_query(_SQL_STEP_COMPLETION)


def fetch_kpi_rows() -> list[dict]:
    return run_query(_SQL_KPI)
