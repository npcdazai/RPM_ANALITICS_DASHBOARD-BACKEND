"""Funnel — SQL only. See docs/architecture/three-layer-refactor.md §5.

Mixed parameter styles in this module match the originals:
  * Cohort / activity / standing queries use psycopg2 named parameters
    (%(name)s) — safe interpolation.
  * `fetch_counts_*` take pre-sanitized ISO date strings and interpolate
    them into the SQL as the original did. Caller MUST canonicalise through
    the router's `_parse_range`.

Callers of `fetch_stages_cohort` and `fetch_activity` pass the STAGES code
list — kept out of this module so the business ordering lives next to the
derivation logic in services/funnel.py.
"""
from app.core.database import run_query
from app.services._sql.disbursed import LOAN_STATUS_SQL, completed_disbursal
from app.repositories import rollups


def _rollup_or_live(rows, sql: str):
    """Rollup rows when the rollup is ready, else the original live query."""
    return rows if rows is not None else run_query(sql)


# ── /stages (cohort mode) ─────────────────────────────────────────────────────
def fetch_stages_cohort(date_from, date_to, codes: list[str]) -> list[dict]:
    """Cohort funnel: users who signed up in the range + their latest journey.

    The cohort is the users whose sign-up (core_users.created_at) falls on an
    IST day in the range. 02-Dec-2026: read straight from core_users with an
    indexed created_at range. It used to be SELECT DISTINCT user_id FROM
    v_total_application_report WHERE signup_day_ist BETWEEN ...: the same users
    (the view is one row per core_users row, signup_day_ist = IST day of
    created_at), but the view's window function (row_number for "Sr No") stops
    the filter being pushed down, so every request built the whole view for
    all ~715k users first (114-140 s even for one day). The session runs in
    Asia/Kolkata, so 'YYYY-MM-DD'::date bounds are IST midnights."""
    if date_from and date_to:
        u_where = ("WHERE u.created_at >= %(date_from)s::date "
                   "AND u.created_at < %(date_to)s::date + 1")
        params = {"date_from": date_from, "date_to": date_to}
    else:
        u_where = ""
        params = {}

    return run_query(f"""
        WITH cohort AS (
            SELECT u.user_id
            FROM core_users u
            {u_where}
        ),
        wf AS (
            SELECT c.user_id, w.current_step, w.overall_status,
                   array_position(%(codes)s::text[], w.current_step) AS cur_idx
            FROM cohort c
            LEFT JOIN LATERAL (
                SELECT w2.current_step, w2.overall_status
                FROM journey_workflows w2
                WHERE w2.user_id = c.user_id
                ORDER BY w2.created_at DESC
                LIMIT 1
            ) w ON TRUE
        ),
        fee AS (
            SELECT c.user_id,
                   EXISTS (
                       SELECT 1 FROM lending_loans l
                       WHERE l.borrower_id = c.user_id
                         AND l.created_at < f.paid_at
                   ) AS is_repeat
            FROM cohort c
            JOIN LATERAL (
                SELECT MAX(b.processing_fee_paid_at) AS paid_at
                FROM billing_assessment_fees b
                WHERE b.user_id = c.user_id
                  AND b.assessment_fee_confirmed = true
            ) f ON f.paid_at IS NOT NULL
        ),
        u AS (
            SELECT wf.user_id,
                   COALESCE(fee.is_repeat, false) AS is_repeat,
                   (fee.user_id IS NOT NULL)      AS fee_matched,
                   CASE WHEN wf.overall_status = 'completed'
                         AND wf.current_step = 'disbursement' THEN %(n_stages)s
                        WHEN wf.cur_idx IS NULL              THEN 1
                        ELSE wf.cur_idx - 1 END           AS done_n,
                   CASE WHEN wf.overall_status = 'rejected'
                        THEN wf.cur_idx END                AS rejected_idx,
                   CASE WHEN wf.overall_status = 'in_progress'
                        THEN wf.cur_idx END                AS pending_idx
            FROM wf
            LEFT JOIN fee ON fee.user_id = wf.user_id
        )
        SELECT g.i                                                        AS idx,
               COUNT(*)                                                    AS cohort_users,
               COUNT(*) FILTER (WHERE u.done_n >= g.i)                     AS completed,
               COUNT(*) FILTER (WHERE u.done_n >= g.i AND NOT u.is_repeat) AS fresh,
               COUNT(*) FILTER (WHERE u.done_n >= g.i AND u.is_repeat)     AS repeat_n,
               COUNT(*) FILTER (WHERE u.done_n >= g.i AND NOT u.fee_matched) AS unmatched,
               COUNT(*) FILTER (WHERE u.rejected_idx = g.i)                AS rejected_here,
               COUNT(*) FILTER (WHERE u.pending_idx = g.i)                 AS pending_here
        FROM generate_series(1, %(n_stages)s) AS g(i)
        CROSS JOIN u
        GROUP BY 1
        ORDER BY 1
    """, {**params, "codes": codes, "n_stages": len(codes)})


# ── /stages (activity mode) ───────────────────────────────────────────────────
def fetch_activity(date_from, date_to) -> list[dict]:
    """Activity funnel from the KPI-card tables + journey_workflow_steps."""
    if date_from and date_to:
        params = {"date_from": date_from, "date_to": date_to}
        def _in(col):
            return (f"{col} >= %(date_from)s::date "
                    f"AND {col} < %(date_to)s::date + INTERVAL '1 day'")
    else:
        params = {}
        def _in(col):
            return f"{col} IS NOT NULL"

    # Step completions (03-Dec-2026): "repeat" = the user had a loan created
    # before the journey started, i.e. their FIRST loan predates it. Only
    # borrowers can be repeat, so the repeat journeys are found once from the
    # borrowers' first-loan dates (_rep), and steps join that small set. The
    # old per-step EXISTS + journey lookup ran once per completed step (638k
    # for 30 days): identical results, 30 days 3.4 s -> 0.8 s, 90 days 6.4 s ->
    # 1.9 s. _st reads idx_steps_completed_at (migration 008).
    return run_query(f"""
        WITH _st AS MATERIALIZED (
            SELECT s.workflow_id, s.step_code
            FROM journey_workflow_steps s
            WHERE s.status = 'completed' AND {_in('s.completed_at')}
        ),
        _first_loan AS MATERIALIZED (
            SELECT borrower_id, MIN(created_at) AS first_at FROM lending_loans GROUP BY 1
        ),
        _rep AS MATERIALIZED (
            SELECT w.workflow_id
            FROM journey_workflows w
            JOIN _first_loan fl ON fl.borrower_id = w.user_id
            WHERE fl.first_at < w.workflow_started_at
        )
        SELECT 'signups' AS k, 'login_signup' AS code, COUNT(*) AS n, 0 AS rep
        FROM core_users u
        WHERE {_in('u.created_at')}

        UNION ALL
        SELECT 'af_paid', 'assessment_fee_payment', COUNT(*),
               COUNT(*) FILTER (WHERE EXISTS (
                   SELECT 1 FROM lending_loans l
                   WHERE l.borrower_id = b.user_id
                     AND l.created_at < b.processing_fee_paid_at))
        FROM billing_assessment_fees b
        WHERE b.assessment_fee_confirmed = true
          AND {_in('b.processing_fee_paid_at')}

        UNION ALL
        SELECT 'step', st.step_code, COUNT(*), COUNT(r.workflow_id)
        FROM _st st
        LEFT JOIN _rep r ON r.workflow_id = st.workflow_id
        GROUP BY st.step_code

        UNION ALL
        SELECT 'disbursed', 'disbursement', COUNT(*),
               COUNT(*) FILTER (WHERE EXISTS (
                   SELECT 1 FROM lending_loans l2
                   WHERE l2.borrower_id = l.borrower_id
                     AND l2.loan_id <> l.loan_id
                     AND l2.created_at < l.created_at))
        FROM lending_loan_disbursements d
        JOIN lending_loans l ON l.loan_id = d.loan_id
        WHERE d.status = 'completed' AND l.status IN {LOAN_STATUS_SQL}
          AND {_in('d.disbursed_at')}

        UNION ALL
        SELECT 'rejected', w.current_step, COUNT(*), 0
        FROM journey_workflows w
        WHERE w.overall_status = 'rejected'
          AND {_in("COALESCE(w.last_activity_at, w.updated_at)")}
        GROUP BY w.current_step
    """, params)


# ── /standing ────────────────────────────────────────────────────────────────
def fetch_standing(date_from, date_to) -> list[dict]:
    if date_from and date_to:
        where = ("WHERE payment_day_ist >= %(date_from)s::date "
                 "AND payment_day_ist <= %(date_to)s::date "
                 "AND \"Application ID\" IS NOT NULL")
        params = {"date_from": date_from, "date_to": date_to}
    else:
        where = "WHERE \"Application ID\" IS NOT NULL"
        params = {}

    return run_query(f"""
        WITH af AS (
            SELECT DISTINCT "Application ID" AS application_id
            FROM public.v_af_report_export
            {where}
        )
        SELECT jw.current_step AS step_code,
               COUNT(DISTINCT af.application_id) AS applications,
               COUNT(DISTINCT af.application_id)
                   FILTER (WHERE jw.overall_status = 'in_progress') AS in_progress,
               COUNT(DISTINCT af.application_id)
                   FILTER (WHERE jw.overall_status = 'rejected')    AS rejected,
               COUNT(DISTINCT af.application_id)
                   FILTER (WHERE jw.overall_status = 'completed')   AS completed
        FROM af
        LEFT JOIN journey_workflows jw ON jw.application_id = af.application_id
        GROUP BY 1
    """, params)


# ── /counts ──────────────────────────────────────────────────────────────────
def _d(col: str, date_from, date_to) -> str:
    """Date clause for /counts queries. Both sides sanitized by _parse_range."""
    if date_from and date_to:
        return (f"AND {col} >= '{date_from}'::date "
                f"AND {col} < '{date_to}'::date + INTERVAL '1 day'")
    return ""


def fetch_counts_signups(date_from, date_to) -> int:
    row = run_query(
        f"SELECT COUNT(*) AS cnt FROM core_users WHERE created_at IS NOT NULL "
        f"{_d('created_at', date_from, date_to)}"
    )
    return row[0]["cnt"]


def fetch_counts_kyc(date_from, date_to) -> int:
    row = run_query(
        f"SELECT COUNT(*) AS kyc_initiated FROM kyc_profiles "
        f"WHERE 1=1 {_d('created_at', date_from, date_to)}"
    )
    return row[0]["kyc_initiated"]


def fetch_counts_fees(date_from, date_to) -> int:
    row = run_query(
        f"SELECT COUNT(*) AS fees_paid "
        f"FROM billing_assessment_fees "
        f"WHERE assessment_fee_confirmed = true "
        f"{_d('created_at', date_from, date_to)}"
    )
    return row[0]["fees_paid"]


def fetch_counts_loans(date_from, date_to) -> dict:
    row = run_query(f"""
        SELECT
            COUNT(DISTINCT l.loan_id) AS loans_applied,
            COUNT(DISTINCT CASE WHEN d.status = 'completed' AND l.status IN {LOAN_STATUS_SQL}
                                THEN d.loan_id END) AS disbursed
        FROM lending_loans l
        LEFT JOIN lending_loan_disbursements d ON d.loan_id = l.loan_id
        WHERE 1=1 {_d('l.created_at', date_from, date_to)}
    """)
    return row[0]


def fetch_counts_steps(date_from, date_to) -> dict:
    row = run_query(f"""
        SELECT
            COUNT(DISTINCT CASE WHEN step_code = 'ekyc_ckyc'        AND status = 'completed' THEN workflow_id END) AS kyc_verified,
            COUNT(DISTINCT CASE WHEN step_code = 'bank_details'      AND status = 'completed' THEN workflow_id END) AS bank_details,
            COUNT(DISTINCT CASE WHEN step_code = 'agreement_signing' AND status = 'completed' THEN workflow_id END) AS agreement_signed,
            COUNT(DISTINCT CASE WHEN step_code = 'enach_mandate'     AND status = 'completed' THEN workflow_id END) AS enach_done
        FROM journey_workflow_steps
        WHERE status = 'completed' {_d('completed_at', date_from, date_to)}
    """)
    return row[0]


# ── /months and /monthly ─────────────────────────────────────────────────────
_SQL_MONTHS = """
    SELECT DISTINCT TO_CHAR(created_at, 'YYYY-MM') AS month
    FROM core_users WHERE created_at IS NOT NULL
    ORDER BY 1
"""

_SQL_MONTHLY_SIGNUPS = """
    SELECT TO_CHAR(created_at, 'YYYY-MM') AS month, COUNT(*) AS cnt
    FROM core_users WHERE created_at IS NOT NULL
    GROUP BY 1 ORDER BY 1
"""

_SQL_MONTHLY_KYC = """
    SELECT TO_CHAR(created_at, 'YYYY-MM') AS month, COUNT(*) AS cnt
    FROM kyc_profiles WHERE created_at IS NOT NULL
    GROUP BY 1 ORDER BY 1
"""

_SQL_MONTHLY_FEES = """
    SELECT TO_CHAR(created_at, 'YYYY-MM') AS month, COUNT(*) AS cnt
    FROM billing_assessment_fees
    WHERE created_at IS NOT NULL AND assessment_fee_confirmed = true
    GROUP BY 1 ORDER BY 1
"""

_SQL_MONTHLY_LOANS = """
    SELECT TO_CHAR(created_at, 'YYYY-MM') AS month, COUNT(*) AS cnt
    FROM lending_loans WHERE created_at IS NOT NULL
    GROUP BY 1 ORDER BY 1
"""


def fetch_months() -> list[dict]:
    return _rollup_or_live(rollups.months_list("signups"), _SQL_MONTHS)


def fetch_monthly_signups() -> list[dict]:
    return _rollup_or_live(rollups.monthly_count("signups"), _SQL_MONTHLY_SIGNUPS)


def fetch_monthly_kyc() -> list[dict]:
    return _rollup_or_live(rollups.monthly_count("kyc_profiles"), _SQL_MONTHLY_KYC)


def fetch_monthly_fees() -> list[dict]:
    return _rollup_or_live(rollups.monthly_count("af_confirmed_created"), _SQL_MONTHLY_FEES)


def fetch_monthly_loans() -> list[dict]:
    return _rollup_or_live(rollups.monthly_count("loans_created"), _SQL_MONTHLY_LOANS)


# 01-Dec-2026 (validation F6): loans actually disbursed per month, shown next to "Loan Applied"
# (which counts every loan record created, incl. rejected: Nov 9,912 applied vs 6,223 disbursed).
_SQL_MONTHLY_DISBURSED = f"""
    SELECT TO_CHAR(disbursed_at, 'YYYY-MM') AS month, COUNT(*) AS cnt
    FROM lending_loan_disbursements
    WHERE {completed_disbursal()} AND disbursed_at IS NOT NULL
    GROUP BY 1 ORDER BY 1
"""


def fetch_monthly_disbursed() -> list[dict]:
    return _rollup_or_live(rollups.monthly_count("disbursed"), _SQL_MONTHLY_DISBURSED)
