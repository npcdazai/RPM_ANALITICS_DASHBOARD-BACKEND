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
from app.services._sql.journeys import not_test_predicate


def _rollup_or_live(rows, sql: str):
    """Rollup rows when the rollup is ready, else the original live query."""
    return rows if rows is not None else run_query(sql)


# ── /stages (cohort mode) ─────────────────────────────────────────────────────
def fetch_stages_cohort(date_from, date_to, codes: list[str]) -> list[dict]:
    """Sign-up cohort funnel, one row per journey (11-Dec-2026, N2 + N10).

    Cohort = application journeys started on an IST day in the range
    (journey_workflows.created_at) — the MIS portal's definition of a
    signup (mis_portal intel/data.py: signup_at = journey created_at, one
    row per journey; test users excluded). It used to be core_users created
    in the range, placed at their LATEST journey only, so a user disbursed
    on an earlier application who then restarted fell out of Disbursed.
    Each journey is placed at the furthest point it reached: its step, its
    first completed non-simulated AF payment (billing_payments, via the
    application's KYC), and a genuinely disbursed loan on the application
    (disbursed.py rule). Fresh/repeat: repeat = the customer already had a
    disbursed loan before this AF payment (MIS `repeat_af`).
    Row shape unchanged (cohort_users = journeys)."""
    if date_from and date_to:
        w_where = ("AND w.created_at >= %(date_from)s::date "
                   "AND w.created_at < %(date_to)s::date + 1")
        params = {"date_from": date_from, "date_to": date_to}
    else:
        w_where = ""
        params = {}

    return run_query(f"""
        WITH cohort AS MATERIALIZED (
            SELECT w.workflow_id, w.user_id, w.application_id, w.overall_status,
                   array_position(%(codes)s::text[], w.current_step) AS cur_idx,
                   CASE WHEN w.overall_status = 'completed' AND w.current_step = 'disbursement'
                            THEN %(n_stages)s
                        ELSE COALESCE(array_position(%(codes)s::text[], w.current_step) - 1, 1) END AS prog
            FROM journey_workflows w
            WHERE {not_test_predicate('w.user_id')} {w_where}
        ),
        af AS (
            SELECT c.workflow_id, c.user_id, MIN(b.completed_at) AS paid_at
            FROM cohort c
            JOIN kyc_profiles k ON k.application_id = c.application_id
            JOIN billing_payments b ON b.kyc_id = k.kyc_id
             AND b.payment_type = 'assessment_fee' AND b.status = 'completed'
             AND NOT COALESCE(b.is_simulation, false)
            GROUP BY 1, 2
        ),
        disb AS (
            SELECT DISTINCT c.workflow_id
            FROM cohort c
            JOIN lending_loans l ON l.application_id = c.application_id AND l.status IN {LOAN_STATUS_SQL}
            JOIN lending_loan_disbursements d ON d.loan_id = l.loan_id AND d.status = 'completed'
        ),
        fee AS (
            SELECT af.workflow_id,
                   EXISTS (
                       SELECT 1 FROM lending_loans l
                       JOIN lending_loan_disbursements d ON d.loan_id = l.loan_id AND d.status = 'completed'
                       WHERE l.borrower_id = af.user_id AND l.status IN {LOAN_STATUS_SQL}
                         AND d.disbursed_at < af.paid_at
                   ) AS is_repeat
            FROM af
        ),
        u0 AS (
            SELECT c.workflow_id, c.cur_idx, c.overall_status,
                   COALESCE(fee.is_repeat, false) AS is_repeat,
                   (fee.workflow_id IS NOT NULL)  AS fee_matched,
                   GREATEST(c.prog,
                            CASE WHEN fee.workflow_id IS NOT NULL THEN %(af_idx)s END,
                            CASE WHEN disb.workflow_id IS NOT NULL THEN %(n_stages)s END) AS done_n
            FROM cohort c
            LEFT JOIN fee  ON fee.workflow_id  = c.workflow_id
            LEFT JOIN disb ON disb.workflow_id = c.workflow_id
        ),
        u AS (   -- rejected / waiting at a stage only if the journey has not got past it another way
            SELECT workflow_id, is_repeat, fee_matched, done_n,
                   CASE WHEN overall_status = 'rejected'    AND done_n < cur_idx THEN cur_idx END AS rejected_idx,
                   CASE WHEN overall_status = 'in_progress' AND done_n < cur_idx THEN cur_idx END AS pending_idx
            FROM u0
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
    """, {**params, "codes": codes, "n_stages": len(codes),
          "af_idx": codes.index("assessment_fee_payment") + 1})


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

    # "Repeat" for fees and disbursals (03-Dec-2026): the user's FIRST loan
    # predates the fee / this loan. One hash join against the borrowers'
    # first-loan dates (~18k) instead of a loan lookup per fee / disbursal:
    # identical results, A.F. paid 90 days 0.65 s -> 0.22 s.
    # Sign-ups (03-Dec-2026): the daily `signups` rollup (the same core_users
    # count) + a live tail for yesterday/today; live COUNT when not ready.
    # Identical results; 90 days 128 ms -> 3 ms.
    signups_n = rollups.signups_count(date_from, date_to)
    if signups_n is not None:
        signups_sql = "SELECT 'signups' AS k, 'login_signup' AS code, %(signups_n)s::bigint AS n, 0 AS rep"
        params = {**params, "signups_n": signups_n}
    else:
        signups_sql = (f"SELECT 'signups' AS k, 'login_signup' AS code, COUNT(*) AS n, 0 AS rep "
                       f"FROM core_users u WHERE {_in('u.created_at')}")
    rows = run_query(f"""
        WITH _first_loan AS MATERIALIZED (
            SELECT borrower_id, MIN(created_at) AS first_at FROM lending_loans GROUP BY 1
        )
        {signups_sql}

        UNION ALL
        -- 11-Dec-2026 (N6): AF = completed, non-simulated assessment-fee payments by completed_at
        -- (Fees page, Intel and the MIS portal), not the lagging confirmed flag on billing_assessment_fees.
        SELECT 'af_paid', 'assessment_fee_payment', COUNT(*),
               COUNT(*) FILTER (WHERE fl.first_at < b.completed_at)
        FROM billing_payments b
        LEFT JOIN _first_loan fl ON fl.borrower_id = b.user_id
        WHERE b.payment_type = 'assessment_fee' AND b.status = 'completed'
          AND NOT COALESCE(b.is_simulation, false)
          AND {_in('b.completed_at')}

        UNION ALL
        SELECT 'disbursed', 'disbursement', COUNT(*),
               COUNT(*) FILTER (WHERE fl.first_at < l.created_at)   -- an earlier loan exists
        FROM lending_loan_disbursements d
        JOIN lending_loans l ON l.loan_id = d.loan_id
        LEFT JOIN _first_loan fl ON fl.borrower_id = l.borrower_id
        WHERE d.status = 'completed' AND l.status IN {LOAN_STATUS_SQL}
          AND {_in('d.disbursed_at')}

        UNION ALL
        SELECT 'rejected', w.current_step, COUNT(*), 0
        FROM journey_workflows w
        WHERE w.overall_status = 'rejected'
          AND {_in("COALESCE(w.last_activity_at, w.updated_at)")}
        GROUP BY w.current_step
    """, params)
    # Step completions: daily rollup + live tail when ready (03-Dec-2026),
    # else live. Order kept: card-backed stages, steps, disbursed, rejected
    # (the service lets the card rows win over step rows with the same code).
    steps = rollups.activity_steps(date_from, date_to)
    if steps is None:
        steps = run_query(steps_live_sql(_in), params)
    head = [r for r in rows if r["k"] in ("signups", "af_paid")]
    tail = [r for r in rows if r["k"] not in ("signups", "af_paid")]
    return head + list(steps) + tail


def steps_ctes(in_range) -> str:
    """CTEs (no WITH) for completed steps per step_code in a range, with the
    repeat split; the final rows are STEPS_SELECT.

    "Repeat" = the journey's user had a loan created before the journey
    started, i.e. their FIRST loan predates it. Only borrowers can be repeat,
    so the repeat journeys are found once from the borrowers' first-loan dates
    (_rep). Totals are counted straight off idx_steps_completed_at (_st_tot);
    repeat counts read only the steps of the repeat journeys (_st_rep).
    `in_range(col)` returns the date predicate for a column."""
    return f"""
        _first_loan AS MATERIALIZED (
            SELECT borrower_id, MIN(created_at) AS first_at FROM lending_loans GROUP BY 1
        ),
        _rep AS MATERIALIZED (
            SELECT w.workflow_id
            FROM journey_workflows w
            JOIN _first_loan fl ON fl.borrower_id = w.user_id
            WHERE fl.first_at < w.workflow_started_at
        ),
        _st_tot AS (
            SELECT s.step_code, COUNT(*) AS n
            FROM journey_workflow_steps s
            WHERE s.status = 'completed' AND {in_range('s.completed_at')}
            GROUP BY s.step_code
        ),
        _st_rep AS (
            SELECT s.step_code, COUNT(*) AS n
            FROM _rep r
            JOIN journey_workflow_steps s ON s.workflow_id = r.workflow_id
            WHERE s.status = 'completed' AND {in_range('s.completed_at')}
            GROUP BY s.step_code
        )"""


STEPS_SELECT = """
        SELECT t.step_code AS code, t.n, COALESCE(rp.n, 0) AS rep
        FROM _st_tot t
        LEFT JOIN _st_rep rp ON rp.step_code IS NOT DISTINCT FROM t.step_code"""


def steps_live_sql(in_range) -> str:
    """The live step part of the activity funnel (k='step' rows)."""
    return f"WITH {steps_ctes(in_range)}\n        SELECT 'step' AS k, x.* FROM ({STEPS_SELECT}) x"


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
    # 11-Dec-2026 (N6): completed non-simulated AF payments by payment date (was the
    # assessment_fee_confirmed flag, bucketed by the fee row's created_at).
    row = run_query(
        f"SELECT COUNT(*) AS fees_paid "
        f"FROM billing_payments "
        f"WHERE payment_type = 'assessment_fee' AND status = 'completed' "
        f"AND NOT COALESCE(is_simulation, false) AND completed_at IS NOT NULL "
        f"{_d('completed_at', date_from, date_to)}"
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

# 11-Dec-2026 (N6): AF by PAYMENT month from completed, non-simulated payments.
_SQL_MONTHLY_FEES = """
    SELECT TO_CHAR(completed_at, 'YYYY-MM') AS month, COUNT(*) AS cnt
    FROM billing_payments
    WHERE payment_type = 'assessment_fee' AND status = 'completed'
      AND NOT COALESCE(is_simulation, false) AND completed_at IS NOT NULL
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
    return _rollup_or_live(rollups.monthly_count("af_paid"), _SQL_MONTHLY_FEES)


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
