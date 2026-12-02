"""Disbursements — SQL only. See docs/architecture/three-layer-refactor.md §5.

`fetch_lender_rollup` keeps the original f-string template verbatim: caller
MUST pass canonical YYYY-MM-DD strings. Same pattern as fees.py.
"""
from app.core.database import run_query
from app.repositories import rollups
from app.services._sql.disbursed import LOAN_STATUS_SQL, completed_disbursal

_DONE = completed_disbursal()   # completed row AND loan active/closed/overdue


def _rollup_or_live(rows, sql: str):
    """Rollup rows when the rollup is ready, else the original live query."""
    return rows if rows is not None else run_query(sql)


_SQL_MONTHLY = f"""
    SELECT TO_CHAR(disbursed_at, 'YYYY-MM') AS month,
           COUNT(*) AS cnt,
           SUM(amount) AS gross,
           SUM(net_disbursed_amount) AS net
    FROM lending_loan_disbursements
    WHERE {_DONE} AND disbursed_at IS NOT NULL
    GROUP BY 1 ORDER BY 1
"""

_SQL_DAILY = f"""
    SELECT disbursed_at::date AS day, COUNT(*) AS cnt, SUM(amount) AS total
    FROM lending_loan_disbursements
    WHERE {_DONE} AND disbursed_at IS NOT NULL
    GROUP BY 1 ORDER BY 1
"""

_SQL_STATUS = """
    SELECT status, COUNT(*) AS cnt, COALESCE(SUM(amount), 0) AS total
    FROM lending_loan_disbursements
    GROUP BY 1 ORDER BY 2 DESC
"""

_SQL_TICKET_BUCKETS = f"""
    SELECT
        CASE
            WHEN amount < 3000 THEN '<3K'
            WHEN amount < 5000 THEN '3-5K'
            WHEN amount < 10000 THEN '5-10K'
            WHEN amount < 15000 THEN '10-15K'
            WHEN amount < 20000 THEN '15-20K'
            WHEN amount < 50000 THEN '20-50K'
            ELSE '50K+'
        END AS bucket,
        COUNT(*) AS cnt
    FROM lending_loan_disbursements
    WHERE {_DONE} AND amount IS NOT NULL
    GROUP BY 1
"""

# Separate alias ("count" vs "cnt") because the /summary payload uses "count"
# while /ticket-buckets uses "cnt". Kept distinct to preserve response shape.
_SQL_TICKET_BUCKETS_COUNT_ALIAS = f"""
    SELECT
        CASE
            WHEN amount < 3000 THEN '<3K'
            WHEN amount < 5000 THEN '3-5K'
            WHEN amount < 10000 THEN '5-10K'
            WHEN amount < 15000 THEN '10-15K'
            WHEN amount < 20000 THEN '15-20K'
            WHEN amount < 50000 THEN '20-50K'
            ELSE '50K+'
        END AS bucket,
        COUNT(*) AS count
    FROM lending_loan_disbursements
    WHERE {_DONE} AND amount IS NOT NULL
    GROUP BY 1
"""

_SQL_TICKET_AMOUNTS = f"""
    SELECT amount
    FROM lending_loan_disbursements
    WHERE {_DONE} AND amount IS NOT NULL
"""

_SQL_HOURLY = f"""
    SELECT
        EXTRACT(HOUR FROM disbursed_at) AS hour,
        COUNT(*) FILTER (WHERE disbursed_at >= CURRENT_DATE)                           AS today,
        COUNT(*) FILTER (WHERE disbursed_at >= CURRENT_DATE - INTERVAL '1 day'
                           AND disbursed_at <  CURRENT_DATE)                           AS yesterday,
        COALESCE(SUM(amount) FILTER (WHERE disbursed_at >= CURRENT_DATE), 0)           AS today_amt,
        COALESCE(SUM(amount) FILTER (WHERE disbursed_at >= CURRENT_DATE - INTERVAL '1 day'
                                       AND disbursed_at <  CURRENT_DATE), 0)           AS yesterday_amt
    FROM lending_loan_disbursements
    WHERE {_DONE}
      AND disbursed_at >= CURRENT_DATE - INTERVAL '1 day'
    GROUP BY 1 ORDER BY 1
"""

_SQL_KPI_MONTHLY_AGG = f"""
    SELECT COUNT(*) AS cnt,
           COALESCE(SUM(amount), 0) AS gross,
           COALESCE(SUM(net_disbursed_amount), 0) AS net
    FROM lending_loan_disbursements
    WHERE {_DONE} AND disbursed_at IS NOT NULL
"""

_SQL_KPI_PENDING = """
    SELECT COUNT(*) AS cnt, COALESCE(SUM(amount), 0) AS total
    FROM lending_loan_disbursements
    WHERE status = 'pending'
"""

# "Ready for Disbursement" — journeys on the disbursement step still in
# progress. Counted at application grain to avoid fan-out when one application
# owns multiple loans. See the matching comment in overview.py.
_SQL_KPI_READY_BY_LENDER = """
    WITH wf AS (
        SELECT DISTINCT w.application_id
        FROM journey_workflows w
        WHERE w.current_step = 'disbursement'
          AND w.overall_status = 'in_progress'
          AND EXISTS (SELECT 1 FROM lending_loans l
                      WHERE l.application_id = w.application_id)
    ),
    per_app AS (
        SELECT wf.application_id,
               COALESCE(MAX(l.lender_name), 'Unknown') AS lender_name,
               COALESCE(SUM(d.amount) FILTER (WHERE d.status = 'pending'), 0) AS amt
        FROM wf
        JOIN lending_loans l ON l.application_id = wf.application_id
        LEFT JOIN lending_loan_disbursements d ON d.loan_id = l.loan_id
        GROUP BY wf.application_id
    )
    SELECT lender_name,
           COUNT(*)         AS cnt,
           COALESCE(SUM(amt), 0) AS amt
    FROM per_app
    GROUP BY 1
"""

# "Pending Approval" — loans past approval but not yet ready for disbursement.
# Mirrors LoanStatus APPROVED / BANK_VERIFIED / AGREEMENT_SIGNED / AUTO_DEBIT_SETUP.
_SQL_KPI_PENDING_APPROVAL = """
    SELECT COUNT(*) AS cnt, COALESCE(SUM(t.principal_amount), 0) AS total
    FROM lending_loans l
    LEFT JOIN lending_loan_terms t ON t.loan_id = l.loan_id
    WHERE l.status IN ('approved', 'bank_verified',
                       'agreement_signed', 'auto_debit_setup')
"""


def fetch_monthly() -> list[dict]:
    return _rollup_or_live(rollups.disb_monthly(("cnt", "gross", "net")), _SQL_MONTHLY)


def fetch_daily() -> list[dict]:
    return _rollup_or_live(rollups.disb_daily(), _SQL_DAILY)


def fetch_status() -> list[dict]:
    return run_query(_SQL_STATUS)


def fetch_ticket_buckets() -> list[dict]:
    return run_query(_SQL_TICKET_BUCKETS)


def fetch_ticket_buckets_count_alias() -> list[dict]:
    return run_query(_SQL_TICKET_BUCKETS_COUNT_ALIAS)


def fetch_ticket_amounts() -> list[dict]:
    return run_query(_SQL_TICKET_AMOUNTS)


def fetch_hourly() -> list[dict]:
    return run_query(_SQL_HOURLY)


def fetch_kpi_monthly_agg() -> dict:
    return _rollup_or_live(rollups.disb_kpi_agg(), _SQL_KPI_MONTHLY_AGG)[0]


def fetch_kpi_pending() -> dict:
    return run_query(_SQL_KPI_PENDING)[0]


def fetch_kpi_ready_by_lender() -> list[dict]:
    return run_query(_SQL_KPI_READY_BY_LENDER)


def fetch_kpi_pending_approval() -> dict:
    return run_query(_SQL_KPI_PENDING_APPROVAL)[0]


def fetch_lender_rollup(
    *,
    today_str: str,
    yesterday_str: str,
    last_7_str: str,
    last_30_str: str,
    mtd_str: str,
) -> list[dict]:
    """Lender-wise disbursement rollup over today/yesterday/7d/30d/MTD."""
    sql = f"""
        SELECT
            COALESCE(l.lender_name, 'Unknown') AS lender_name,

            -- TODAY
            COUNT(DISTINCT d.loan_id) FILTER (
                WHERE ((d.disbursed_at AT TIME ZONE 'Asia/Kolkata')::date = '{today_str}'::date)
            ) AS today_cnt,
            COALESCE(SUM(d.amount) FILTER (
                WHERE ((d.disbursed_at AT TIME ZONE 'Asia/Kolkata')::date = '{today_str}'::date)
            ), 0) AS today_amt,

            -- YESTERDAY
            COUNT(DISTINCT d.loan_id) FILTER (
                WHERE ((d.disbursed_at AT TIME ZONE 'Asia/Kolkata')::date = '{yesterday_str}'::date)
            ) AS yesterday_cnt,
            COALESCE(SUM(d.amount) FILTER (
                WHERE ((d.disbursed_at AT TIME ZONE 'Asia/Kolkata')::date = '{yesterday_str}'::date)
            ), 0) AS yesterday_amt,

            -- LAST 7 DAYS
            COUNT(DISTINCT d.loan_id) FILTER (
                WHERE ((d.disbursed_at AT TIME ZONE 'Asia/Kolkata')::date >= '{last_7_str}'::date)
            ) AS last_7_cnt,
            COALESCE(SUM(d.amount) FILTER (
                WHERE ((d.disbursed_at AT TIME ZONE 'Asia/Kolkata')::date >= '{last_7_str}'::date)
            ), 0) AS last_7_amt,

            -- LAST 30 DAYS
            COUNT(DISTINCT d.loan_id) FILTER (
                WHERE ((d.disbursed_at AT TIME ZONE 'Asia/Kolkata')::date >= '{last_30_str}'::date)
            ) AS last_30_cnt,
            COALESCE(SUM(d.amount) FILTER (
                WHERE ((d.disbursed_at AT TIME ZONE 'Asia/Kolkata')::date >= '{last_30_str}'::date)
            ), 0) AS last_30_amt,

            -- MTD (Month to Date)
            COUNT(DISTINCT d.loan_id) FILTER (
                WHERE ((d.disbursed_at AT TIME ZONE 'Asia/Kolkata')::date >= '{mtd_str}'::date)
            ) AS mtd_cnt,
            COALESCE(SUM(d.amount) FILTER (
                WHERE ((d.disbursed_at AT TIME ZONE 'Asia/Kolkata')::date >= '{mtd_str}'::date)
            ), 0) AS mtd_amt

        FROM public.lending_loan_disbursements d
        JOIN public.lending_loans l ON l.loan_id = d.loan_id
        WHERE d.status = 'completed'
          AND l.status IN {LOAN_STATUS_SQL}   -- genuinely disbursed loans only
          AND d.transaction_id IS NOT NULL
          AND (d.disbursed_at AT TIME ZONE 'Asia/Kolkata')::date >= '{last_30_str}'::date
        GROUP BY l.lender_name
        ORDER BY mtd_amt DESC;
    """
    return run_query(sql)
