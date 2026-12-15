"""Disbursements — SQL only. See docs/architecture/three-layer-refactor.md §5.

`fetch_lender_rollup` keeps the original f-string template verbatim: caller
MUST pass canonical YYYY-MM-DD strings. Same pattern as fees.py.
"""
from app.core.database import run_query
from app.repositories import rollups
from app.services import _intel_rules as R
from app.repositories import _lender_buckets as LB
from app.services._sql.disbursed import LOAN_STATUS_SQL, completed_disbursal, lender_matches

_DONE = completed_disbursal()   # completed row AND loan active/closed/overdue
_LENDER = lender_matches()      # bound %(lender)s, NULL = every lender


def _names(lender):
    """Raw lender_name spellings to match, or None for every lender.

    One lender can reach the warehouse under more than one legal spelling
    (_intel_rules.LENDER_NAME_VARIANTS), so a filter binds a list."""
    return R.lender_spellings(lender)


def _rollup_or_live(rows, sql: str, params: dict | None = None):
    """Rollup rows when the rollup is ready, else the original live query."""
    return rows if rows is not None else run_query(sql, params)


def _live_only(lender):
    """True when the precomputed rollups cannot answer the question.

    15-Dec-2026: analytics rollups aggregate across every lender -- they carry
    no lender dimension -- so any lender-filtered call must go to the live
    SQL instead, or it would silently return all-lender numbers."""
    return bool(lender)


_SQL_MONTHLY = f"""
    SELECT TO_CHAR(disbursed_at, 'YYYY-MM') AS month,
           COUNT(*) AS cnt,
           SUM(amount) AS gross,
           SUM(net_disbursed_amount) AS net
    FROM lending_loan_disbursements
    WHERE {_LENDER} AND {_DONE} AND disbursed_at IS NOT NULL
    GROUP BY 1 ORDER BY 1
"""

_SQL_DAILY = f"""
    SELECT disbursed_at::date AS day, COUNT(*) AS cnt, SUM(amount) AS total
    FROM lending_loan_disbursements
    WHERE {_LENDER} AND {_DONE} AND disbursed_at IS NOT NULL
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
    WHERE {_LENDER} AND {_DONE} AND amount IS NOT NULL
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
    WHERE {_LENDER} AND {_DONE} AND amount IS NOT NULL
    GROUP BY 1
"""

_SQL_TICKET_AMOUNTS = f"""
    SELECT amount
    FROM lending_loan_disbursements
    WHERE {_LENDER} AND {_DONE} AND amount IS NOT NULL
"""

_SQL_HOURLY = f"""
    SELECT
        EXTRACT(HOUR FROM disbursed_at) AS hour,
        COUNT(*) FILTER (WHERE {_LENDER} AND disbursed_at >= CURRENT_DATE)                           AS today,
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
    WHERE {_LENDER} AND {_DONE} AND disbursed_at IS NOT NULL
"""

_SQL_KPI_PENDING = f"""
    SELECT COUNT(*) AS cnt, COALESCE(SUM(amount), 0) AS total
    FROM lending_loan_disbursements
    WHERE {_LENDER} AND status = 'pending'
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
          -- E2 (11-Dec-2026): not yet disbursed (status rule); 25 in-progress journeys already had
          -- an active loan and were counted as "ready". Replica 11-Dec: 221 -> 196 (all loans ready_for_disbursement).
          AND NOT EXISTS (SELECT 1 FROM lending_loans l
                          WHERE l.application_id = w.application_id
                            AND l.status IN ('active', 'closed', 'overdue', 'cancelled'))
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
    WHERE (%(lender_names)s::text[] IS NULL OR l.lender_name = ANY(%(lender_names)s)) AND l.status IN ('approved', 'bank_verified',
                       'agreement_signed', 'auto_debit_setup')
"""


def fetch_monthly(lender: str | None = None) -> list[dict]:
    rows = None if _live_only(lender) else rollups.disb_monthly(("cnt", "gross", "net"))
    return _rollup_or_live(rows, _SQL_MONTHLY, {"lender_names": _names(lender)})


def fetch_daily(lender: str | None = None) -> list[dict]:
    rows = None if _live_only(lender) else rollups.disb_daily()
    return _rollup_or_live(rows, _SQL_DAILY, {"lender_names": _names(lender)})


def fetch_status() -> list[dict]:
    return run_query(_SQL_STATUS)


def fetch_ticket_buckets(lender: str | None = None) -> list[dict]:
    return run_query(_SQL_TICKET_BUCKETS, {"lender_names": _names(lender)})


def fetch_ticket_buckets_count_alias(lender: str | None = None) -> list[dict]:
    return run_query(_SQL_TICKET_BUCKETS_COUNT_ALIAS, {"lender_names": _names(lender)})


def fetch_ticket_amounts(lender: str | None = None) -> list[dict]:
    return run_query(_SQL_TICKET_AMOUNTS, {"lender_names": _names(lender)})


def fetch_hourly(lender: str | None = None) -> list[dict]:
    return run_query(_SQL_HOURLY, {"lender_names": _names(lender)})


def fetch_kpi_monthly_agg(lender: str | None = None) -> dict:
    rows = None if _live_only(lender) else rollups.disb_kpi_agg()
    return _rollup_or_live(rows, _SQL_KPI_MONTHLY_AGG, {"lender_names": _names(lender)})[0]


def fetch_kpi_pending(lender: str | None = None) -> dict:
    return run_query(_SQL_KPI_PENDING, {"lender_names": _names(lender)})[0]


def fetch_kpi_ready_by_lender() -> list[dict]:
    return run_query(_SQL_KPI_READY_BY_LENDER)


def fetch_kpi_pending_approval(lender: str | None = None) -> dict:
    return run_query(_SQL_KPI_PENDING_APPROVAL, {"lender_names": _names(lender)})[0]


def fetch_range_agg(d0, d1, lender: str | None = None) -> dict:
    """{"cnt", "gross", "net"} of counted disbursals on IST days [d0, d1]."""
    return run_query(f"""
        SELECT COUNT(*) AS cnt, COALESCE(SUM(amount), 0) AS gross,
               COALESCE(SUM(net_disbursed_amount), 0) AS net
        FROM lending_loan_disbursements
        WHERE {_DONE} AND {_LENDER}
          AND disbursed_at >= (%(d0)s::date)::timestamp AT TIME ZONE 'Asia/Kolkata'
          AND disbursed_at < (%(d1)s::date + 1)::timestamp AT TIME ZONE 'Asia/Kolkata'
    """, {"d0": d0, "d1": d1, "lender_names": _names(lender)})[0]


def fetch_lender_rollup(*, d0, d1) -> list[dict]:
    """Lender-wise disbursals: today / yesterday / 7d / 30d / MTD ending on
    the as-of day d1, plus the selected range [d0, d1].

    11-Dec-2026: the page's own disbursal rule (completed row AND loan
    active/closed/overdue) — the extra `transaction_id IS NOT NULL` filter
    made this table disagree with the page totals — and the scan starts at
    the earliest bucket (MTD used to lose the 1st on the 31st).
    """
    sql = f"""
        SELECT
            COALESCE(l.lender_name, 'Unknown') AS lender_name,
            {LB.bucket_columns('d.disbursed_at', 'DISTINCT d.loan_id', 'd.amount')}
        FROM public.lending_loan_disbursements d
        JOIN public.lending_loans l ON l.loan_id = d.loan_id
        WHERE d.status = 'completed'
          AND l.status IN {LOAN_STATUS_SQL}   -- genuinely disbursed loans only
          AND {LB.bucket_window('d.disbursed_at')}
        GROUP BY l.lender_name
        ORDER BY mtd_amt DESC;
    """
    return run_query(sql, LB.bucket_params(d0, d1))



def fetch_signups_total() -> int | None:
    """All-time sign-ups, from the rollup every other page reads.

    None when the rollup is not ready, so the caller can hide the figure
    rather than show a wrong one. Not lender-aware: a sign-up carries no
    lender -- one is only assigned later in the journey -- so this is the
    platform total whatever the lender filter says.
    """
    return rollups.signups_count(None, None)


def fetch_status_range(d0, d1, lender: str | None = None) -> list[dict]:
    """Status breakdown over an IST range, with application and customer counts.

    Date basis mirrors fetch_range_agg: a row is in range when its own
    `disbursed_at` falls in [d0, d1] IST (d0 None = open start). Rows with no
    `disbursed_at` (every `pending` row today) cannot be placed on a day, so
    they come back with `dated = FALSE` and the caller reports them as a
    point-in-time backlog -- the convention /summary already uses for
    pending / ready / pending-approval.

    `counted` applies the one disbursal rule (completed_disbursal) so the
    completed row reconciles exactly with fetch_range_agg's `cnt`.

    One row per loan (loan_id is the PK), so `applications` counts loans and
    `customers` counts the distinct borrowers behind them.
    """
    # A lender filter needs the loan row, so the join stops being optional.
    join = "JOIN" if lender else "LEFT JOIN"
    return run_query(f"""
        SELECT d.status                                 AS status,
               COUNT(*)                                 AS applications,
               COUNT(DISTINCT l.customer_id)            AS customers,
               COALESCE(SUM(d.amount), 0)               AS amount,
               COALESCE(SUM(d.net_disbursed_amount), 0) AS net_amount,
               COUNT(*) FILTER (WHERE {completed_disbursal('d')}) AS counted,
               COALESCE(SUM(d.amount) FILTER (WHERE {completed_disbursal('d')}), 0)
                                                        AS counted_amount,
               COALESCE(SUM(d.net_disbursed_amount) FILTER (WHERE {completed_disbursal('d')}), 0)
                                                        AS counted_net,
               (d.disbursed_at IS NOT NULL)             AS dated,
               GROUPING(d.status)                       AS is_subtotal
        FROM lending_loan_disbursements d
        {join} lending_loans l ON l.loan_id = d.loan_id
        WHERE (%(lender_names)s::text[] IS NULL OR l.lender_name = ANY(%(lender_names)s))
          AND (d.disbursed_at IS NULL
           OR ((%(d0)s::date IS NULL
                OR d.disbursed_at >= (%(d0)s::date)::timestamp AT TIME ZONE 'Asia/Kolkata')
               AND d.disbursed_at < (%(d1)s::date + 1)::timestamp AT TIME ZONE 'Asia/Kolkata'))
        GROUP BY GROUPING SETS ((d.status, dated), (dated))
        ORDER BY 2 DESC
    """, {"d0": d0, "d1": d1, "lender_names": _names(lender)})
