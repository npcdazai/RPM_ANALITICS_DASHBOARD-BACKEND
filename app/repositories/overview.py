"""Overview — SQL only. See docs/architecture/three-layer-refactor.md §5.

Each fetch takes pre-built SQL fragments produced by the service (platform
CTEs, platform filter clauses, interpolated date clauses). Repo never builds
dates or calls platform_cte / pf_users — those stay in services/overview.py
so the SQL side has no datetime / domain dependencies.
"""
# 01-Dec-2026 (validation F7): fees are counted from the completed assessment-fee PAYMENTS (billing_payments),
# the same source as the Intel pages, instead of billing_assessment_fees.assessment_fee_confirmed (that flag lags:
# Nov 87,775 flagged vs 87,906 paid). The subquery keeps the old column names so the queries below are unchanged.
from app.core.database import run_query
from app.services._sql.disbursed import LOAN_STATUS_SQL, completed_disbursal
from app.repositories import rollups


def _rollup_or_live(rows, sql: str):
    """Rollup rows when the rollup is ready, else the original live query."""
    return rows if rows is not None else run_query(sql)


def repeat_fee_expr(b: str = "b") -> str:
    """1 when the paid, confirmed assessment fee `b` is NOT the user's first,
    else 0. Same meaning as the former
        ROW_NUMBER() OVER (PARTITION BY user_id ORDER BY processing_fee_paid_at) <> 1
    but evaluated only for the rows a query reports (an indexed lookup on
    user_id) instead of ranking every paid fee in history (~165k rows sorted
    per request). Ties on processing_fee_paid_at, which the window broke
    arbitrarily, now go to the lower kyc_id."""
    return f"""CASE WHEN EXISTS (
            SELECT 1 FROM (SELECT p.user_id, p.kyc_id, p.amount AS assessment_fee_amount, p.completed_at AS processing_fee_paid_at, TRUE AS assessment_fee_confirmed, p.completed_at AS created_at FROM billing_payments p WHERE p.payment_type = 'assessment_fee' AND p.status = 'completed' AND NOT COALESCE(p.is_simulation, FALSE)) e
            WHERE e.user_id = {b}.user_id
              AND e.assessment_fee_confirmed = true
              AND e.processing_fee_paid_at IS NOT NULL
              AND (e.processing_fee_paid_at < {b}.processing_fee_paid_at
                   OR (e.processing_fee_paid_at = {b}.processing_fee_paid_at AND e.kyc_id < {b}.kyc_id))
        ) THEN 1 ELSE 0 END"""


def _kpis_from_rollups() -> dict | None:
    """All-platform KPIs from rollups.headline_totals() (one query: rollup
    days + live tail, same filters as the live query below; `pending` has no
    date and is counted live inside it). None when the rollups are not ready."""
    t = rollups.headline_totals()
    if t is None:
        return None
    return {
        "total_signups": t["signups"], "total_kyc": t["kyc"],
        "total_fees": t["fees"], "total_fees_amt": t["fees_amount"],
        "total_disb": t["disbursed"], "total_disb_amt": t["disbursed_amount"],
        "total_net": t["disbursed_amount2"], "pending": t["pending"],
    }


def fetch_kpis(cte: str, pf_ph: str, pf_uid: str, pf_lid: str) -> dict:
    """One pass per table (COUNT/SUM ... FILTER) instead of one scalar
    subquery per KPI; rollups when no platform filter applies."""
    if not cte:
        row = _kpis_from_rollups()
        if row is not None:
            return row
    done = f"{completed_disbursal()} AND disbursed_at IS NOT NULL"
    return run_query(f"""
        {cte}
        SELECT u.total_signups, k.total_kyc, f.total_fees, f.total_fees_amt,
               d.total_disb, d.total_disb_amt, d.total_net, d.pending
        FROM (SELECT COUNT(*) AS total_signups FROM core_users WHERE 1=1 {pf_ph}) u,
             (SELECT COUNT(*) AS total_kyc FROM kyc_profiles WHERE 1=1 {pf_uid}) k,
             (SELECT COUNT(*) AS total_fees, COALESCE(SUM(assessment_fee_amount), 0) AS total_fees_amt
              FROM (SELECT p.user_id, p.kyc_id, p.amount AS assessment_fee_amount, p.completed_at AS processing_fee_paid_at, TRUE AS assessment_fee_confirmed, p.completed_at AS created_at FROM billing_payments p WHERE p.payment_type = 'assessment_fee' AND p.status = 'completed' AND NOT COALESCE(p.is_simulation, FALSE)) billing_assessment_fees
              WHERE assessment_fee_confirmed = true AND processing_fee_paid_at IS NOT NULL {pf_uid}) f,
             (SELECT COUNT(*) FILTER (WHERE {done}) AS total_disb,
                     COALESCE(SUM(amount) FILTER (WHERE {done}), 0) AS total_disb_amt,
                     COALESCE(SUM(net_disbursed_amount) FILTER (WHERE {done}), 0) AS total_net,
                     COUNT(*) FILTER (WHERE status = 'pending') AS pending
              FROM lending_loan_disbursements
              WHERE status IN ('completed', 'pending') {pf_lid}) d
    """)[0]


def fetch_hourly(pfu: str) -> list[dict]:
    return run_query(f"""
        SELECT
            EXTRACT(HOUR FROM created_at) AS hour,
            COUNT(*) FILTER (WHERE created_at >= CURRENT_DATE) AS today,
            COUNT(*) FILTER (WHERE created_at >= CURRENT_DATE - INTERVAL '1 day'
                               AND created_at < CURRENT_DATE) AS yesterday
        FROM core_users
        WHERE created_at >= CURRENT_DATE - INTERVAL '1 day' {pfu}
        GROUP BY 1 ORDER BY 1
    """)


def fetch_hourly_fees(cte: str, pf_uid: str) -> list[dict]:
    return run_query(f"""
        {cte}
        SELECT
            EXTRACT(HOUR FROM processing_fee_paid_at) AS hour,
            COUNT(*) FILTER (WHERE processing_fee_paid_at >= CURRENT_DATE) AS today,
            COUNT(*) FILTER (WHERE processing_fee_paid_at >= CURRENT_DATE - INTERVAL '1 day'
                               AND processing_fee_paid_at < CURRENT_DATE) AS yesterday,
            COALESCE(SUM(assessment_fee_amount) FILTER (WHERE processing_fee_paid_at >= CURRENT_DATE), 0) AS today_amt,
            COALESCE(SUM(assessment_fee_amount) FILTER (
                WHERE processing_fee_paid_at >= CURRENT_DATE - INTERVAL '1 day'
                  AND processing_fee_paid_at < CURRENT_DATE), 0) AS yesterday_amt
        FROM (SELECT p.user_id, p.kyc_id, p.amount AS assessment_fee_amount, p.completed_at AS processing_fee_paid_at, TRUE AS assessment_fee_confirmed, p.completed_at AS created_at FROM billing_payments p WHERE p.payment_type = 'assessment_fee' AND p.status = 'completed' AND NOT COALESCE(p.is_simulation, FALSE)) billing_assessment_fees
        WHERE assessment_fee_confirmed = true
          AND processing_fee_paid_at >= CURRENT_DATE - INTERVAL '1 day' {pf_uid}
        GROUP BY 1 ORDER BY 1
    """)


def fetch_today(full_cte: str, pf_ph: str, pf_uid: str, pf_lid: str) -> dict:
    """`full_cte` already includes all the WITH … (no WITH keyword if cte was
    empty, with WITH if the service wrapped it; service owns that join).

    Today / yesterday counts and amounts come from ONE scan per table
    (_su, _ky, _af, _dd: COUNT/SUM … FILTER over the two-day window) instead
    of 2-4 sibling scalar subqueries per table with the same filter — e.g.
    billing_assessment_fees was seq-scanned 4 times (measured 2026-11-25).
    Same predicates, so the same numbers."""
    return run_query(f"""
        {full_cte},
        _su AS (
            SELECT COUNT(*) FILTER (WHERE created_at >= CURRENT_DATE) AS today_signups,
                   COUNT(*) FILTER (WHERE created_at < CURRENT_DATE) AS yesterday_signups
            FROM core_users
            WHERE created_at >= CURRENT_DATE - INTERVAL '1 day' {pf_ph}
        ),
        _ky AS (
            SELECT COUNT(*) FILTER (WHERE created_at >= CURRENT_DATE) AS today_kyc,
                   COUNT(*) FILTER (WHERE created_at < CURRENT_DATE) AS yesterday_kyc
            FROM kyc_profiles
            WHERE created_at >= CURRENT_DATE - INTERVAL '1 day' {pf_uid}
        ),
        _af AS (
            SELECT COUNT(*) FILTER (WHERE processing_fee_paid_at >= CURRENT_DATE) AS today_fees,
                   COUNT(*) FILTER (WHERE processing_fee_paid_at < CURRENT_DATE) AS yesterday_fees,
                   COALESCE(SUM(assessment_fee_amount) FILTER (WHERE processing_fee_paid_at >= CURRENT_DATE), 0) AS today_fees_amt,
                   COALESCE(SUM(assessment_fee_amount) FILTER (WHERE processing_fee_paid_at < CURRENT_DATE), 0) AS yesterday_fees_amt
            FROM (SELECT p.user_id, p.kyc_id, p.amount AS assessment_fee_amount, p.completed_at AS processing_fee_paid_at, TRUE AS assessment_fee_confirmed, p.completed_at AS created_at FROM billing_payments p WHERE p.payment_type = 'assessment_fee' AND p.status = 'completed' AND NOT COALESCE(p.is_simulation, FALSE)) billing_assessment_fees
            WHERE assessment_fee_confirmed = true
              -- yesterday + today (IST). Written on the IST day so it is a range
              -- scan of idx_payments_day; `completed_at >= CURRENT_DATE - 1` made
              -- the planner walk idx_payments_kyc instead (3x the pages, 02-Dec-2026)
              AND ((processing_fee_paid_at AT TIME ZONE 'Asia/Kolkata')::date BETWEEN CURRENT_DATE - 1 AND CURRENT_DATE) {pf_uid}
        ),
        _dd AS (
            SELECT COUNT(*) FILTER (WHERE disbursed_at >= CURRENT_DATE) AS today_disb,
                   COUNT(*) FILTER (WHERE disbursed_at < CURRENT_DATE) AS yesterday_disb,
                   COALESCE(SUM(amount) FILTER (WHERE disbursed_at >= CURRENT_DATE), 0) AS today_disb_amt,
                   COALESCE(SUM(amount) FILTER (WHERE disbursed_at < CURRENT_DATE), 0) AS yesterday_disb_amt
            FROM lending_loan_disbursements
            WHERE {completed_disbursal()} AND disbursed_at >= CURRENT_DATE - INTERVAL '1 day' {pf_lid}
        )
        SELECT
            (SELECT today_signups FROM _su) AS today_signups,
            (SELECT yesterday_signups FROM _su) AS yesterday_signups,
            (SELECT today_kyc FROM _ky) AS today_kyc,
            (SELECT yesterday_kyc FROM _ky) AS yesterday_kyc,
            (SELECT today_fees FROM _af) AS today_fees,
            (SELECT yesterday_fees FROM _af) AS yesterday_fees,
            (SELECT today_fees_amt FROM _af) AS today_fees_amt,
            (SELECT yesterday_fees_amt FROM _af) AS yesterday_fees_amt,
            (SELECT today_disb FROM _dd) AS today_disb,
            (SELECT yesterday_disb FROM _dd) AS yesterday_disb,
            (SELECT today_disb_amt FROM _dd) AS today_disb_amt,
            (SELECT yesterday_disb_amt FROM _dd) AS yesterday_disb_amt,
            (SELECT COUNT(*) FILTER (WHERE rn = 1 AND disbursed_at >= CURRENT_DATE) FROM _disb_filtered) AS today_disb_fresh,
            (SELECT COUNT(*) FILTER (WHERE rn != 1 AND disbursed_at >= CURRENT_DATE) FROM _disb_filtered) AS today_disb_repeat,
            (SELECT COALESCE(SUM(amount) FILTER (WHERE rn = 1 AND disbursed_at >= CURRENT_DATE), 0) FROM _disb_filtered) AS today_disb_fresh_amt,
            (SELECT COALESCE(SUM(amount) FILTER (WHERE rn != 1 AND disbursed_at >= CURRENT_DATE), 0) FROM _disb_filtered) AS today_disb_repeat_amt,
            (SELECT COUNT(*) FILTER (WHERE rn = 1 AND disbursed_at >= CURRENT_DATE - INTERVAL '1 day' AND disbursed_at < CURRENT_DATE) FROM _disb_filtered) AS yesterday_disb_fresh,
            (SELECT COUNT(*) FILTER (WHERE rn != 1 AND disbursed_at >= CURRENT_DATE - INTERVAL '1 day' AND disbursed_at < CURRENT_DATE) FROM _disb_filtered) AS yesterday_disb_repeat,
            (SELECT COALESCE(SUM(amount) FILTER (WHERE rn = 1 AND disbursed_at >= CURRENT_DATE - INTERVAL '1 day' AND disbursed_at < CURRENT_DATE), 0) FROM _disb_filtered) AS yesterday_disb_fresh_amt,
            (SELECT COALESCE(SUM(amount) FILTER (WHERE rn != 1 AND disbursed_at >= CURRENT_DATE - INTERVAL '1 day' AND disbursed_at < CURRENT_DATE), 0) FROM _disb_filtered) AS yesterday_disb_repeat_amt,
            (SELECT today_repayments         FROM _rep) AS today_repayments,
            (SELECT yesterday_repayments     FROM _rep) AS yesterday_repayments,
            (SELECT today_repayments_amt     FROM _rep) AS today_repayments_amt,
            (SELECT yesterday_repayments_amt FROM _rep) AS yesterday_repayments_amt,
            (SELECT today_repayments_full    FROM _rep) AS today_repayments_full,
            (SELECT today_repayments_partial FROM _rep) AS today_repayments_partial,
            (SELECT today_latest_payment     FROM _rep) AS today_latest_payment,
            (SELECT today_fees_first         FROM _fees) AS today_fees_first,
            (SELECT today_fees_repeat        FROM _fees) AS today_fees_repeat,
            (SELECT today_fees_first_amt     FROM _fees) AS today_fees_first_amt,
            (SELECT today_fees_repeat_amt    FROM _fees) AS today_fees_repeat_amt,
            (SELECT yesterday_fees_first     FROM _fees) AS yesterday_fees_first,
            (SELECT yesterday_fees_repeat    FROM _fees) AS yesterday_fees_repeat,
            (SELECT yesterday_fees_first_amt FROM _fees) AS yesterday_fees_first_amt,
            (SELECT yesterday_fees_repeat_amt FROM _fees) AS yesterday_fees_repeat_amt
    """)[0]


_SQL_READY_FOR_DISBURSEMENT = """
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
    )
    SELECT COUNT(*) AS cnt, COALESCE(SUM(x.amt), 0) AS amt
    FROM wf
    LEFT JOIN LATERAL (
        SELECT SUM(d.amount) AS amt
        FROM lending_loans l
        JOIN lending_loan_disbursements d
               ON d.loan_id = l.loan_id AND d.status = 'pending'
        WHERE l.application_id = wf.application_id
    ) x ON TRUE
"""


def fetch_ready_for_disbursement() -> dict:
    return run_query(_SQL_READY_FOR_DISBURSEMENT)[0]


def fetch_range(cte: str, su_filter: str, kyc_filter: str,
                fee_filter: str, dis_filter: str, rep_filter: str) -> dict:
    return run_query(f"""
        {cte}
        SELECT
            (SELECT COUNT(*) FROM core_users WHERE {su_filter}) AS signups,
            (SELECT COUNT(*) FROM kyc_profiles WHERE {kyc_filter}) AS profiles,
            (SELECT COUNT(*) FROM (SELECT p.user_id, p.kyc_id, p.amount AS assessment_fee_amount, p.completed_at AS processing_fee_paid_at, TRUE AS assessment_fee_confirmed, p.completed_at AS created_at FROM billing_payments p WHERE p.payment_type = 'assessment_fee' AND p.status = 'completed' AND NOT COALESCE(p.is_simulation, FALSE)) billing_assessment_fees WHERE {fee_filter}) AS fees,
            (SELECT COALESCE(SUM(assessment_fee_amount), 0) FROM (SELECT p.user_id, p.kyc_id, p.amount AS assessment_fee_amount, p.completed_at AS processing_fee_paid_at, TRUE AS assessment_fee_confirmed, p.completed_at AS created_at FROM billing_payments p WHERE p.payment_type = 'assessment_fee' AND p.status = 'completed' AND NOT COALESCE(p.is_simulation, FALSE)) billing_assessment_fees WHERE {fee_filter}) AS fees_amt,
            (SELECT COUNT(*) FROM lending_loan_disbursements WHERE {dis_filter}) AS disbursals,
            (SELECT COALESCE(SUM(amount), 0) FROM lending_loan_disbursements WHERE {dis_filter}) AS disbursals_amt,
            (SELECT COUNT(*) FROM billing_payments WHERE {rep_filter}) AS repayments,
            (SELECT COALESCE(SUM(amount), 0) FROM billing_payments WHERE {rep_filter}) AS repayments_amt
    """)[0]


def fetch_signups_split(d_su: str) -> dict:
    """Signups by platform for the platform summary, as its own statement so
    the service can run it in parallel with the fee/disbursal query (it is a
    ~250k-row scan of core_users per month on its own)."""
    return run_query(f"""
        SELECT COUNT(*) AS su_all,
               COUNT(*) FILTER (WHERE platform = 'web') AS su_web,
               COUNT(*) FILTER (WHERE platform IN ('mobile', 'android', 'ios')) AS su_app,
               COUNT(*) FILTER (WHERE platform IS NULL
                                OR platform NOT IN ('web', 'mobile', 'android', 'ios')) AS su_unknown
        FROM core_users WHERE {d_su}
    """)[0]


def fetch_platform_rest(d_rep: str, fee_lo: str, fee_hi: str) -> dict:
    """The parts of the platform summary the daily rollup does not carry:
    fees by platform, disbursals (first / repeat) and repayments by platform.
    The fee platform is the payment's own platform: on production it equals
    the KYC's latest fee platform (the full query's rule) for every fee —
    0 of 88,273 differed in Nov-2026, and every completed fee is 'web'."""
    return run_query(f"""
        WITH _fee_p AS (
            SELECT COUNT(*) FILTER (WHERE p.platform = 'web') AS fee_web,
                   COUNT(*) FILTER (WHERE p.platform = 'mobile') AS fee_app,
                   COUNT(*) FILTER (WHERE p.platform IS NULL OR p.platform NOT IN ('web', 'mobile')) AS fee_unknown
            FROM billing_payments p
            WHERE p.payment_type = 'assessment_fee' AND p.status = 'completed'
              AND NOT COALESCE(p.is_simulation, FALSE) AND p.completed_at IS NOT NULL
              AND p.completed_at >= {fee_lo} AND p.completed_at < {fee_hi}
        ),
        _ranked AS (
            SELECT d.amount, d.disbursed_at,
                   ROW_NUMBER() OVER (PARTITION BY l.customer_id
                                      ORDER BY d.disbursed_at ASC, d.loan_id ASC) AS rn
            FROM lending_loan_disbursements d
            JOIN lending_loans l ON l.loan_id = d.loan_id
            WHERE d.status = 'completed' AND l.status IN {LOAN_STATUS_SQL}
        ),
        _db AS (
            SELECT COUNT(*) AS dis_all, COALESCE(SUM(amount), 0) AS dis_amt_all,
                   COUNT(*) FILTER (WHERE rn = 1) AS disb_first_all,
                   COALESCE(SUM(amount) FILTER (WHERE rn = 1), 0) AS disb_first_amt_all,
                   COUNT(*) FILTER (WHERE rn <> 1) AS disb_repeat_all,
                   COALESCE(SUM(amount) FILTER (WHERE rn <> 1), 0) AS disb_repeat_amt_all
            FROM _ranked WHERE disbursed_at >= {fee_lo} AND disbursed_at < {fee_hi}
        ),
        _rp AS (
            SELECT COUNT(*) AS rep_all,
                   COUNT(*) FILTER (WHERE platform = 'web') AS rep_web,
                   COUNT(*) FILTER (WHERE platform = 'mobile') AS rep_app,
                   COUNT(*) FILTER (WHERE platform IS NULL OR platform NOT IN ('web', 'mobile')) AS rep_unknown
            FROM billing_payments WHERE {d_rep}
        )
        SELECT * FROM _fee_p, _db, _rp
    """)[0]


_AF_DONE = ("{a}.payment_type = 'assessment_fee' AND {a}.status = 'completed' "
            "AND NOT COALESCE({a}.is_simulation, FALSE) AND {a}.completed_at IS NOT NULL")


def fetch_platform_summary(d_su: str, d_rep: str, fee_lo: str, fee_hi: str, *, live_signups: bool = True) -> dict:
    """The All/Web/App bifurcation query. See services for construction notes.

    01-Dec-2026 rewrite (73 s -> seconds on production, same numbers):
    the fee window used two correlated lookups PER fee row (~88k rows/month):
    an EXISTS over the user's fees ("is there an earlier one?") and a sorted
    LATERAL over the KYC's payments ("latest platform"). Both are now
    set-based: the users' fee history is sorted ONCE and window functions give
    every fee its user's first fee time and the lowest kyc_id at its own time
    (the old tie-break); one DISTINCT ON pass gives the latest platform per KYC
    (hash-joined).
      repeat  <=>  paid_at > first_at  OR  (paid_at = first_at AND kyc_id > min_kyc)
    which is exactly the old EXISTS (strictly earlier time, or same time and a
    lower kyc_id; NULL kyc_ids never compare, as before).
    `live_signups=False` skips the core_users scan (the service then takes
    signups by platform from the daily rollup)."""
    su_cte = f"""
        _su AS (
            SELECT COUNT(*) AS su_all,
                   COUNT(*) FILTER (WHERE platform = 'web') AS su_web,
                   COUNT(*) FILTER (WHERE platform IN ('mobile', 'android', 'ios')) AS su_app,
                   COUNT(*) FILTER (WHERE platform IS NULL
                                    OR platform NOT IN ('web', 'mobile', 'android', 'ios')) AS su_unknown
            FROM core_users WHERE {d_su}
        ),""" if live_signups else """
        _su AS (SELECT NULL::bigint AS su_all, NULL::bigint AS su_web,
                       NULL::bigint AS su_app, NULL::bigint AS su_unknown),"""
    return run_query(f"""
        WITH
        _fee_src AS MATERIALIZED (
            SELECT p.user_id, p.kyc_id, p.amount AS payable_amount, p.completed_at AS paid_at
            FROM billing_payments p
            WHERE {_AF_DONE.format(a='p')}
              AND p.completed_at >= {fee_lo}
              AND p.completed_at < {fee_hi}
        ),
        -- Every fee of the users who paid in the window (whole history up to
        -- the window's end), sorted ONCE by (user, time): window functions give
        -- each row its user's first fee time and the lowest kyc_id at its own
        -- time. No join between the two sets, so a row-count misestimate
        -- cannot turn it into a nested loop (the first rewrite did: 33x
        -- underestimated fee rows -> 88k x 80k join filter).
        _hist AS MATERIALIZED (
            SELECT e.user_id, e.kyc_id, e.amount, e.completed_at,
                   MIN(e.completed_at) OVER (PARTITION BY e.user_id)                AS first_at,
                   MIN(e.kyc_id)       OVER (PARTITION BY e.user_id, e.completed_at) AS min_kyc_same_time
            FROM billing_payments e
            WHERE {_AF_DONE.format(a='e')}
              AND e.completed_at < {fee_hi}
              AND e.user_id IS NOT NULL
              -- deliberately NOT restricted to the window's users: a month
              -- holds ~88k of them, and one probe each (index + heap fetch on
              -- this disk-bound DB) was 3-9x slower than reading every fee
              -- once and sorting (measured 01-Dec-2026, identical results).
        ),
        -- latest completed assessment-fee platform per KYC (one sorted pass)
        _plat AS (
            SELECT DISTINCT ON (bp.kyc_id) bp.kyc_id, bp.platform
            FROM billing_payments bp
            WHERE bp.payment_type = 'assessment_fee' AND bp.status = 'completed'
              AND bp.kyc_id IS NOT NULL      -- one sorted pass, no per-KYC probes (see _hist)
            ORDER BY bp.kyc_id, bp.completed_at DESC NULLS LAST
        ),
        -- the window's fees with their repeat flag, straight from the sorted
        -- history (no join); fees without a user can have no earlier fee -> 0
        _win AS (
            SELECT h.amount AS payable_amount, h.kyc_id,
                   CASE WHEN h.completed_at > h.first_at
                          OR (h.completed_at = h.first_at AND h.kyc_id > h.min_kyc_same_time)
                        THEN 1 ELSE 0 END AS repeat_count
            FROM _hist h
            WHERE h.completed_at >= {fee_lo}
            UNION ALL
            SELECT s.payable_amount, s.kyc_id, 0 FROM _fee_src s WHERE s.user_id IS NULL
        ),
        _fee_win AS (
            SELECT w.payable_amount, w.repeat_count, pl.platform
            FROM _win w
            LEFT JOIN _plat pl ON pl.kyc_id = w.kyc_id
        ),
        _fee_agg AS (
            SELECT COUNT(*) AS fee_all,
                   COUNT(*) FILTER (WHERE platform = 'web') AS fee_web,
                   COUNT(*) FILTER (WHERE platform = 'mobile') AS fee_app,
                   COUNT(*) FILTER (WHERE platform IS NULL OR platform NOT IN ('web', 'mobile')) AS fee_unknown,
                   COUNT(*) FILTER (WHERE repeat_count = 0) AS fee_first_all,
                   COUNT(*) FILTER (WHERE repeat_count != 0) AS fee_repeat_all,
                   COALESCE(SUM(payable_amount) FILTER (WHERE repeat_count = 0), 0) AS fee_first_amt_all,
                   COALESCE(SUM(payable_amount) FILTER (WHERE repeat_count != 0), 0) AS fee_repeat_amt_all
            FROM _fee_win
        ),
        _ranked_disbursements AS (
            SELECT
                l.customer_id,
                d.loan_id,
                d.amount,
                d.disbursed_at,
                ROW_NUMBER() OVER (
                    PARTITION BY l.customer_id
                    ORDER BY d.disbursed_at ASC, d.loan_id ASC   -- deterministic on ties
                ) AS rn
            FROM lending_loan_disbursements d
            JOIN lending_loans l ON l.loan_id = d.loan_id
            WHERE d.status = 'completed' AND l.status IN {LOAN_STATUS_SQL}
        ),
        _disb_breakdown AS (
            SELECT
                COUNT(*) AS disb_all,
                COALESCE(SUM(amount), 0) AS disb_amt_all,
                COUNT(*) FILTER (WHERE rn = 1) AS disb_first_all,
                COALESCE(SUM(amount) FILTER (WHERE rn = 1), 0) AS disb_first_amt_all,
                COUNT(*) FILTER (WHERE rn <> 1) AS disb_repeat_all,
                COALESCE(SUM(amount) FILTER (WHERE rn <> 1), 0) AS disb_repeat_amt_all
            FROM _ranked_disbursements r
            WHERE r.disbursed_at >= {fee_lo}
              AND r.disbursed_at < {fee_hi}
        ),
        {su_cte}
        _rp AS (
            SELECT COUNT(*) AS rep_all,
                   COUNT(*) FILTER (WHERE platform = 'web') AS rep_web,
                   COUNT(*) FILTER (WHERE platform = 'mobile') AS rep_app,
                   COUNT(*) FILTER (WHERE platform IS NULL OR platform NOT IN ('web', 'mobile')) AS rep_unknown
            FROM billing_payments WHERE {d_rep}
        )
        SELECT s.su_all, s.su_web, s.su_app, s.su_unknown,
               f.fee_all, f.fee_web, f.fee_app, f.fee_unknown,
               db.disb_all AS dis_all, db.disb_amt_all AS dis_amt_all,
               db.disb_first_all, db.disb_first_amt_all, db.disb_repeat_all, db.disb_repeat_amt_all,
               rp.rep_all, rp.rep_web, rp.rep_app, rp.rep_unknown,
               f.fee_first_all, f.fee_repeat_all, f.fee_first_amt_all, f.fee_repeat_amt_all
        FROM _su s, _fee_agg f, _disb_breakdown db, _rp rp
    """)[0]


_SQL_MONTHLY_SIGNUPS = """
    SELECT TO_CHAR(created_at, 'YYYY-MM') AS month, COUNT(*) AS cnt
    FROM core_users WHERE created_at IS NOT NULL
    GROUP BY 1 ORDER BY 1
"""

_SQL_MONTHLY_KYC = """
    SELECT TO_CHAR(created_at, 'YYYY-MM') AS month, COUNT(*) AS kyc_cnt
    FROM kyc_profiles WHERE created_at IS NOT NULL
    GROUP BY 1 ORDER BY 1
"""

_SQL_MONTHLY_FEES = """
    SELECT
        TO_CHAR(processing_fee_paid_at, 'YYYY-MM') AS month,
        COUNT(*) AS fees_cnt,
        COALESCE(SUM(assessment_fee_amount), 0) AS fees_total
    FROM (SELECT p.user_id, p.kyc_id, p.amount AS assessment_fee_amount, p.completed_at AS processing_fee_paid_at, TRUE AS assessment_fee_confirmed, p.completed_at AS created_at FROM billing_payments p WHERE p.payment_type = 'assessment_fee' AND p.status = 'completed' AND NOT COALESCE(p.is_simulation, FALSE)) billing_assessment_fees
    WHERE assessment_fee_confirmed = true AND processing_fee_paid_at IS NOT NULL
    GROUP BY 1 ORDER BY 1
"""

_SQL_MONTHLY_DISB = f"""
    SELECT TO_CHAR(disbursed_at, 'YYYY-MM') AS month,
           COUNT(*) AS cnt, SUM(amount) AS total, SUM(net_disbursed_amount) AS net
    FROM lending_loan_disbursements
    WHERE {completed_disbursal()} AND disbursed_at IS NOT NULL
    GROUP BY 1 ORDER BY 1
"""


def fetch_monthly_signups() -> list[dict]:
    return _rollup_or_live(rollups.monthly_count("signups"), _SQL_MONTHLY_SIGNUPS)


def fetch_monthly_kyc() -> list[dict]:
    return _rollup_or_live(rollups.monthly_count("kyc_profiles", "kyc_cnt"), _SQL_MONTHLY_KYC)


def fetch_monthly_fees() -> list[dict]:
    return _rollup_or_live(rollups.overview_monthly_fees(), _SQL_MONTHLY_FEES)


def fetch_monthly_disb() -> list[dict]:
    return _rollup_or_live(rollups.disb_monthly(("cnt", "total", "net")), _SQL_MONTHLY_DISB)
