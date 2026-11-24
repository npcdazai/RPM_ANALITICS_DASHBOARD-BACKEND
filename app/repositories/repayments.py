"""Repayments — SQL only. See docs/architecture/three-layer-refactor.md §5.

`fetch_lender_rollup` keeps the original f-string template verbatim: caller
MUST pass canonical YYYY-MM-DD strings. Same pattern as fees.py and
disbursements.py.
"""
from app.core.database import run_query
from app.repositories import rollups


def _rollup_or_live(rows, sql: str):
    """Rollup rows when the rollup is ready, else the original live query."""
    return rows if rows is not None else run_query(sql)


_SQL_KPIS = """
    SELECT
        COUNT(*) FILTER (WHERE status = 'completed')                                        AS total_cnt,
        COALESCE(SUM(amount) FILTER (WHERE status = 'completed'), 0)                        AS total_amt,
        COUNT(*) FILTER (WHERE status = 'pending')                                          AS pending_cnt,
        COALESCE(SUM(amount) FILTER (WHERE status = 'pending'), 0)                          AS pending_amt,
        COUNT(*) FILTER (WHERE status = 'completed' AND completed_at >= CURRENT_DATE)       AS today_cnt,
        COALESCE(SUM(amount) FILTER (WHERE status = 'completed'
            AND completed_at >= CURRENT_DATE), 0)                                           AS today_amt,
        COUNT(*) FILTER (WHERE status = 'completed'
            AND completed_at >= CURRENT_DATE - INTERVAL '1 day'
            AND completed_at < CURRENT_DATE)                                                AS yesterday_cnt,
        COALESCE(SUM(amount) FILTER (WHERE status = 'completed'
            AND completed_at >= CURRENT_DATE - INTERVAL '1 day'
            AND completed_at < CURRENT_DATE), 0)                                            AS yesterday_amt
    FROM billing_payments
    WHERE payment_type = 'loan_repayment'
"""

_SQL_MONTHLY = """
    SELECT TO_CHAR(completed_at, 'YYYY-MM') AS month,
           COUNT(*) AS cnt, SUM(amount) AS total
    FROM billing_payments
    WHERE payment_type = 'loan_repayment' AND status = 'completed'
      AND completed_at IS NOT NULL
    GROUP BY 1 ORDER BY 1
"""

_SQL_DAILY_90D = """
    SELECT DATE(completed_at) AS day, COUNT(*) AS cnt, SUM(amount) AS total
    FROM billing_payments
    WHERE payment_type = 'loan_repayment' AND status = 'completed'
      AND completed_at >= CURRENT_DATE - INTERVAL '90 days'
    GROUP BY 1 ORDER BY 1
"""

_SQL_PAYMENT_METHODS = """
    SELECT COALESCE(payment_method, 'other') AS method, COUNT(*) AS cnt
    FROM billing_payments
    WHERE payment_type = 'loan_repayment' AND status = 'completed'
    GROUP BY 1 ORDER BY cnt DESC
"""

_SQL_TICKET_BUCKETS = """
    SELECT
        CASE
            WHEN amount < 2000  THEN '<2K'
            WHEN amount < 5000  THEN '2-5K'
            WHEN amount < 10000 THEN '5-10K'
            WHEN amount < 20000 THEN '10-20K'
            WHEN amount < 50000 THEN '20-50K'
            ELSE '50K+'
        END AS bucket,
        COUNT(*) AS cnt
    FROM billing_payments
    WHERE payment_type = 'loan_repayment' AND status = 'completed'
      AND amount IS NOT NULL
    GROUP BY 1
"""


def fetch_kpis() -> dict:
    return run_query(_SQL_KPIS)[0]


def fetch_monthly() -> list[dict]:
    return _rollup_or_live(rollups.repay_monthly(), _SQL_MONTHLY)


def fetch_daily_90d() -> list[dict]:
    return _rollup_or_live(rollups.repay_daily_since(90), _SQL_DAILY_90D)


def fetch_payment_methods() -> list[dict]:
    return run_query(_SQL_PAYMENT_METHODS)


def fetch_ticket_buckets() -> list[dict]:
    return run_query(_SQL_TICKET_BUCKETS)


def fetch_lender_rollup(
    *,
    today_str: str,
    yesterday_str: str,
    last_7_str: str,
    last_30_str: str,
    mtd_str: str,
) -> list[dict]:
    """Lender-wise repayment rollup over today / yesterday / 7d / 30d / MTD.

    Keeps the original f-string template verbatim (POR §5): caller supplies
    canonical YYYY-MM-DD strings. Pulls from v_repayment_report joined to
    lending_loans — that view carries loan_id, which billing_payments does not.
    """
    sql = f"""
        SELECT
            COALESCE(l.lender_name, 'Unknown') AS lender_name,

            -- TODAY
            COUNT(*) FILTER (
                WHERE r.paid_at::date = '{today_str}'::date
            ) AS today_cnt,
            COALESCE(SUM(r.paid_amount) FILTER (
                WHERE r.paid_at::date = '{today_str}'::date
            ), 0) AS today_amt,

            -- YESTERDAY
            COUNT(*) FILTER (
                WHERE r.paid_at::date = '{yesterday_str}'::date
            ) AS yesterday_cnt,
            COALESCE(SUM(r.paid_amount) FILTER (
                WHERE r.paid_at::date = '{yesterday_str}'::date
            ), 0) AS yesterday_amt,

            -- LAST 7 DAYS
            COUNT(*) FILTER (
                WHERE r.paid_at::date >= '{last_7_str}'::date
            ) AS last_7_cnt,
            COALESCE(SUM(r.paid_amount) FILTER (
                WHERE r.paid_at::date >= '{last_7_str}'::date
            ), 0) AS last_7_amt,

            -- LAST 30 DAYS
            COUNT(*) FILTER (
                WHERE r.paid_at::date >= '{last_30_str}'::date
            ) AS last_30_cnt,
            COALESCE(SUM(r.paid_amount) FILTER (
                WHERE r.paid_at::date >= '{last_30_str}'::date
            ), 0) AS last_30_amt,

            -- MTD (Month-to-Date)
            COUNT(*) FILTER (
                WHERE r.paid_at::date >= '{mtd_str}'::date
            ) AS mtd_cnt,
            COALESCE(SUM(r.paid_amount) FILTER (
                WHERE r.paid_at::date >= '{mtd_str}'::date
            ), 0) AS mtd_amt

        FROM public.v_repayment_report r
        JOIN public.lending_loans l ON r.loan_id = l.loan_id
        WHERE r.paid_at::date >= '{last_30_str}'::date
        GROUP BY l.lender_name
        ORDER BY mtd_amt DESC;
    """
    return run_query(sql)
