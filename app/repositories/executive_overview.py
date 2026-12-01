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

2026-11 rewrite
    Previously six separate statements each rebuilt the full journey frame
    (~10 joined tables) — six full builds per page load. `fetch_overview_bundle`
    now computes every section in ONE statement: PostgreSQL materializes the
    `_j` CTE once because several sections reference it. Every KPI expression
    is unchanged; the per-section SELECTs below are the original ones, with
    request values passed as bound parameters instead of f-string literals.

    `source="facts"` reads the precomputed `analytics.journey_facts` instead of
    joining the operational tables (see app/workers/rollup.py); the section
    SQL is identical either way.

`channel` is the platform split ('all' | 'web' | 'app'), not UTM. `lender` is
a short tag matched against the journey's `lender` column. Both are validated
by the router before they reach this module.
"""
# 01-Dec-2026 (validation F7): fees are counted from the completed assessment-fee PAYMENTS (billing_payments),
# the same source as the Intel pages, instead of billing_assessment_fees.assessment_fee_confirmed (that flag lags:
# Nov 87,775 flagged vs 87,906 paid). The subquery keeps the old column names so the queries below are unchanged.
from app.core.database import run_query
from app.services._sql.journeys import journeys_cte, journey_facts_cte

_IST = "AT TIME ZONE 'Asia/Kolkata'"

# Shared date predicates (bound parameters; inputs are validated ISO dates).
_SIG_IN = "(signup_at)::date BETWEEN %(d0)s::date AND %(d1)s::date"


def _in(col: str) -> str:
    return f"({col})::date BETWEEN %(d0)s::date AND %(d1)s::date"


def _lender_mask(lender: str) -> str:
    """Filter on the journey's `lender` field. Matches Manish's short-token
    comparison (`Fintree`, `Ruloans`) case-insensitively. The token itself is
    a bound parameter (`%(lender_like)s`)."""
    if not lender or lender == "all":
        return "TRUE"
    return "LOWER(COALESCE(lender, '')) LIKE %(lender_like)s"


def _like_pattern(lender: str) -> str | None:
    if not lender or lender == "all":
        return None
    esc = lender.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{esc}%"


# ────────────────────────── Section SELECTs over _j ──────────────────────────

def _agg_select(lender: str, basis: str) -> str:
    """Mirrors `agg()` (metrics.py:140-198) — every KPI is a mask on `_j`.

    `basis`:
      * cohort -> everything filtered to journeys whose signup is in [d0, d1]
      * event  -> each KPI uses its own event date (af_at, disbursed_at, ...)
    """
    lf = _lender_mask(lender)
    if basis == "cohort":
        cohort_mask = f"{_SIG_IN} AND {lf}"
        af_mask   = f"({cohort_mask}) AND af_paid"
        disb_mask = f"({cohort_mask}) AND disbursed"
        sub_mask  = f"({cohort_mask}) AND submitted"
        appr_mask = f"({cohort_mask}) AND approved"
        rej_mask  = f"({cohort_mask}) AND lender_rejected"
        scr_mask  = f"({cohort_mask}) AND screening_exit"
        sig_mask  = cohort_mask
    else:
        sig_mask  = f"{_in('signup_at')} AND {lf}"
        af_mask   = f"{_in('af_at')}  AND {lf} AND af_paid"
        disb_mask = f"{_in('disbursed_at')} AND {lf} AND disbursed"
        sub_mask  = f"{_in('submitted_at')} AND {lf} AND submitted"
        appr_mask = f"{_in('approved_at')} AND {lf} AND approved"
        rej_mask  = f"COALESCE(({_in('last_activity_at')}), FALSE) AND lender_rejected AND {lf}"
        scr_mask  = f"COALESCE(({_in('last_activity_at')}), FALSE) AND screening_exit AND {lf}"
    coh = f"{_SIG_IN} AND {lf}"
    return f"""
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
            COUNT(*) FILTER (WHERE {coh}) AS cohort_signups,
            COUNT(*) FILTER (WHERE {coh} AND af_paid) AS cohort_af,
            COUNT(*) FILTER (WHERE {coh} AND disbursed) AS cohort_disb,
            COUNT(*) FILTER (WHERE {coh} AND af_paid AND disbursed) AS cohort_af_disb,
            COUNT(*) FILTER (WHERE {coh} AND NOT repeat_cust) AS cohort_fresh,
            COUNT(*) FILTER (WHERE {coh} AND NOT repeat_cust AND af_paid) AS cohort_fresh_af,
            COUNT(*) FILTER (WHERE {coh} AND NOT repeat_cust AND af_paid AND disbursed) AS cohort_fresh_af_disb,
            COUNT(*) FILTER (WHERE {coh} AND repeat_cust) AS cohort_rep,
            COUNT(*) FILTER (WHERE {coh} AND repeat_cust AND af_paid) AS cohort_rep_af,
            COUNT(*) FILTER (WHERE {coh} AND repeat_cust AND af_paid AND disbursed) AS cohort_rep_af_disb
        FROM _j"""


def _partner_select(lender: str, basis: str) -> str:
    """AF split into partner-eligible / partner-late / direct (metrics.py:81-105)."""
    lf = _lender_mask(lender)
    period = _SIG_IN if basis == "cohort" else _in("af_at")
    direct = "LOWER(COALESCE(utm_source,'')) = ANY(%(direct)s)"
    window = "make_interval(days => %(window_days)s)"
    base = f"{period} AND af_paid AND {lf}"
    return f"""
        SELECT
            COUNT(*) FILTER (WHERE {base} AND NOT ({direct})
                               AND (af_at - signup_at) <= {window}) AS eligible_payers,
            COALESCE(SUM(af_amount) FILTER (WHERE {base} AND NOT ({direct})
                               AND (af_at - signup_at) <= {window}), 0) AS eligible_amount,
            COUNT(*) FILTER (WHERE {base} AND NOT ({direct})
                               AND (af_at - signup_at) >  {window}) AS late_payers,
            COALESCE(SUM(af_amount) FILTER (WHERE {base} AND NOT ({direct})
                               AND (af_at - signup_at) >  {window}), 0) AS late_amount,
            COUNT(*) FILTER (WHERE {base} AND {direct}) AS direct_payers,
            COALESCE(SUM(af_amount) FILTER (WHERE {base} AND {direct}), 0) AS direct_amount
        FROM _j"""


def _lender_select(basis: str) -> str:
    """One row per lender + 'Unassigned' (metrics.py:213-224). No lender filter."""
    sig_mask = _SIG_IN
    if basis == "cohort":
        af_mask   = f"{sig_mask} AND af_paid"
        disb_mask = f"{sig_mask} AND disbursed"
    else:
        af_mask   = f"{_in('af_at')} AND af_paid"
        disb_mask = f"{_in('disbursed_at')} AND disbursed"
    return f"""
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
        GROUP BY 1"""


def _daily_select(lender: str) -> str:
    """One row per day in [d0, d1] (metrics.py:271-275)."""
    lf = _lender_mask(lender)
    return f"""
        WITH _days AS (
            SELECT generate_series(%(d0)s::date, %(d1)s::date, interval '1 day')::date AS d
        ),
        _s AS (
            SELECT (signup_at)::date AS d, COUNT(*) AS n FROM _j
            WHERE {_SIG_IN} AND {lf}
            GROUP BY 1
        ),
        _a AS (
            SELECT (af_at)::date AS d, COUNT(*) AS n FROM _j
            WHERE af_paid AND {_in('af_at')} AND {lf}
            GROUP BY 1
        ),
        _d AS (
            SELECT (disbursed_at)::date AS d, COUNT(*) AS n FROM _j
            WHERE disbursed AND {_in('disbursed_at')} AND {lf}
            GROUP BY 1
        )
        SELECT days.d::text AS date,
               COALESCE(_s.n, 0) AS signups,
               COALESCE(_a.n, 0) AS af_paid,
               COALESCE(_d.n, 0) AS disbursed
        FROM _days days
        LEFT JOIN _s ON _s.d = days.d
        LEFT JOIN _a ON _a.d = days.d
        LEFT JOIN _d ON _d.d = days.d"""


def _needs_select() -> str:
    """All-history, as-of-now backlog (metrics.py:277-278,320-325)."""
    return f"""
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
        FROM _j"""


def _channel_select(lender: str) -> str:
    """Per-utm_source rollup (signup cohort)."""
    lf = _lender_mask(lender)
    return f"""
        SELECT
            CASE WHEN utm_source IS NULL OR utm_source = '' OR utm_source = 'unknown'
                 THEN 'Direct' ELSE utm_source END AS channel,
            COUNT(*)                                            AS signups,
            COUNT(*) FILTER (WHERE af_paid)                     AS af_paid,
            COALESCE(SUM(af_amount) FILTER (WHERE af_paid), 0)  AS af_amount,
            COUNT(*) FILTER (WHERE disbursed)                   AS disbursed_users,
            COALESCE(SUM(principal_amount) FILTER (WHERE disbursed), 0) AS disbursed_amount
        FROM _j
        WHERE {_SIG_IN} AND {lf}
        GROUP BY 1"""


# ────────────────────────── Bundle (one statement) ───────────────────────────

def build_bundle_sql(channel: str, lender: str, basis: str, source: str = "live") -> str:
    frame = journey_facts_cte(channel) if source == "facts" else journeys_cte(channel)
    return f"""
    WITH {frame},
    _s_agg     AS ({_agg_select(lender, basis)}),
    _s_partner AS ({_partner_select(lender, basis)}),
    _s_lender  AS ({_lender_select(basis)}),
    _s_daily   AS ({_daily_select(lender)}),
    _s_needs   AS ({_needs_select()}),
    _s_channel AS ({_channel_select(lender)})
    SELECT
        (SELECT row_to_json(a) FROM _s_agg a)         AS agg,
        (SELECT row_to_json(p) FROM _s_partner p)     AS partner,
        (SELECT COALESCE(json_agg(l ORDER BY l.disbursed_amount DESC NULLS LAST,
                                             l.af_amount DESC NULLS LAST,
                                             l.signups DESC NULLS LAST), '[]'::json)
           FROM _s_lender l)                          AS lender_rows,
        (SELECT COALESCE(json_agg(dd ORDER BY dd.date), '[]'::json)
           FROM _s_daily dd)                          AS daily,
        (SELECT row_to_json(n) FROM _s_needs n)       AS needs,
        (SELECT COALESCE(json_agg(c ORDER BY c.signups DESC), '[]'::json)
           FROM _s_channel c)                         AS channels
    """


def bundle_params(d0: str, d1: str, lender: str, window_days: int,
                  direct_channels: tuple) -> dict:
    return {
        "d0": d0,
        "d1": d1,
        "lender_like": _like_pattern(lender),
        "window_days": int(window_days),
        "direct": [s.lower() for s in direct_channels] or ["__none__"],
    }


def fetch_overview_bundle(d0: str, d1: str, channel: str = "all",
                          lender: str = "all", basis: str = "cohort",
                          window_days: int = 30,
                          direct_channels: tuple = ("unknown",),
                          source: str = "live") -> dict:
    """Every Executive Overview section from ONE journey-frame build.

    Returns {agg, partner, lender_rows, daily, needs, channels}, each in the
    shape the six former per-section queries returned (JSON-decoded, so SUMs
    arrive as float rather than Decimal — the service converts with float()
    either way)."""
    sql = build_bundle_sql(channel, lender, basis, source)
    row = run_query(sql, bundle_params(d0, d1, lender, window_days, direct_channels))[0]
    return {
        "agg": row["agg"],
        "partner": row["partner"],
        "lender_rows": row["lender_rows"] or [],
        "daily": row["daily"] or [],
        "needs": row["needs"],
        "channels": row["channels"] or [],
    }


# ────────────────────────── Data freshness ───────────────────────────────

def fetch_data_freshness() -> dict:
    return run_query(f"""
        SELECT GREATEST(
            (SELECT MAX(created_at) FROM core_users),
            (SELECT MAX(processing_fee_paid_at) FROM (SELECT p.user_id, p.kyc_id, p.amount AS assessment_fee_amount, p.completed_at AS processing_fee_paid_at, TRUE AS assessment_fee_confirmed, p.completed_at AS created_at FROM billing_payments p WHERE p.payment_type = 'assessment_fee' AND p.status = 'completed' AND NOT COALESCE(p.is_simulation, FALSE)) billing_assessment_fees),
            (SELECT MAX(disbursed_at) FROM lending_loan_disbursements WHERE status = 'completed')
        ) {_IST} AS data_until
    """)[0]
