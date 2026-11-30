"""Credit — SQL only. See docs/architecture/three-layer-refactor.md §5."""
from app.core.database import run_query
from app.repositories import rollups


def _rollup_or_live(rows, sql: str):
    """Rollup rows when the rollup is ready, else the original live query."""
    return rows if rows is not None else run_query(sql)


_SQL_SCORE_HISTOGRAM = """
    SELECT
        CASE
            WHEN score < 300 THEN '0-300'
            WHEN score < 400 THEN '300-400'
            WHEN score < 500 THEN '400-500'
            WHEN score < 600 THEN '500-600'
            WHEN score < 700 THEN '600-700'
            WHEN score < 800 THEN '700-800'
            WHEN score < 900 THEN '800-900'
            ELSE '900+'
        END AS range,
        COUNT(*) AS count
    FROM kyc_credit_scores
    WHERE score IS NOT NULL AND score > 0
    GROUP BY 1
"""

_SQL_SCORES = """
    SELECT score, bureau,
           -- TODO(schema): kyc_credit_scores has no verification_status/status columns; return NULL to preserve response shape
           NULL AS verification_status, NULL AS status,
           TO_CHAR(fetched_at, 'YYYY-MM') AS month
    FROM kyc_credit_scores
    WHERE score IS NOT NULL AND score > 0
"""

_SQL_BUREAU_DISTRIBUTION = """
    SELECT COALESCE(bureau, 'Unknown') AS bureau, COUNT(*) AS cnt
    FROM kyc_credit_scores
    GROUP BY 1 ORDER BY cnt DESC
"""

# TODO(schema): kyc_credit_scores has no verification_status column;
# collapse to a single 'Unknown' bucket to preserve the response shape.
_SQL_VERIFICATION_STATUS = """
    SELECT 'Unknown' AS status, COUNT(*) AS cnt
    FROM kyc_credit_scores
    GROUP BY 1 ORDER BY cnt DESC
"""

_SQL_STATS = """
    SELECT COUNT(*) AS total,
           AVG(score) AS avg_score,
           PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY score) AS median_score,
           COUNT(CASE WHEN score >= 700 THEN 1 END) AS good_count
    FROM kyc_credit_scores
    WHERE score IS NOT NULL AND score > 0
"""

_SQL_BUREAU_TOTAL = "SELECT COUNT(*) AS cnt FROM kyc_credit_scores"

_SQL_SCORE_BUCKETS = """
    SELECT
        CASE
            WHEN score < 300 THEN '<300'
            WHEN score < 500 THEN '300-500'
            WHEN score < 650 THEN '500-650'
            WHEN score < 700 THEN '650-700'
            WHEN score < 750 THEN '700-750'
            WHEN score < 800 THEN '750-800'
            WHEN score < 900 THEN '800-900'
            ELSE '900+'
        END AS bucket,
        COUNT(*) AS cnt
    FROM kyc_credit_scores
    WHERE score IS NOT NULL AND score > 0
    GROUP BY 1
"""

_SQL_MONTHLY_TREND = """
    SELECT TO_CHAR(fetched_at, 'YYYY-MM') AS month,
           COUNT(*) AS cnt,
           AVG(score) AS avg_score
    FROM kyc_credit_scores
    WHERE score IS NOT NULL AND score > 0 AND fetched_at IS NOT NULL
    GROUP BY 1 ORDER BY 1
"""

_SQL_MONTHLY_QUALITY = """
    SELECT TO_CHAR(fetched_at, 'YYYY-MM') AS month,
           COUNT(CASE WHEN score >= 700 THEN 1 END) AS good,
           COUNT(CASE WHEN score < 700 THEN 1 END) AS below
    FROM kyc_credit_scores
    WHERE score IS NOT NULL AND score > 0 AND fetched_at IS NOT NULL
    GROUP BY 1 ORDER BY 1
"""

_SQL_BUREAU_SCORES = """
    SELECT bureau,
           AVG(score) AS avg_score,
           PERCENTILE_CONT(0.25) WITHIN GROUP (ORDER BY score) AS q1,
           PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY score) AS median,
           PERCENTILE_CONT(0.75) WITHIN GROUP (ORDER BY score) AS q3,
           MIN(score) AS min_score,
           MAX(score) AS max_score,
           COUNT(*) AS cnt
    FROM kyc_credit_scores
    WHERE score IS NOT NULL AND score > 0 AND bureau IS NOT NULL
    GROUP BY bureau
    ORDER BY cnt DESC
    LIMIT 5
"""


def fetch_score_histogram() -> list[dict]:
    return run_query(_SQL_SCORE_HISTOGRAM)


def fetch_scores() -> list[dict]:
    return run_query(_SQL_SCORES)


def fetch_bureau_distribution() -> list[dict]:
    return run_query(_SQL_BUREAU_DISTRIBUTION)


def fetch_verification_status() -> list[dict]:
    return run_query(_SQL_VERIFICATION_STATUS)


def fetch_stats() -> dict:
    return run_query(_SQL_STATS)[0]


def fetch_bureau_total() -> int:
    t = rollups.headline_totals()
    return t["bureau"] if t else run_query(_SQL_BUREAU_TOTAL)[0]["cnt"]


def fetch_score_buckets() -> list[dict]:
    return run_query(_SQL_SCORE_BUCKETS)


def fetch_monthly_trend() -> list[dict]:
    return _rollup_or_live(rollups.credit_monthly_trend(), _SQL_MONTHLY_TREND)


def fetch_monthly_quality() -> list[dict]:
    return _rollup_or_live(rollups.credit_monthly_quality(), _SQL_MONTHLY_QUALITY)


def fetch_bureau_scores() -> list[dict]:
    return run_query(_SQL_BUREAU_SCORES)
