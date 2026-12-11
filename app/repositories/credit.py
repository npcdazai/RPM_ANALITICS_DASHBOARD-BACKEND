"""Credit — SQL only. See docs/architecture/three-layer-refactor.md §5.

Optional IST range (N12, 11-Dec-2026): bureau pulls FETCHED in [d0, d1]
(kyc_credit_scores.fetched_at, the pull time; filled on every row, indexed —
the same column the monthly trend already buckets by). A range always runs
live (the rollups are all-history).
"""
from app.core.database import run_query
from app.repositories import _date_scope as ds
from app.repositories import rollups

_T = "kyc_credit_scores"
_RANGE = ds.table_range(_T, "fetched_at")


def _run(sql: str, d0=None, d1=None) -> list[dict]:
    if d1 is None:
        return run_query(sql)
    return run_query(ds.scoped(sql, _T, _RANGE), ds.params(d0, d1))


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


def fetch_score_histogram(d0=None, d1=None) -> list[dict]:
    return _run(_SQL_SCORE_HISTOGRAM, d0, d1)


def fetch_scores(d0=None, d1=None) -> list[dict]:
    return _run(_SQL_SCORES, d0, d1)


def fetch_bureau_distribution(d0=None, d1=None) -> list[dict]:
    return _run(_SQL_BUREAU_DISTRIBUTION, d0, d1)


def fetch_verification_status(d0=None, d1=None) -> list[dict]:
    return _run(_SQL_VERIFICATION_STATUS, d0, d1)


def fetch_stats(d0=None, d1=None) -> dict:
    return _run(_SQL_STATS, d0, d1)[0]


def fetch_bureau_total(d0=None, d1=None) -> int:
    if d1 is not None:
        return _run(_SQL_BUREAU_TOTAL, d0, d1)[0]["cnt"]
    t = rollups.headline_totals()
    return t["bureau"] if t else run_query(_SQL_BUREAU_TOTAL)[0]["cnt"]


def fetch_score_buckets(d0=None, d1=None) -> list[dict]:
    return _run(_SQL_SCORE_BUCKETS, d0, d1)


def fetch_monthly_trend(d0=None, d1=None) -> list[dict]:
    if d1 is not None:
        return _run(_SQL_MONTHLY_TREND, d0, d1)
    return _rollup_or_live(rollups.credit_monthly_trend(), _SQL_MONTHLY_TREND)


def fetch_monthly_quality(d0=None, d1=None) -> list[dict]:
    if d1 is not None:
        return _run(_SQL_MONTHLY_QUALITY, d0, d1)
    return _rollup_or_live(rollups.credit_monthly_quality(), _SQL_MONTHLY_QUALITY)


def fetch_bureau_scores(d0=None, d1=None) -> list[dict]:
    return _run(_SQL_BUREAU_SCORES, d0, d1)
