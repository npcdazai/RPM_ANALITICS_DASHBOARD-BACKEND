"""Repayments — SQL only. See docs/architecture/three-layer-refactor.md §5.

`fetch_lender_rollup` keeps the original f-string template verbatim: caller
MUST pass canonical YYYY-MM-DD strings. Same pattern as fees.py and
disbursements.py.
"""
from app.core.database import run_query
from app.repositories import rollups
from app.repositories import _lender_buckets as LB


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


_RANGE = ("completed_at >= (%(d0)s::date)::timestamp AT TIME ZONE 'Asia/Kolkata' "
          "AND completed_at < (%(d1)s::date + 1)::timestamp AT TIME ZONE 'Asia/Kolkata'")


def fetch_range_kpis(d0, d1) -> dict:
    """Completed repayments on IST days [d0, d1] plus the as-of day d1 and the
    day before (the "today" / "yesterday" cards follow the selected end)."""
    return run_query(f"""
        SELECT
            COUNT(*) FILTER (WHERE {_RANGE})                                AS total_cnt,
            COALESCE(SUM(amount) FILTER (WHERE {_RANGE}), 0)                AS total_amt,
            COUNT(*) FILTER (WHERE (completed_at AT TIME ZONE 'Asia/Kolkata')::date = %(d1)s::date) AS today_cnt,
            COALESCE(SUM(amount) FILTER (
                WHERE (completed_at AT TIME ZONE 'Asia/Kolkata')::date = %(d1)s::date), 0)          AS today_amt,
            COUNT(*) FILTER (WHERE (completed_at AT TIME ZONE 'Asia/Kolkata')::date = %(d1)s::date - 1) AS yesterday_cnt,
            COALESCE(SUM(amount) FILTER (
                WHERE (completed_at AT TIME ZONE 'Asia/Kolkata')::date = %(d1)s::date - 1), 0)      AS yesterday_amt
        FROM billing_payments
        WHERE payment_type = 'loan_repayment' AND status = 'completed'
          AND completed_at >= (LEAST(%(d0)s::date, %(d1)s::date - 1))::timestamp AT TIME ZONE 'Asia/Kolkata'
          AND completed_at < (%(d1)s::date + 1)::timestamp AT TIME ZONE 'Asia/Kolkata'
    """, {"d0": d0, "d1": d1})[0]


def fetch_daily_range(d0, d1) -> list[dict]:
    return run_query(f"""
        SELECT (completed_at AT TIME ZONE 'Asia/Kolkata')::date AS day, COUNT(*) AS cnt, SUM(amount) AS total
        FROM billing_payments
        WHERE payment_type = 'loan_repayment' AND status = 'completed' AND {_RANGE}
        GROUP BY 1 ORDER BY 1""", {"d0": d0, "d1": d1})


def fetch_lender_rollup(*, d0, d1) -> list[dict]:
    """Lender-wise repayments: today / yesterday / 7d / 30d / MTD ending on
    the as-of day d1, plus the selected range [d0, d1].

    11-Dec-2026: same source and date as the page totals (completed
    billing_payments loan repayments, by completed_at; it read
    v_repayment_report.paid_at), and the scan starts at the earliest bucket
    (MTD used to lose the 1st on the 31st).
    """
    sql = f"""
        SELECT
            COALESCE(l.lender_name, 'Unknown') AS lender_name,
            {LB.bucket_columns('p.completed_at', '*', 'p.amount')}
        FROM public.billing_payments p
        LEFT JOIN public.lending_loans l ON l.loan_id = p.loan_id
        WHERE p.payment_type = 'loan_repayment' AND p.status = 'completed'
          AND {LB.bucket_window('p.completed_at')}
        GROUP BY l.lender_name
        ORDER BY mtd_amt DESC;
    """
    return run_query(sql, LB.bucket_params(d0, d1))
