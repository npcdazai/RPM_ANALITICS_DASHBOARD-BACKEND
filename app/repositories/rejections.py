"""Rejections — SQL only. See docs/architecture/three-layer-refactor.md §5.

F-string SQL: every fetch_* here takes an already-interpolated date clause
`d` (e.g. "AND created_at >= '2026-10-01'::date AND created_at < ...") built
by `_date_clause` in services/. Repo keeps the f-string template; caller
MUST ensure the date values were sanitized through `clean_date_range`.
"""
from app.core.database import run_query
from app.repositories import rollups


def fetch_reasons(d: str, limit: int = 15) -> list[dict]:
    """Top rejection reasons, filtered by the pre-built date clause `d`."""
    return run_query(f"""
        SELECT COALESCE(NULLIF(TRIM(rejection_reason), ''), 'Unspecified') AS reason,
               COUNT(*) AS cnt
        FROM journey_workflows
        WHERE is_rejected = true {d}
        GROUP BY 1 ORDER BY cnt DESC
        LIMIT {limit}
    """)


def fetch_by_entity(d: str) -> list[dict]:
    return run_query(f"""
        SELECT COALESCE(NULLIF(TRIM(rejected_by), ''), 'Unspecified') AS entity,
               COUNT(*) AS cnt
        FROM journey_workflows
        WHERE is_rejected = true {d}
        GROUP BY 1 ORDER BY cnt DESC
        LIMIT 15
    """)


def fetch_by_stage(d: str) -> list[dict]:
    return run_query(f"""
        SELECT COALESCE(NULLIF(TRIM(current_step), ''), 'Unknown') AS stage,
               COUNT(*) AS cnt
        FROM journey_workflows
        WHERE is_rejected = true {d}
        GROUP BY 1 ORDER BY cnt DESC
        LIMIT 15
    """)


def fetch_monthly(d: str, date_from=None, date_to=None) -> list[dict]:
    """`d` is the pre-built clause for the live query; `date_from`/`date_to`
    are the same validated dates, used to answer from the rollup when ready."""
    rows = rollups.workflows_monthly(date_from, date_to)
    if rows is not None:
        return rows
    return run_query(f"""
        SELECT TO_CHAR(created_at, 'YYYY-MM') AS month,
               COUNT(*) AS total,
               COUNT(*) FILTER (WHERE is_rejected = true) AS rejected
        FROM journey_workflows
        WHERE created_at IS NOT NULL {d}
        GROUP BY 1 ORDER BY 1
    """)


# 01-Dec-2026: rejections caused by the bureau score, by type and lender. The type is read
# from the rejection reason text (e.g. "FINTREE BRE failed: Bureau score 15 < 550; ...").
_SCORE_TYPE = """CASE
            WHEN rejection_reason ILIKE '%bureau score is missing%' OR rejection_reason ILIKE '%bureau score invalid%'
                THEN 'Bureau score missing / invalid'
            WHEN rejection_reason ~* 'bureau score\\s*-?[0-9.]*\\s*<'
                THEN 'Low bureau score (below lender cut-off)'
            WHEN rejection_reason ~* '\\mntc\\M' OR rejection_reason ILIKE '%no record found%'
                THEN 'No bureau record (NTC / new to credit)'
            WHEN rejection_reason ILIKE '%bureau reject%'
                THEN 'Bureau reject'
        END"""


def fetch_score_rejections(d: str) -> list[dict]:
    """[{type, lender, cnt}] for rejections caused by the bureau score."""
    return run_query(f"""
        SELECT t.type, t.lender, COUNT(*) AS cnt
        FROM (
            SELECT {_SCORE_TYPE} AS type,
                   CASE WHEN rejection_reason ILIKE 'FINTREE%' THEN 'Fintree'
                        WHEN rejection_reason ILIKE 'RULOANS%' THEN 'Ruloans'
                        WHEN rejection_reason ILIKE 'EMKAY%' THEN 'Emkay'
                        WHEN LOWER(TRIM(rejected_by)) = 'quickmoney' THEN 'QuickMoney checks'
                        ELSE COALESCE(NULLIF(TRIM(rejected_by), ''), 'Unspecified') END AS lender
            FROM journey_workflows
            WHERE is_rejected = true {d}
        ) t
        WHERE t.type IS NOT NULL
        GROUP BY 1, 2 ORDER BY 1, 3 DESC
    """)


# ── Rejection Analysis v2 (analytics.journey_facts) ──────────────────────────
#
# Every query below starts from the same `_r` frame: one row per journey from
# the rollup's journey_facts, with
#   cat     = who rejected it: 'Internal (system checks)' | 'Manual (credit team)'
#             | 'Lender' (journey_facts.rej_category, the Lending Intelligence
#             definition) or 'Unattributed' (is_rejected with no rejecting entity)
#   rej_at  = when it was rejected: lender_rejected_at for lender rejections,
#             else last_activity_at (the Executive Overview's event date);
#             never before signup
#   hrs     = hours from signup to rejection
# Predicates come from services.rejections.AnalysisFilter as SQL text that
# only references bound parameters (%(d0)s, %(lender)s …), never raw values.

def _frame(scope: str) -> str:
    return f"""
    _b AS (
        SELECT f.journey_id, f.ckey, f.signup_at, f.utm_source, f.lender, f.current_step, f.application_id,
               f.af_paid, f.af_amount, f.submitted, f.submitted_at, f.approved, f.disbursed,
               f.lender_rejected_at, f.age, f.income_range, f.employment_type, f.state, f.is_app,
               f.journey_rejection_reason AS jrr, f.lender_rejection_reason AS lrr,
               COALESCE(f.rej_category, CASE WHEN f.is_rejected IS TRUE THEN 'Unattributed' END) AS cat,
               CASE WHEN f.rej_category = 'Lender' THEN COALESCE(f.lender_rejected_at, f.last_activity_at)
                    ELSE f.last_activity_at END AS rej_at0
        FROM analytics.journey_facts f
        WHERE {scope}
    ),
    _r AS (
        SELECT _b.*,
               GREATEST(COALESCE(rej_at0, signup_at), signup_at) AS rej_at,
               EXTRACT(EPOCH FROM GREATEST(COALESCE(rej_at0, signup_at), signup_at) - signup_at) / 3600.0 AS hrs
        FROM _b
    )"""


def _latest_score_cte(src: str) -> str:
    """CTEs `_a` + `_k`: the latest KYC bureau score per application of `src`.

    The distinct applications are materialized first so PostgreSQL hash-joins
    kyc_profiles and kyc_credit_scores in bulk. Filtering kyc_profiles with
    `application_id IN (SELECT …)` made the planner (estimating ~12k rows for
    ~70k) pick ~70k nested-loop index lookups: 6.6 s vs 1.7 s on production,
    same rows (measured 01-Dec-2026)."""
    return f"""_a AS MATERIALIZED (
            SELECT DISTINCT application_id FROM {src} WHERE application_id IS NOT NULL
        ),
        _k AS (
            SELECT DISTINCT ON (p.application_id) p.application_id, sc.score
            FROM kyc_profiles p
            JOIN _a ON _a.application_id = p.application_id
            JOIN kyc_credit_scores sc ON sc.kyc_id = p.kyc_id
            ORDER BY p.application_id, p.created_at DESC
        )"""


def fetch_analysis_by_cat(flt) -> list[dict]:
    """One row per category plus a total row (cat IS NULL), over rejections in
    the period (all categories). `recovered` = rejected customers who got a
    loan on any journey after this rejection."""
    return run_query(f"""
        WITH {_frame(flt.scope)},
        _got AS (
            SELECT ckey, MAX(disbursed_at) AS last_disb
            FROM analytics.journey_facts WHERE disbursed IS TRUE GROUP BY ckey
        )
        SELECT r.cat,
               COUNT(*)                                                   AS n,
               COUNT(*) FILTER (WHERE r.af_paid IS TRUE)                   AS af_n,
               COALESCE(SUM(r.af_amount) FILTER (WHERE r.af_paid IS TRUE), 0) AS af_amount,
               percentile_cont(0.5) WITHIN GROUP (ORDER BY r.hrs)          AS med_hrs,
               COUNT(DISTINCT r.ckey)                                     AS customers,
               COUNT(DISTINCT r.ckey) FILTER (WHERE g.last_disb > r.rej_at) AS recovered
        FROM _r r
        LEFT JOIN _got g ON g.ckey = r.ckey
        WHERE r.cat IS NOT NULL AND {flt.rej_in}
        GROUP BY GROUPING SETS ((r.cat), ())
    """, flt.params)


def fetch_analysis_denominators(flt) -> dict:
    """Applications (signups) and lender submissions in the period."""
    return run_query(f"""
        WITH {_frame(flt.scope)}
        SELECT COUNT(*) FILTER (WHERE {flt.sig_in})                             AS signups,
               COUNT(*) FILTER (WHERE {flt.sig_in} AND submitted IS TRUE)       AS submitted,
               -- numerator of the lender decline rate: declines AMONG submitted
               -- applications (some lender rejections carry no submission record,
               -- which pushed "declines / submitted" above one hundred percent).
               -- NB: no percent sign in SQL text here: psycopg2 reads it as a placeholder.
               COUNT(*) FILTER (WHERE {flt.sig_in} AND submitted IS TRUE
                                  AND cat = 'Lender')                           AS submitted_declined,
               -- N4 (11-Dec-2026): rate numerators on the SAME population as the signups
               -- denominator (journeys started in the range, rejected at any time), whatever the basis
               COUNT(*) FILTER (WHERE {flt.sig_in} AND cat IS NOT NULL)           AS cohort_rejected,
               COUNT(*) FILTER (WHERE {flt.sig_in} AND cat = 'Internal (system checks)') AS cohort_internal,
               COUNT(*) FILTER (WHERE {flt.sig_in} AND cat = 'Manual (credit team)')     AS cohort_manual,
               COUNT(*) FILTER (WHERE {flt.sig_in} AND cat = 'Lender')                   AS cohort_lender,
               COUNT(*) FILTER (WHERE {flt.sig_in} AND cat = 'Unattributed')             AS cohort_unattributed
        FROM _r
    """, flt.params)[0]


def fetch_analysis_series(flt) -> list[dict]:
    """Per period: signups and submissions (by signup date) and rejections per
    category (by the basis date). `flt.bucket(col)` renders the period key."""
    return run_query(f"""
        WITH {_frame(flt.scope)},
        _s AS (
            SELECT {flt.bucket('signup_at')} AS period, COUNT(*) AS signups,
                   COUNT(*) FILTER (WHERE submitted IS TRUE) AS submitted,
                   COUNT(*) FILTER (WHERE submitted IS TRUE AND cat = 'Lender') AS submitted_declined,
                   COUNT(*) FILTER (WHERE cat IS NOT NULL) AS cohort_rejected
            FROM _r WHERE {flt.sig_in} GROUP BY 1
        ),
        _j AS (
            SELECT {flt.bucket(flt.rej_col)} AS period, cat, COUNT(*) AS n
            FROM _r WHERE cat IS NOT NULL AND {flt.rej_in} GROUP BY 1, 2
        )
        SELECT COALESCE(s.period, j.period) AS period, s.signups, s.submitted, s.submitted_declined,
               s.cohort_rejected, j.cat, j.n
        FROM _s s FULL JOIN _j j ON j.period = s.period
        ORDER BY 1
    """, flt.params)


def fetch_analysis_reasons(flt) -> list[dict]:
    """Grouped raw reasons, split by lender and period, over ALL categories
    (the service maps texts to readable labels and credit rules, and applies
    the category drill-down itself, so credit totals never depend on it)."""
    return run_query(f"""
        WITH {_frame(flt.scope)}
        SELECT cat, lender, jrr, lrr, {flt.bucket(flt.rej_col)} AS period,
               COUNT(*)                                                    AS n,
               COUNT(*) FILTER (WHERE af_paid IS TRUE)                      AS af_n,
               COALESCE(SUM(af_amount) FILTER (WHERE af_paid IS TRUE), 0)  AS af_amount,
               SUM(hrs)                                                    AS sum_hrs,
               MAX(rej_at)                                                 AS last_seen
        FROM _r
        WHERE cat IS NOT NULL AND {flt.rej_in}
        GROUP BY 1, 2, 3, 4, 5
    """, flt.params)


def fetch_analysis_score_bands(flt) -> list[dict]:
    """Signup cohort of the period by the customer's actual bureau score
    (journey -> kyc_profiles by application_id -> kyc_credit_scores; latest
    KYC per journey). `%(credit_rx)s` = the service's credit-rule pattern
    (PostgreSQL syntax), used to count credit-rule rejections per band.
    Journeys without an application never reached the bureau check."""
    return run_query(f"""
        WITH {_frame(flt.scope)},
        _j AS MATERIALIZED (SELECT * FROM _r WHERE {flt.sig_in}),
        {_latest_score_cte('_j')}
        SELECT CASE WHEN j.application_id IS NULL THEN 0
                    WHEN k.application_id IS NULL THEN 1
                    WHEN k.score IS NULL OR k.score <= 0 THEN 2
                    WHEN k.score < 300 THEN 3 WHEN k.score < 550 THEN 4 WHEN k.score < 650 THEN 5
                    WHEN k.score < 700 THEN 6 WHEN k.score < 750 THEN 7 ELSE 8 END AS band,
               COUNT(*)                                                    AS signups,
               COUNT(*) FILTER (WHERE j.cat IS NOT NULL)                    AS rejected,
               COUNT(*) FILTER (WHERE j.cat IS NOT NULL
                                  AND (COALESCE(j.jrr, '') ~* %(credit_rx)s
                                       OR COALESCE(j.lrr, '') ~* %(credit_rx)s)) AS credit_rejected,
               COUNT(*) FILTER (WHERE j.cat = 'Lender')                     AS lender_rejected,
               COUNT(*) FILTER (WHERE j.disbursed IS TRUE)                  AS disbursed,
               AVG(k.score) FILTER (WHERE k.score > 0)                      AS avg_score
        FROM _j j
        LEFT JOIN _k k ON k.application_id = j.application_id
        GROUP BY 1
    """, flt.params)


def fetch_analysis_stage(flt) -> list[dict]:
    return run_query(f"""
        WITH {_frame(flt.scope)}
        SELECT COALESCE(NULLIF(current_step, ''), 'unknown') AS step, cat, COUNT(*) AS n
        FROM _r WHERE cat IS NOT NULL AND {flt.rej_in} AND {flt.cat_in}
        GROUP BY 1, 2
    """, flt.params)


def fetch_analysis_ttr(flt) -> list[dict]:
    """Time from signup to rejection, bucketed."""
    return run_query(f"""
        WITH {_frame(flt.scope)}
        SELECT CASE WHEN hrs < 1   THEN 1 WHEN hrs < 24  THEN 2 WHEN hrs < 72 THEN 3
                    WHEN hrs < 168 THEN 4 WHEN hrs < 720 THEN 5 ELSE 6 END AS bucket,
               cat, COUNT(*) AS n
        FROM _r WHERE cat IS NOT NULL AND {flt.rej_in} AND {flt.cat_in}
        GROUP BY 1, 2
    """, flt.params)


def fetch_analysis_lenders(flt) -> list[dict]:
    """Lender scorecard, signup cohort of the period (ignores the lender filter
    so lenders can be compared)."""
    return run_query(f"""
        WITH {_frame(flt.scope_no_lender)}
        SELECT COALESCE(lender, '(not assigned)') AS lender,
               COUNT(*) FILTER (WHERE submitted IS TRUE)                   AS submitted,
               COUNT(*) FILTER (WHERE approved IS TRUE)                    AS approved,
               COUNT(*) FILTER (WHERE disbursed IS TRUE)                   AS disbursed,
               COUNT(*) FILTER (WHERE cat = 'Lender')                      AS lender_rejected,
               COUNT(*) FILTER (WHERE cat = 'Lender' AND submitted IS TRUE) AS submitted_declined,
               COUNT(*) FILTER (WHERE cat IS NOT NULL AND cat <> 'Lender') AS other_rejected,
               COALESCE(SUM(af_amount) FILTER (WHERE cat = 'Lender' AND af_paid IS TRUE), 0) AS af_amount,
               percentile_cont(0.5) WITHIN GROUP (
                   ORDER BY EXTRACT(EPOCH FROM lender_rejected_at - submitted_at) / 3600.0)
                   FILTER (WHERE cat = 'Lender' AND lender_rejected_at >= submitted_at) AS med_decision_hrs
        FROM _r
        WHERE {flt.sig_in}
        GROUP BY 1
        HAVING COUNT(*) FILTER (WHERE submitted IS TRUE) > 0 OR COUNT(*) FILTER (WHERE cat = 'Lender') > 0
        ORDER BY submitted DESC
    """, flt.params)


def fetch_analysis_channels(flt, limit: int = 25) -> list[dict]:
    """Per UTM source: signups and rejections by category (ignores the channel
    filter so channels can be compared)."""
    return run_query(f"""
        WITH {_frame(flt.scope_no_channel)},
        _a AS (
            SELECT utm_source,
                   COUNT(*) FILTER (WHERE {flt.sig_in})                                      AS signups,
                   COUNT(*) FILTER (WHERE cat IS NOT NULL AND {flt.rej_in})                  AS rejected,
                   COUNT(*) FILTER (WHERE cat IS NOT NULL AND {flt.sig_in})                  AS cohort_rejected,
                   COUNT(*) FILTER (WHERE cat = 'Internal (system checks)' AND {flt.rej_in}) AS internal,
                   COUNT(*) FILTER (WHERE cat = 'Manual (credit team)' AND {flt.rej_in})     AS manual,
                   COUNT(*) FILTER (WHERE cat = 'Lender' AND {flt.rej_in})                   AS lender,
                   COALESCE(SUM(af_amount) FILTER (WHERE cat IS NOT NULL AND {flt.rej_in}
                                                     AND af_paid IS TRUE), 0)                AS af_amount
            FROM _r GROUP BY 1
        )
        SELECT * FROM _a WHERE signups > 0 OR rejected > 0
        ORDER BY rejected DESC, signups DESC
        LIMIT {int(limit)}
    """, flt.params)


def fetch_analysis_segments(flt, min_n: int = 50) -> list[dict]:
    """Rejection rate by banded customer segment (signup cohort of the period).
    Bands only: no DOB, pincode or other raw PII leaves the database."""
    # One pass with GROUPING SETS (one set per dimension) instead of unpivoting
    # every row five times: 1.6 s -> 1.1 s for 30 days on production. Every
    # band value is non-NULL, so COALESCE picks the dimension being grouped.
    return run_query(f"""
        WITH {_frame(flt.scope)},
        _x AS (
            SELECT r.cat,
                   CASE WHEN r.age IS NULL THEN 'Unknown'
                        WHEN r.age < 21 THEN 'Under 21' WHEN r.age < 25 THEN '21-24'
                        WHEN r.age < 30 THEN '25-29' WHEN r.age < 35 THEN '30-34'
                        WHEN r.age < 45 THEN '35-44' WHEN r.age <= 58 THEN '45-58'
                        ELSE 'Over 58' END                                   AS age_b,
                   COALESCE(NULLIF(r.income_range, ''), 'Unknown')            AS inc_b,
                   COALESCE(NULLIF(r.employment_type, ''), 'Unknown')         AS emp_b,
                   COALESCE(NULLIF(r.state, ''), 'Unknown')                   AS st_b,
                   CASE WHEN r.is_app IS TRUE THEN 'App' WHEN r.is_app IS FALSE THEN 'Web'
                        ELSE 'Unknown' END                                   AS pl_b
            FROM _r r
            WHERE {flt.sig_in}
        )
        SELECT CASE WHEN GROUPING(age_b) = 0 THEN 'Age' WHEN GROUPING(inc_b) = 0 THEN 'Income'
                    WHEN GROUPING(emp_b) = 0 THEN 'Employment' WHEN GROUPING(st_b) = 0 THEN 'State'
                    ELSE 'Platform' END                                AS dim,
               COALESCE(age_b, inc_b, emp_b, st_b, pl_b)               AS seg,
               COUNT(*) AS signups,
               COUNT(*) FILTER (WHERE cat IS NOT NULL)                AS rejected,
               COUNT(*) FILTER (WHERE cat = 'Internal (system checks)') AS internal,
               COUNT(*) FILTER (WHERE cat = 'Manual (credit team)')   AS manual,
               COUNT(*) FILTER (WHERE cat = 'Lender')                 AS lender
        FROM _x
        GROUP BY GROUPING SETS ((age_b), (inc_b), (emp_b), (st_b), (pl_b))
        HAVING COUNT(*) >= {int(min_n)}
    """, flt.params)


def _segment_values(a: str) -> str:
    """VALUES list of (dimension, banded segment) for alias `a` — the same bands
    as fetch_analysis_segments. Bands only, no raw PII."""
    return f"""(VALUES
        ('Age', CASE WHEN {a}.age IS NULL THEN 'Unknown'
                     WHEN {a}.age < 21 THEN 'Under 21' WHEN {a}.age < 25 THEN '21-24'
                     WHEN {a}.age < 30 THEN '25-29' WHEN {a}.age < 35 THEN '30-34'
                     WHEN {a}.age < 45 THEN '35-44' WHEN {a}.age <= 58 THEN '45-58' ELSE 'Over 58' END),
        ('Income', COALESCE(NULLIF({a}.income_range, ''), 'Unknown')),
        ('Employment', COALESCE(NULLIF({a}.employment_type, ''), 'Unknown')),
        ('State', COALESCE(NULLIF({a}.state, ''), 'Unknown')),
        ('Platform', CASE WHEN {a}.is_app IS TRUE THEN 'App' WHEN {a}.is_app IS FALSE THEN 'Web' ELSE 'Unknown' END))"""


def drill_where(*, cat: bool, pairs: bool, subset: str | None) -> str:
    """Predicate over `_r r` selecting the rejections a deep-dive covers.
      cat    -> r.cat = %(rcat)s                  (a category / reason page)
      pairs  -> raw (journey, lender) reason pair in %(rj)s / %(rl)s (a reason page)
      subset -> 'af_paid'   : only journeys that paid the assessment fee
                'recovered' : only customers disbursed on any journey after this rejection
    Only bound parameters appear in the text."""
    w = ["r.cat IS NOT NULL"]
    if cat:
        w.append("r.cat = %(rcat)s")
    if pairs:
        w.append("(COALESCE(r.jrr, ''), COALESCE(r.lrr, '')) IN "
                 "(SELECT u.a, u.b FROM unnest(%(rj)s::text[], %(rl)s::text[]) AS u(a, b))")
    if subset == "af_paid":
        w.append("r.af_paid IS TRUE")
    elif subset == "recovered":
        w.append("EXISTS (SELECT 1 FROM analytics.journey_facts g WHERE g.ckey = r.ckey "
                 "AND g.disbursed IS TRUE AND g.disbursed_at > r.rej_at)")
    return " AND ".join(w)


def fetch_drill(flt, where: str) -> dict:
    """Deep analysis of any slice of rejections (`where` from drill_where):
    one row of JSON columns — totals, per-period series (count, AF, median
    time), category / lender / step / channel / segment / score-band splits,
    time-to-rejection buckets and the raw reason pairs (the service turns
    them into readable reasons). Rates = the slice's rejections among the period's
    signups (`_xc`, N4) ÷ those signups (same filters)."""
    return run_query(f"""
        WITH {_frame(flt.scope)},
        _x AS MATERIALIZED (
            SELECT r.* FROM _r r
            WHERE {where} AND {flt.rej_in}
        ),
        _s AS MATERIALIZED (SELECT * FROM _r WHERE {flt.sig_in}),
        -- N4 (11-Dec-2026): rate numerator = the slice's rejections AMONG the signups
        -- denominator (journeys started in the range, rejected at any time), whatever the
        -- basis. Same rows as _x on the signup basis; the counts above stay event-dated.
        _xc AS MATERIALIZED (
            SELECT r.* FROM _r r
            WHERE {where} AND {flt.sig_in}
        ),
        _got AS (
            SELECT ckey, MAX(disbursed_at) AS last_disb FROM analytics.journey_facts
            WHERE disbursed IS TRUE AND ckey IN (SELECT ckey FROM _x) GROUP BY ckey
        )
        SELECT
          (SELECT row_to_json(t) FROM (
              SELECT COUNT(*) AS n,
                     COUNT(*) FILTER (WHERE x.af_paid IS TRUE) AS af_n,
                     COALESCE(SUM(x.af_amount) FILTER (WHERE x.af_paid IS TRUE), 0) AS af_amount,
                     percentile_cont(0.5) WITHIN GROUP (ORDER BY x.hrs) AS med_hrs,
                     percentile_cont(0.9) WITHIN GROUP (ORDER BY x.hrs) AS p90_hrs,
                     COUNT(DISTINCT x.ckey) AS customers,
                     COUNT(DISTINCT x.ckey) FILTER (WHERE g.last_disb > x.rej_at) AS recovered,
                     COUNT(*) FILTER (WHERE x.submitted IS TRUE) AS reached_lender,
                     MIN(x.rej_at) AS first_seen, MAX(x.rej_at) AS last_seen
              FROM _x x LEFT JOIN _got g ON g.ckey = x.ckey) t)                       AS totals,
          (SELECT COUNT(*) FROM _r WHERE cat IS NOT NULL AND {flt.rej_in})             AS all_rejected,
          (SELECT COUNT(*) FROM _r WHERE cat = COALESCE(%(rcat)s::text, cat) AND {flt.rej_in}) AS cat_rejected,
          (SELECT COUNT(*) FROM _s)                                                     AS signups,
          (SELECT COUNT(*) FROM _xc)                                                    AS cohort_n,
          (SELECT COALESCE(json_agg(t), '[]') FROM (
              SELECT {flt.bucket('signup_at')} AS period, COUNT(*) AS n FROM _xc GROUP BY 1) t) AS cohort_series,
          (SELECT COALESCE(json_agg(t), '[]') FROM (
              SELECT {flt.bucket(flt.rej_col)} AS period, COUNT(*) AS n,
                     COALESCE(SUM(af_amount) FILTER (WHERE af_paid IS TRUE), 0) AS af_amount,
                     percentile_cont(0.5) WITHIN GROUP (ORDER BY hrs) AS med_hrs
              FROM _x GROUP BY 1) t)                                                   AS series,
          (SELECT COALESCE(json_agg(t), '[]') FROM (
              SELECT cat, COUNT(*) AS n,
                     COUNT(*) FILTER (WHERE af_paid IS TRUE) AS af_n,
                     COALESCE(SUM(af_amount) FILTER (WHERE af_paid IS TRUE), 0) AS af_amount,
                     percentile_cont(0.5) WITHIN GROUP (ORDER BY hrs) AS med_hrs,
                     percentile_cont(0.9) WITHIN GROUP (ORDER BY hrs) AS p90_hrs
              FROM _x GROUP BY 1) t)                                                   AS cats,
          (SELECT COALESCE(json_agg(t ORDER BY t.n DESC), '[]') FROM (
              SELECT COALESCE(lender, '') AS lender, COUNT(*) AS n,
                     COALESCE(SUM(af_amount) FILTER (WHERE af_paid IS TRUE), 0) AS af_amount,
                     percentile_cont(0.5) WITHIN GROUP (ORDER BY hrs) AS med_hrs
              FROM _x GROUP BY 1) t)                                                   AS lenders,
          (SELECT COALESCE(json_agg(t), '[]') FROM (
              SELECT cat, jrr, lrr, COUNT(*) AS n,
                     COUNT(*) FILTER (WHERE af_paid IS TRUE) AS af_n,
                     COALESCE(SUM(af_amount) FILTER (WHERE af_paid IS TRUE), 0) AS af_amount,
                     SUM(hrs) AS sum_hrs
              FROM _x GROUP BY 1, 2, 3) t)                                             AS pairs,
          (SELECT COALESCE(json_agg(t), '[]') FROM (
              SELECT {flt.bucket('signup_at')} AS period, COUNT(*) AS n FROM _s GROUP BY 1) t) AS sig_series,
          (SELECT COALESCE(json_agg(t ORDER BY t.n DESC), '[]') FROM (
              SELECT COALESCE(NULLIF(current_step, ''), 'unknown') AS step, COUNT(*) AS n,
                     percentile_cont(0.5) WITHIN GROUP (ORDER BY hrs) AS med_hrs
              FROM _x GROUP BY 1) t)                                                   AS steps,
          (SELECT COALESCE(json_agg(t), '[]') FROM (
              SELECT CASE WHEN hrs < 1 THEN 1 WHEN hrs < 24 THEN 2 WHEN hrs < 72 THEN 3
                          WHEN hrs < 168 THEN 4 WHEN hrs < 720 THEN 5 ELSE 6 END AS bucket, COUNT(*) AS n
              FROM _x GROUP BY 1) t)                                                   AS ttr,
          (SELECT COALESCE(json_agg(t ORDER BY t.n DESC), '[]') FROM (
              SELECT c.utm_source, c.n, s.signups, COALESCE(k.n, 0) AS cohort_n FROM
                (SELECT utm_source, COUNT(*) AS n FROM _x GROUP BY 1) c
                LEFT JOIN (SELECT utm_source, COUNT(*) AS signups FROM _s GROUP BY 1) s USING (utm_source)
                LEFT JOIN (SELECT utm_source, COUNT(*) AS n FROM _xc GROUP BY 1) k USING (utm_source)
              ORDER BY c.n DESC LIMIT 15) t)                                           AS channels
    """, flt.params)[0]


def fetch_drill_extra(flt, where: str) -> dict:
    """The slow half of a deep-dive, loaded after the page renders: banded
    segments (rate vs segment signups) and the customers' actual bureau-score
    band (KYC join). Same slice as fetch_drill."""
    return run_query(f"""
        WITH {_frame(flt.scope)},
        _x AS MATERIALIZED (
            SELECT r.* FROM _r r
            WHERE {where} AND {flt.rej_in}
        ),
        _s AS MATERIALIZED (SELECT * FROM _r WHERE {flt.sig_in}),
        -- N4 (11-Dec-2026): rate numerator = the slice's rejections AMONG the signups
        -- denominator (journeys started in the range, rejected at any time), whatever the
        -- basis. Same rows as _x on the signup basis; the counts above stay event-dated.
        _xc AS MATERIALIZED (
            SELECT r.* FROM _r r
            WHERE {where} AND {flt.sig_in}
        ),
        _xs AS (SELECT d.dim, d.seg FROM _x x CROSS JOIN LATERAL {_segment_values('x')} AS d(dim, seg)),
        _xcs AS (SELECT d.dim, d.seg FROM _xc x CROSS JOIN LATERAL {_segment_values('x')} AS d(dim, seg)),
        _ss AS (SELECT d.dim, d.seg FROM _s s CROSS JOIN LATERAL {_segment_values('s')} AS d(dim, seg)),
        {_latest_score_cte('_x')}
        SELECT
          (SELECT COUNT(*) FROM _x)                                                     AS n,
          (SELECT COALESCE(json_agg(t), '[]') FROM (
              SELECT a.dim, a.seg, a.n, b.signups, COALESCE(c.n, 0) AS cohort_n FROM
                (SELECT dim, seg, COUNT(*) AS n FROM _xs GROUP BY 1, 2) a
                JOIN (SELECT dim, seg, COUNT(*) AS signups FROM _ss GROUP BY 1, 2) b USING (dim, seg)
                LEFT JOIN (SELECT dim, seg, COUNT(*) AS n FROM _xcs GROUP BY 1, 2) c USING (dim, seg)
              WHERE b.signups >= 50) t)                                                AS segments,
          (SELECT COALESCE(json_agg(t), '[]') FROM (
              SELECT CASE WHEN x.application_id IS NULL THEN 0 WHEN k.application_id IS NULL THEN 1
                          WHEN k.score IS NULL OR k.score <= 0 THEN 2 WHEN k.score < 300 THEN 3
                          WHEN k.score < 550 THEN 4 WHEN k.score < 650 THEN 5 WHEN k.score < 700 THEN 6
                          WHEN k.score < 750 THEN 7 ELSE 8 END AS band,
                     COUNT(*) AS n, AVG(k.score) FILTER (WHERE k.score > 0) AS avg_score
              FROM _x x LEFT JOIN _k k ON k.application_id = x.application_id GROUP BY 1) t) AS score_bands
    """, flt.params)[0]


def fetch_analysis_options() -> dict:
    """Filter dropdown values (independent of the filters)."""
    lenders = run_query("""
        SELECT lender, COUNT(*) AS n FROM analytics.journey_facts
        WHERE lender IS NOT NULL GROUP BY 1 ORDER BY 2 DESC LIMIT 20""")
    channels = run_query("""
        SELECT utm_source, COUNT(*) AS n FROM analytics.journey_facts
        WHERE utm_source IS NOT NULL GROUP BY 1 ORDER BY 2 DESC LIMIT 60""")
    span = run_query("SELECT MIN(signup_at)::date AS first, MAX(signup_at) AS last "
                     "FROM analytics.journey_facts")[0]
    built = run_query("SELECT last_success_at FROM analytics.rollup_watermarks "
                      "WHERE source = 'journey_facts'")
    return {"lenders": [r["lender"] for r in lenders],
            "channels": [r["utm_source"] for r in channels],
            "first_signup": span["first"], "data_until": span["last"],
            "built_at": built[0]["last_success_at"] if built else None}


def fetch_kpi_row(d: str) -> dict:
    return run_query(f"""
        SELECT
            COUNT(*)                                        AS total,
            COUNT(*) FILTER (WHERE is_rejected = true)      AS rejected,
            COUNT(DISTINCT NULLIF(TRIM(rejection_reason), ''))
                FILTER (WHERE is_rejected = true)           AS distinct_reasons,
            COUNT(DISTINCT NULLIF(TRIM(rejected_by), ''))
                FILTER (WHERE is_rejected = true)           AS distinct_entities
        FROM journey_workflows
        WHERE 1=1 {d}
    """)[0]
