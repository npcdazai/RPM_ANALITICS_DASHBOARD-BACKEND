# VERBATIM COPY of app/repositories/executive_overview.py at git HEAD (pre-rewrite).
# Used only by tests/db/test_exec_overview_parity.py as the reference implementation.
"""Executive overview — journey-grain SQL.

One row per `journey_workflows.workflow_id` (NOT per user). Mirrors
Manish's `intel.metrics.page_overview` + `agg()` function 1:1, which
loads the whole journey frame via `intel/data.py::JOURNEY_SQL` and then
derives KPIs as masks on that frame.

Matching Manish reference (canonical copy, 2026-11-11):
  * Journey frame   -> Mis_portal_manish/intel/data.py:19-92   (JOURNEY_SQL)
  * Derived flags   -> Mis_portal_manish/intel/data.py:163-195
  * KPI aggregates  -> Mis_portal_manish/intel/metrics.py:140-198 (agg)
  * Page layout     -> Mis_portal_manish/intel/metrics.py:265-329 (page_overview)
  * Lender split    -> Mis_portal_manish/intel/metrics.py:213-224 (lender_split)
  * Partner share   -> Mis_portal_manish/intel/metrics.py:81-118  (enrich)
  * Test exclusion  -> Mis_portal_manish/exclusions.py

Dates are validated ISO strings before they reach this file
(`clean_date_range` in the service). `channel` is the platform split
('all' | 'web' | 'app'), not UTM. `lender` is a short tag matched against
the journey's `lender` column.
"""
from app.core.database import run_query
from tests.legacy.journeys_head import journeys_cte

# NOTE: timezone rule matches the CURRENT app code (see journeys_head.py).
_IST = "AT TIME ZONE 'Asia/Kolkata'"


def _lender_mask(lender: str) -> str:
    """Builds a filter on the journey's `lender` field. Matches Manish's
    short-token comparison (`Fintree`, `Ruloans`) case-insensitively."""
    if not lender or lender == "all":
        return "TRUE"
    safe = lender.replace("'", "''").lower()
    return f"LOWER(COALESCE(lender, '')) LIKE '%{safe}%'"


def _period_mask(basis: str, d0: str, d1: str, event_col: str) -> str:
    """`cohort` -> signup in [d0, d1]; `event` -> `event_col` in [d0, d1]."""
    if basis == "cohort":
        col = "signup_at"
    else:
        col = event_col
    return (f"({col})::date BETWEEN '{d0}'::date AND '{d1}'::date")


# ────────────────────────── Aggregate (Manish agg) ──────────────────────────

def fetch_overview_agg(d0: str, d1: str, channel: str = "all",
                       lender: str = "all", basis: str = "cohort") -> dict:
    """One-shot aggregate over the journey frame. Mirrors `agg()`
    (metrics.py:140-198) — every KPI is a mask on `_j`.

    `basis`:
      * cohort -> everything filtered to journeys whose signup is in [d0, d1]
      * event  -> each KPI uses its own event date (af_at, disbursed_at, ...)
    """
    base = journeys_cte(channel)
    lf = _lender_mask(lender)

    if basis == "cohort":
        # Every selector is the signup-cohort subset (metrics.py:142-143)
        cohort_mask = (f"(signup_at)::date BETWEEN '{d0}'::date AND '{d1}'::date"
                       f" AND {lf}")
        af_mask       = f"({cohort_mask}) AND af_paid"
        disb_mask     = f"({cohort_mask}) AND disbursed"
        sub_mask      = f"({cohort_mask}) AND submitted"
        appr_mask     = f"({cohort_mask}) AND approved"
        rej_mask      = f"({cohort_mask}) AND lender_rejected"
        scr_mask      = f"({cohort_mask}) AND screening_exit"
        sig_mask      = cohort_mask
    else:
        # Each event gets its own date column (metrics.py:145-150)
        _in_sig = _period_mask("event", d0, d1, "signup_at")
        _in_af  = _period_mask("event", d0, d1, "af_at")
        _in_dis = _period_mask("event", d0, d1, "disbursed_at")
        _in_sub = _period_mask("event", d0, d1, "submitted_at")
        _in_appr = _period_mask("event", d0, d1, "approved_at")
        _in_act = _period_mask("event", d0, d1, "last_activity_at")
        sig_mask  = f"{_in_sig} AND {lf}"
        af_mask   = f"{_in_af}  AND {lf} AND af_paid"
        disb_mask = f"{_in_dis} AND {lf} AND disbursed"
        sub_mask  = f"{_in_sub} AND {lf} AND submitted"
        appr_mask = f"{_in_appr} AND {lf} AND approved"
        rej_mask  = (f"COALESCE(({_in_act}), FALSE) AND lender_rejected AND {lf}")
        scr_mask  = (f"COALESCE(({_in_act}), FALSE) AND screening_exit AND {lf}")

    sql = f"""
    WITH {base},
    _agg AS (
        SELECT
            COUNT(*) FILTER (WHERE {sig_mask})  AS signups,
            COUNT(*) FILTER (WHERE {af_mask})   AS af_paid,
            COUNT(*) FILTER (WHERE ({af_mask}) AND NOT repeat_af) AS new_af,
            COUNT(*) FILTER (WHERE ({af_mask}) AND repeat_af)     AS repeat_af,
            COALESCE(SUM(af_amount) FILTER (WHERE {af_mask}), 0)          AS af_amount,
            COALESCE(SUM(af_amount) FILTER (WHERE ({af_mask}) AND NOT repeat_af), 0) AS new_af_amt,
            COALESCE(SUM(af_amount) FILTER (WHERE ({af_mask}) AND repeat_af),     0) AS repeat_af_amt,
            COUNT(*) FILTER (WHERE {disb_mask}) AS disbursed,
            COUNT(*) FILTER (WHERE ({disb_mask}) AND NOT repeat_loan) AS new_disb,
            COUNT(*) FILTER (WHERE ({disb_mask}) AND repeat_loan)     AS repeat_disb,
            COALESCE(SUM(principal_amount) FILTER (WHERE {disb_mask}), 0)                      AS principal,
            COALESCE(SUM(principal_amount) FILTER (WHERE ({disb_mask}) AND NOT repeat_loan), 0) AS new_amt,
            COALESCE(SUM(principal_amount) FILTER (WHERE ({disb_mask}) AND repeat_loan), 0)     AS repeat_amt,
            COALESCE(SUM(processing_fee)   FILTER (WHERE {disb_mask}), 0)                      AS pf,
            COUNT(*) FILTER (WHERE {sub_mask})  AS submitted,
            COUNT(*) FILTER (WHERE {appr_mask}) AS approved,
            COUNT(*) FILTER (WHERE {rej_mask})  AS lender_rejected,
            COUNT(*) FILTER (WHERE {scr_mask})  AS screening_exit,
            -- cohort-only conversion inputs (metrics.py:190-197). Always on the signup cohort.
            COUNT(*) FILTER (
                WHERE (signup_at)::date BETWEEN '{d0}'::date AND '{d1}'::date AND {lf}
            ) AS cohort_signups,
            COUNT(*) FILTER (
                WHERE (signup_at)::date BETWEEN '{d0}'::date AND '{d1}'::date AND {lf}
                  AND af_paid
            ) AS cohort_af,
            COUNT(*) FILTER (
                WHERE (signup_at)::date BETWEEN '{d0}'::date AND '{d1}'::date AND {lf}
                  AND disbursed
            ) AS cohort_disb,
            COUNT(*) FILTER (
                WHERE (signup_at)::date BETWEEN '{d0}'::date AND '{d1}'::date AND {lf}
                  AND af_paid AND disbursed
            ) AS cohort_af_disb,
            -- fresh/repeat cohort conversions
            COUNT(*) FILTER (
                WHERE (signup_at)::date BETWEEN '{d0}'::date AND '{d1}'::date AND {lf}
                  AND NOT repeat_cust
            ) AS cohort_fresh,
            COUNT(*) FILTER (
                WHERE (signup_at)::date BETWEEN '{d0}'::date AND '{d1}'::date AND {lf}
                  AND NOT repeat_cust AND af_paid
            ) AS cohort_fresh_af,
            COUNT(*) FILTER (
                WHERE (signup_at)::date BETWEEN '{d0}'::date AND '{d1}'::date AND {lf}
                  AND NOT repeat_cust AND af_paid AND disbursed
            ) AS cohort_fresh_af_disb,
            COUNT(*) FILTER (
                WHERE (signup_at)::date BETWEEN '{d0}'::date AND '{d1}'::date AND {lf}
                  AND repeat_cust
            ) AS cohort_rep,
            COUNT(*) FILTER (
                WHERE (signup_at)::date BETWEEN '{d0}'::date AND '{d1}'::date AND {lf}
                  AND repeat_cust AND af_paid
            ) AS cohort_rep_af,
            COUNT(*) FILTER (
                WHERE (signup_at)::date BETWEEN '{d0}'::date AND '{d1}'::date AND {lf}
                  AND repeat_cust AND af_paid AND disbursed
            ) AS cohort_rep_af_disb
        FROM _j
    )
    SELECT * FROM _agg
    """
    return run_query(sql)[0]


# ────────────────────────── Partner AF split ──────────────────────────────

def fetch_partner_split(d0: str, d1: str, channel: str = "all",
                        lender: str = "all", basis: str = "cohort",
                        window_days: int = 30,
                        direct_channels: tuple = ("unknown",)) -> dict:
    """AF split into partner-eligible / partner-late / direct, from the
    journey frame. Mirrors `enrich()` (metrics.py:81-105).

    `direct_channels` = utm_source values treated as company-direct (AF
    retained 100% by QM). Read from `rules.direct_channels` by the service.
    """
    base = journeys_cte(channel)
    lf = _lender_mask(lender)
    direct_list = ", ".join(f"'{s.lower()}'" for s in direct_channels) or "'__none__'"
    if basis == "cohort":
        period = f"(signup_at)::date BETWEEN '{d0}'::date AND '{d1}'::date"
    else:
        period = f"(af_at)::date BETWEEN '{d0}'::date AND '{d1}'::date"
    sql = f"""
    WITH {base}
    SELECT
        COUNT(*) FILTER (
            WHERE {period} AND af_paid AND {lf}
              AND LOWER(COALESCE(utm_source,'')) NOT IN ({direct_list})
              AND (af_at - signup_at) <= interval '{int(window_days)} days'
        ) AS eligible_payers,
        COALESCE(SUM(af_amount) FILTER (
            WHERE {period} AND af_paid AND {lf}
              AND LOWER(COALESCE(utm_source,'')) NOT IN ({direct_list})
              AND (af_at - signup_at) <= interval '{int(window_days)} days'
        ), 0) AS eligible_amount,
        COUNT(*) FILTER (
            WHERE {period} AND af_paid AND {lf}
              AND LOWER(COALESCE(utm_source,'')) NOT IN ({direct_list})
              AND (af_at - signup_at) >  interval '{int(window_days)} days'
        ) AS late_payers,
        COALESCE(SUM(af_amount) FILTER (
            WHERE {period} AND af_paid AND {lf}
              AND LOWER(COALESCE(utm_source,'')) NOT IN ({direct_list})
              AND (af_at - signup_at) >  interval '{int(window_days)} days'
        ), 0) AS late_amount,
        COUNT(*) FILTER (
            WHERE {period} AND af_paid AND {lf}
              AND LOWER(COALESCE(utm_source,'')) IN ({direct_list})
        ) AS direct_payers,
        COALESCE(SUM(af_amount) FILTER (
            WHERE {period} AND af_paid AND {lf}
              AND LOWER(COALESCE(utm_source,'')) IN ({direct_list})
        ), 0) AS direct_amount
    FROM _j
    """
    return run_query(sql)[0]


# ────────────────────────── Lender split ─────────────────────────────────

def fetch_lender_split(d0: str, d1: str, channel: str = "all",
                       basis: str = "cohort") -> list[dict]:
    """One row per lender from the journey frame + an 'Unassigned' row
    (journeys with no lender yet). Mirrors `lender_split` (metrics.py:213-224)
    which calls `agg()` per lender and once for Overall.

    Lender attribution follows Manish: `COALESCE(k.lender_name,
    w.lender_name)` (already resolved in the CTE's `lender` column).
    """
    base = journeys_cte(channel)
    if basis == "cohort":
        sig_mask  = f"(signup_at)::date BETWEEN '{d0}'::date AND '{d1}'::date"
        af_mask   = f"{sig_mask} AND af_paid"
        disb_mask = f"{sig_mask} AND disbursed"
    else:
        sig_mask  = f"(signup_at)::date BETWEEN '{d0}'::date AND '{d1}'::date"
        af_mask   = f"(af_at)::date BETWEEN '{d0}'::date AND '{d1}'::date AND af_paid"
        disb_mask = f"(disbursed_at)::date BETWEEN '{d0}'::date AND '{d1}'::date AND disbursed"
    sql = f"""
    WITH {base}
    SELECT
        COALESCE(NULLIF(TRIM(lender), ''), 'Unassigned') AS lender_name,
        COUNT(*) FILTER (WHERE {sig_mask})                                AS signups,
        COUNT(*) FILTER (WHERE {af_mask})                                 AS af_paid,
        COUNT(*) FILTER (WHERE ({af_mask}) AND NOT repeat_af)             AS af_fresh,
        COUNT(*) FILTER (WHERE ({af_mask}) AND repeat_af)                 AS af_repeat,
        COALESCE(SUM(af_amount)       FILTER (WHERE {af_mask}),   0)      AS af_amount,
        COUNT(*) FILTER (WHERE {disb_mask})                               AS disbursed,
        COUNT(*) FILTER (WHERE ({disb_mask}) AND NOT repeat_loan)         AS disbursed_fresh,
        COUNT(*) FILTER (WHERE ({disb_mask}) AND repeat_loan)             AS disbursed_repeat,
        COALESCE(SUM(principal_amount) FILTER (WHERE {disb_mask}), 0)     AS disbursed_amount,
        COALESCE(SUM(principal_amount) FILTER (WHERE ({disb_mask}) AND NOT repeat_loan), 0) AS disbursed_fresh_amount,
        COALESCE(SUM(principal_amount) FILTER (WHERE ({disb_mask}) AND repeat_loan),     0) AS disbursed_repeat_amount
    FROM _j
    GROUP BY 1
    ORDER BY disbursed_amount DESC NULLS LAST, af_amount DESC NULLS LAST, signups DESC NULLS LAST
    """
    return run_query(sql)


# ────────────────────────── Daily activity ────────────────────────────────

def fetch_daily_activity(d0: str, d1: str, channel: str = "all",
                         lender: str = "all") -> list[dict]:
    """One row per day in [d0, d1]: signups / AF paid / disbursed, counted on
    their respective event dates (metrics.py:271-275). Journey-grain."""
    base = journeys_cte(channel)
    lf = _lender_mask(lender)
    sql = f"""
    WITH {base},
    _days AS (
        SELECT generate_series('{d0}'::date, '{d1}'::date, interval '1 day')::date AS d
    ),
    _s AS (
        SELECT (signup_at)::date AS d, COUNT(*) AS n FROM _j
        WHERE (signup_at)::date BETWEEN '{d0}'::date AND '{d1}'::date
          AND {lf}
        GROUP BY 1
    ),
    _a AS (
        SELECT (af_at)::date AS d, COUNT(*) AS n FROM _j
        WHERE af_paid AND (af_at)::date BETWEEN '{d0}'::date AND '{d1}'::date
          AND {lf}
        GROUP BY 1
    ),
    _d AS (
        SELECT (disbursed_at)::date AS d, COUNT(*) AS n FROM _j
        WHERE disbursed AND (disbursed_at)::date BETWEEN '{d0}'::date AND '{d1}'::date
          AND {lf}
        GROUP BY 1
    )
    SELECT days.d::text AS date,
           COALESCE(_s.n, 0) AS signups,
           COALESCE(_a.n, 0) AS af_paid,
           COALESCE(_d.n, 0) AS disbursed
    FROM _days days
    LEFT JOIN _s ON _s.d = days.d
    LEFT JOIN _a ON _a.d = days.d
    LEFT JOIN _d ON _d.d = days.d
    ORDER BY days.d
    """
    return run_query(sql)


# ────────────────────────── Needs attention ───────────────────────────────

def fetch_needs_attention(channel: str = "all") -> dict:
    """All-history, as-of-now backlog (metrics.py:277-278,320-325).
      stuck      = AF paid, not direct, not rejected, not disbursed
      age_<N>    = signed-up journeys with AF unpaid, age in days
    """
    base = journeys_cte(channel)
    sql = f"""
    WITH {base}
    SELECT
        COUNT(*) FILTER (WHERE af_paid AND NOT disbursed
                               AND NOT lender_rejected AND NOT screening_exit)
            AS stuck_af_paid,
        COUNT(*) FILTER (WHERE NOT af_paid AND NOT screening_exit AND NOT lender_rejected
                               AND EXTRACT(DAY FROM (NOW() {_IST}) - signup_at)::int <= 30)
            AS inside_window,
        COUNT(*) FILTER (WHERE NOT af_paid AND NOT screening_exit AND NOT lender_rejected
                               AND EXTRACT(DAY FROM (NOW() {_IST}) - signup_at)::int BETWEEN 25 AND 30)
            AS near_expiry,
        COUNT(*) FILTER (WHERE NOT af_paid AND NOT screening_exit AND NOT lender_rejected
                               AND EXTRACT(DAY FROM (NOW() {_IST}) - signup_at)::int >  30)
            AS expired
    FROM _j
    """
    return run_query(sql)[0]


# ────────────────────────── By-channel (UTM) ─────────────────────────────

def fetch_by_channel(d0: str, d1: str, channel: str = "all",
                     lender: str = "all") -> list[dict]:
    """Per-utm_source rollup (signup cohort). Journey-grain."""
    base = journeys_cte(channel)
    lf = _lender_mask(lender)
    sql = f"""
    WITH {base}
    SELECT
        CASE WHEN utm_source IS NULL OR utm_source = '' OR utm_source = 'unknown'
             THEN 'Direct' ELSE utm_source END AS channel,
        COUNT(*)                                            AS signups,
        COUNT(*) FILTER (WHERE af_paid)                     AS af_paid,
        COALESCE(SUM(af_amount) FILTER (WHERE af_paid), 0)  AS af_amount,
        COUNT(*) FILTER (WHERE disbursed)                   AS disbursed_users,
        COALESCE(SUM(principal_amount) FILTER (WHERE disbursed), 0) AS disbursed_amount
    FROM _j
    WHERE (signup_at)::date BETWEEN '{d0}'::date AND '{d1}'::date AND {lf}
    GROUP BY 1
    ORDER BY signups DESC
    """
    return run_query(sql)


# ────────────────────────── Data freshness ───────────────────────────────

def fetch_data_freshness() -> dict:
    return run_query(f"""
        SELECT GREATEST(
            (SELECT MAX(created_at) FROM core_users),
            (SELECT MAX(processing_fee_paid_at) FROM billing_assessment_fees),
            (SELECT MAX(disbursed_at) FROM lending_loan_disbursements WHERE status = 'completed')
        ) {_IST} AS data_until
    """)[0]
