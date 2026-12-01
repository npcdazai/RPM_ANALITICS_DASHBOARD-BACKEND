"""Fees — SQL only. See docs/architecture/three-layer-refactor.md §5.

Rules observed here:
  * Module-level `_SQL_*` constants + thin `fetch_*` functions.
  * Returns raw psycopg2 rows (dates/Decimals intact). Serialization is a
    payload-shape concern and lives in app/services/fees.py.
  * No caching, no HTTPException, no datetime.* — those belong one layer up.

F-string SQL (POR §5):
  `fetch_lender_fees` keeps the original f-string template verbatim. The
  caller MUST pass canonical ISO date strings (YYYY-MM-DD) already derived
  from `datetime.date.today()`; this module does not derive them to keep
  the time-dependency in services/.
"""
# 01-Dec-2026 (validation F7): fees are counted from the completed assessment-fee PAYMENTS (billing_payments),
# the same source as the Intel pages, instead of billing_assessment_fees.assessment_fee_confirmed (that flag lags:
# Nov 87,775 flagged vs 87,906 paid). The subquery keeps the old column names so the queries below are unchanged.
from app.core.database import run_query
from app.repositories import rollups


def _rollup_or_live(rows, sql: str):
    """Rollup rows when the rollup is ready, else the original live query."""
    return rows if rows is not None else run_query(sql)


_SQL_MONTHLY = """
    SELECT TO_CHAR(processing_fee_paid_at, 'YYYY-MM') AS month,
           COUNT(*) AS cnt, SUM(assessment_fee_amount) AS total
    FROM (SELECT p.user_id, p.kyc_id, p.amount AS assessment_fee_amount, p.completed_at AS processing_fee_paid_at, TRUE AS assessment_fee_confirmed, p.completed_at AS created_at FROM billing_payments p WHERE p.payment_type = 'assessment_fee' AND p.status = 'completed' AND NOT COALESCE(p.is_simulation, FALSE)) billing_assessment_fees
    WHERE assessment_fee_confirmed = true AND processing_fee_paid_at IS NOT NULL
    GROUP BY 1 ORDER BY 1
"""

# /summary's daily rollup — includes avg_amount.
_SQL_DAILY_FULL = """
    SELECT processing_fee_paid_at::date AS day,
           COUNT(*) AS cnt, SUM(assessment_fee_amount) AS total,
           ROUND(AVG(assessment_fee_amount), 2) AS avg_amount
    FROM (SELECT p.user_id, p.kyc_id, p.amount AS assessment_fee_amount, p.completed_at AS processing_fee_paid_at, TRUE AS assessment_fee_confirmed, p.completed_at AS created_at FROM billing_payments p WHERE p.payment_type = 'assessment_fee' AND p.status = 'completed' AND NOT COALESCE(p.is_simulation, FALSE)) billing_assessment_fees
    WHERE assessment_fee_confirmed = true AND processing_fee_paid_at IS NOT NULL
    GROUP BY 1 ORDER BY 1
"""

# /daily — same shape as DAILY_FULL minus avg_amount. Kept as a separate
# query because the original did; do not merge without a payload baseline.
_SQL_DAILY_SIMPLE = """
    SELECT processing_fee_paid_at::date AS day,
           COUNT(*) AS cnt, SUM(assessment_fee_amount) AS total
    FROM (SELECT p.user_id, p.kyc_id, p.amount AS assessment_fee_amount, p.completed_at AS processing_fee_paid_at, TRUE AS assessment_fee_confirmed, p.completed_at AS created_at FROM billing_payments p WHERE p.payment_type = 'assessment_fee' AND p.status = 'completed' AND NOT COALESCE(p.is_simulation, FALSE)) billing_assessment_fees
    WHERE assessment_fee_confirmed = true AND processing_fee_paid_at IS NOT NULL
    GROUP BY 1 ORDER BY 1
"""

# /detail — different column aliases and DESC ordering.
_SQL_DETAIL = """
    SELECT processing_fee_paid_at::date AS fee_date,
           COUNT(*) AS fee_count,
           SUM(assessment_fee_amount) AS fee_amount,
           ROUND(AVG(assessment_fee_amount), 2) AS avg_amount
    FROM (SELECT p.user_id, p.kyc_id, p.amount AS assessment_fee_amount, p.completed_at AS processing_fee_paid_at, TRUE AS assessment_fee_confirmed, p.completed_at AS created_at FROM billing_payments p WHERE p.payment_type = 'assessment_fee' AND p.status = 'completed' AND NOT COALESCE(p.is_simulation, FALSE)) billing_assessment_fees
    WHERE assessment_fee_confirmed = true AND processing_fee_paid_at IS NOT NULL
    GROUP BY 1 ORDER BY 1 DESC
"""

_SQL_TOTAL_SIGNUPS = "SELECT COUNT(*) AS cnt FROM core_users"

_SQL_FEES_AGG = """
    SELECT COUNT(*) AS cnt, COALESCE(SUM(assessment_fee_amount), 0) AS total
    FROM (SELECT p.user_id, p.kyc_id, p.amount AS assessment_fee_amount, p.completed_at AS processing_fee_paid_at, TRUE AS assessment_fee_confirmed, p.completed_at AS created_at FROM billing_payments p WHERE p.payment_type = 'assessment_fee' AND p.status = 'completed' AND NOT COALESCE(p.is_simulation, FALSE)) billing_assessment_fees
    WHERE assessment_fee_confirmed = true AND processing_fee_paid_at IS NOT NULL
"""


def fetch_monthly() -> list[dict]:
    return _rollup_or_live(rollups.fees_monthly(), _SQL_MONTHLY)


def fetch_daily_full() -> list[dict]:
    return _rollup_or_live(rollups.fees_daily(True), _SQL_DAILY_FULL)


def fetch_daily_simple() -> list[dict]:
    return _rollup_or_live(rollups.fees_daily(False), _SQL_DAILY_SIMPLE)


def fetch_detail() -> list[dict]:
    rows = rollups.fees_daily(True, aliases=("fee_date", "fee_count", "fee_amount", "avg_amount"),
                              desc=True)
    return _rollup_or_live(rows, _SQL_DETAIL)


def fetch_total_signups() -> int:
    t = rollups.headline_totals()
    return t["signups"] if t else run_query(_SQL_TOTAL_SIGNUPS)[0]["cnt"]


def fetch_fees_agg() -> dict:
    """Returns {"cnt": int, "total": Decimal}."""
    return _rollup_or_live(rollups.fees_agg(), _SQL_FEES_AGG)[0]


def fetch_lender_fees(
    *,
    today_str: str,
    yesterday_str: str,
    last_7_str: str,
    last_30_str: str,
    mtd_str: str,
) -> list[dict]:
    """Lender-wise fee rollup across today / yesterday / last-7 / last-30 / MTD.

    Keeps the original f-string template verbatim (POR §5): caller supplies
    canonical YYYY-MM-DD strings. Not using %(name)s parameters here because
    psycopg2's named-parameter substitution does not interpolate inside the
    FILTER (WHERE …) clauses the way this query uses them — swapping to %s
    would change the SQL text, which is deliberately out of scope.
    """
    sql = f"""
        SELECT
            COALESCE(k.lender_name, 'Unknown') AS lender_name,

            -- TODAY
            COUNT(*) FILTER (
                WHERE ((COALESCE(t.payment_time, t.completed_at) AT TIME ZONE 'Asia/Kolkata')::date = '{today_str}'::date)
            ) AS today_cnt,
            COALESCE(SUM(t.amount) FILTER (
                WHERE ((COALESCE(t.payment_time, t.completed_at) AT TIME ZONE 'Asia/Kolkata')::date = '{today_str}'::date)
            ), 0) AS today_amt,

            -- YESTERDAY
            COUNT(*) FILTER (
                WHERE ((COALESCE(t.payment_time, t.completed_at) AT TIME ZONE 'Asia/Kolkata')::date = '{yesterday_str}'::date)
            ) AS yesterday_cnt,
            COALESCE(SUM(t.amount) FILTER (
                WHERE ((COALESCE(t.payment_time, t.completed_at) AT TIME ZONE 'Asia/Kolkata')::date = '{yesterday_str}'::date)
            ), 0) AS yesterday_amt,

            -- LAST 7 DAYS
            COUNT(*) FILTER (
                WHERE ((COALESCE(t.payment_time, t.completed_at) AT TIME ZONE 'Asia/Kolkata')::date >= '{last_7_str}'::date)
            ) AS last_7_cnt,
            COALESCE(SUM(t.amount) FILTER (
                WHERE ((COALESCE(t.payment_time, t.completed_at) AT TIME ZONE 'Asia/Kolkata')::date >= '{last_7_str}'::date)
            ), 0) AS last_7_amt,

            -- LAST 30 DAYS
            COUNT(*) FILTER (
                WHERE ((COALESCE(t.payment_time, t.completed_at) AT TIME ZONE 'Asia/Kolkata')::date >= '{last_30_str}'::date)
            ) AS last_30_cnt,
            COALESCE(SUM(t.amount) FILTER (
                WHERE ((COALESCE(t.payment_time, t.completed_at) AT TIME ZONE 'Asia/Kolkata')::date >= '{last_30_str}'::date)
            ), 0) AS last_30_amt,

            -- MTD (Month to Date)
            COUNT(*) FILTER (
                WHERE ((COALESCE(t.payment_time, t.completed_at) AT TIME ZONE 'Asia/Kolkata')::date >= '{mtd_str}'::date)
            ) AS mtd_cnt,
            COALESCE(SUM(t.amount) FILTER (
                WHERE ((COALESCE(t.payment_time, t.completed_at) AT TIME ZONE 'Asia/Kolkata')::date >= '{mtd_str}'::date)
            ), 0) AS mtd_amt

        FROM public.billing_payments t
        JOIN public.kyc_profiles k ON k.kyc_id = t.kyc_id
        WHERE t.payment_type = 'assessment_fee'
          AND t.status = 'completed'
          AND (COALESCE(t.payment_time, t.completed_at) AT TIME ZONE 'Asia/Kolkata')::date >= '{last_30_str}'::date
        GROUP BY k.lender_name
        ORDER BY mtd_amt DESC;
    """
    return run_query(sql)
