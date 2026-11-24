"""BRE — SQL only. See docs/architecture/three-layer-refactor.md §5.

Note on duplicates:
  * `_SQL_MONTHLY_TREND` is used by BOTH /monthly-trend (plain) and /summary
    (which adds `approval_rate` on top). One SQL, two call sites — the
    service wraps a FRESH _serialize() per call to keep the derived key
    from leaking into /monthly-trend's output.
  * `_SQL_PROCESSING_TIME_TREND_SUMMARY` and `_SQL_PROCESSING_TIME_TREND` are
    kept as separate constants: the former aliases AVG as `avg_time` (what
    /summary ships), the latter as `avg_processing_time` (what the dedicated
    endpoint ships). Preserved verbatim to avoid changing payload shape.
"""
from app.core.database import run_query
from app.repositories import rollups


def _rollup_or_live(rows, sql: str):
    """Rollup rows when the rollup is ready, else the original live query."""
    return rows if rows is not None else run_query(sql)


_SQL_KPIS = """
    SELECT COUNT(*) AS total,
           COUNT(CASE WHEN decision_status = 'approved' THEN 1 END) AS approved,
           COUNT(CASE WHEN decision_status = 'rejected' THEN 1 END) AS rejected,
           SUM(CASE WHEN decision_manual_review_required = true THEN 1 ELSE 0 END) AS manual_review,
           AVG(processing_time_ms) AS avg_processing,
           AVG(CASE WHEN assigned_limit > 0 THEN assigned_limit END) AS avg_limit,
           AVG(red_flags_count) AS avg_red_flags
    FROM lending_loan_bre_evaluations
"""

_SQL_DECISION_STATUS = """
    SELECT COALESCE(decision_status, 'unknown') AS status, COUNT(*) AS cnt
    FROM lending_loan_bre_evaluations
    GROUP BY 1 ORDER BY cnt DESC
"""

_SQL_REJECTION_REASONS = """
    SELECT COALESCE(decision_reason, 'No Reason') AS reason, COUNT(*) AS cnt
    FROM lending_loan_bre_evaluations
    WHERE decision_status = 'rejected'
      AND decision_reason IS NOT NULL AND TRIM(decision_reason) != ''
    GROUP BY 1 ORDER BY cnt DESC
    LIMIT 10
"""

_SQL_LIMIT_RAW = """
    SELECT assigned_limit
    FROM lending_loan_bre_evaluations
    WHERE assigned_limit IS NOT NULL AND assigned_limit > 0
"""

_SQL_LIMIT_BUCKETS = """
    SELECT
        CASE
            WHEN assigned_limit < 5000 THEN '<5K'
            WHEN assigned_limit < 10000 THEN '5-10K'
            WHEN assigned_limit < 20000 THEN '10-20K'
            WHEN assigned_limit < 50000 THEN '20-50K'
            WHEN assigned_limit < 100000 THEN '50-100K'
            ELSE '100K+'
        END AS bucket,
        COUNT(*) AS count
    FROM lending_loan_bre_evaluations
    WHERE assigned_limit IS NOT NULL AND assigned_limit > 0
    GROUP BY 1
"""

_SQL_PROCESSING_TIME_RAW = """
    SELECT processing_time_ms
    FROM lending_loan_bre_evaluations
    WHERE processing_time_ms IS NOT NULL AND processing_time_ms > 0
"""

_SQL_PROCESSING_TIME_BUCKETS = """
    SELECT
        CASE
            WHEN processing_time_ms < 100 THEN '<100ms'
            WHEN processing_time_ms < 500 THEN '100-500ms'
            WHEN processing_time_ms < 1000 THEN '500ms-1s'
            WHEN processing_time_ms < 5000 THEN '1-5s'
            WHEN processing_time_ms < 10000 THEN '5-10s'
            ELSE '10s+'
        END AS bucket,
        COUNT(*) AS count
    FROM lending_loan_bre_evaluations
    WHERE processing_time_ms IS NOT NULL AND processing_time_ms > 0
    GROUP BY 1
"""

_SQL_RULES_SUMMARY = """
    SELECT decision_status,
           AVG(rules_passed) AS avg_passed,
           AVG(rules_failed) AS avg_failed,
           AVG(red_flags_count) AS avg_red_flags,
           COUNT(*) AS cnt
    FROM lending_loan_bre_evaluations
    WHERE decision_status IS NOT NULL
    GROUP BY decision_status
    ORDER BY cnt DESC
"""

_SQL_RED_FLAGS_DISTRIBUTION = """
    SELECT red_flags_count, COUNT(*) AS cnt
    FROM lending_loan_bre_evaluations
    WHERE red_flags_count IS NOT NULL
    GROUP BY red_flags_count
    ORDER BY red_flags_count
    LIMIT 10
"""

_SQL_PRODUCT_DISTRIBUTION = """
    SELECT COALESCE(product_used, 'Unknown') AS product, COUNT(*) AS cnt
    FROM lending_loan_bre_evaluations
    WHERE product_used IS NOT NULL AND TRIM(product_used) != ''
    GROUP BY 1 ORDER BY cnt DESC
    LIMIT 8
"""

_SQL_LENDER_DISTRIBUTION = """
    SELECT COALESCE(lender_used, 'Unknown') AS lender, COUNT(*) AS cnt
    FROM lending_loan_bre_evaluations
    WHERE lender_used IS NOT NULL AND TRIM(lender_used) != ''
    GROUP BY 1 ORDER BY cnt DESC
    LIMIT 8
"""

_SQL_MONTHLY_TREND = """
    SELECT TO_CHAR(evaluation_date, 'YYYY-MM') AS month,
           COUNT(*) AS total,
           COUNT(CASE WHEN decision_status = 'approved' THEN 1 END) AS approved,
           COUNT(CASE WHEN decision_status = 'rejected' THEN 1 END) AS rejected
    FROM lending_loan_bre_evaluations
    WHERE evaluation_date IS NOT NULL
    GROUP BY 1 ORDER BY 1
"""

# For /summary — aliases AVG as avg_time (not avg_processing_time).
_SQL_PROCESSING_TIME_TREND_SUMMARY = """
    SELECT TO_CHAR(evaluation_date, 'YYYY-MM') AS month,
           AVG(processing_time_ms) AS avg_time
    FROM lending_loan_bre_evaluations
    WHERE evaluation_date IS NOT NULL
      AND processing_time_ms IS NOT NULL AND processing_time_ms > 0
    GROUP BY 1 ORDER BY 1
"""

# For /processing-time-trend — aliases AVG as avg_processing_time.
_SQL_PROCESSING_TIME_TREND = """
    SELECT TO_CHAR(evaluation_date, 'YYYY-MM') AS month,
           AVG(processing_time_ms) AS avg_processing_time
    FROM lending_loan_bre_evaluations
    WHERE evaluation_date IS NOT NULL
      AND processing_time_ms IS NOT NULL AND processing_time_ms > 0
    GROUP BY 1 ORDER BY 1
"""

_SQL_AVG_RULES_PASSED = "SELECT AVG(rules_passed) AS v FROM lending_loan_bre_evaluations"
_SQL_AVG_RULES_FAILED = "SELECT AVG(rules_failed) AS v FROM lending_loan_bre_evaluations"


def fetch_kpis_row() -> dict:
    return run_query(_SQL_KPIS)[0]


def fetch_decision_status() -> list[dict]:
    return run_query(_SQL_DECISION_STATUS)


def fetch_rejection_reasons() -> list[dict]:
    return run_query(_SQL_REJECTION_REASONS)


def fetch_limit_raw() -> list[dict]:
    return run_query(_SQL_LIMIT_RAW)


def fetch_limit_buckets() -> list[dict]:
    return run_query(_SQL_LIMIT_BUCKETS)


def fetch_processing_time_raw() -> list[dict]:
    return run_query(_SQL_PROCESSING_TIME_RAW)


def fetch_processing_time_buckets() -> list[dict]:
    return run_query(_SQL_PROCESSING_TIME_BUCKETS)


def fetch_rules_summary() -> list[dict]:
    return run_query(_SQL_RULES_SUMMARY)


def fetch_red_flags_distribution() -> list[dict]:
    return run_query(_SQL_RED_FLAGS_DISTRIBUTION)


def fetch_product_distribution() -> list[dict]:
    return run_query(_SQL_PRODUCT_DISTRIBUTION)


def fetch_lender_distribution() -> list[dict]:
    return run_query(_SQL_LENDER_DISTRIBUTION)


def fetch_monthly_trend() -> list[dict]:
    return _rollup_or_live(rollups.bre_monthly_trend(), _SQL_MONTHLY_TREND)


def fetch_processing_time_trend_summary() -> list[dict]:
    return _rollup_or_live(rollups.bre_processing_trend("avg_time"),
                           _SQL_PROCESSING_TIME_TREND_SUMMARY)


def fetch_processing_time_trend() -> list[dict]:
    return _rollup_or_live(rollups.bre_processing_trend("avg_processing_time"),
                           _SQL_PROCESSING_TIME_TREND)


def fetch_avg_rules_passed() -> float:
    return float(run_query(_SQL_AVG_RULES_PASSED)[0]["v"] or 0)


def fetch_avg_rules_failed() -> float:
    return float(run_query(_SQL_AVG_RULES_FAILED)[0]["v"] or 0)
