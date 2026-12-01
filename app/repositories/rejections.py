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
               COUNT(*) FILTER (WHERE {flt.sig_in} AND submitted IS TRUE)       AS submitted
        FROM _r
    """, flt.params)[0]


def fetch_analysis_series(flt) -> list[dict]:
    """Per period: signups and submissions (by signup date) and rejections per
    category (by the basis date). `flt.bucket(col)` renders the period key."""
    return run_query(f"""
        WITH {_frame(flt.scope)},
        _s AS (
            SELECT {flt.bucket('signup_at')} AS period, COUNT(*) AS signups,
                   COUNT(*) FILTER (WHERE submitted IS TRUE) AS submitted
            FROM _r WHERE {flt.sig_in} GROUP BY 1
        ),
        _j AS (
            SELECT {flt.bucket(flt.rej_col)} AS period, cat, COUNT(*) AS n
            FROM _r WHERE cat IS NOT NULL AND {flt.rej_in} GROUP BY 1, 2
        )
        SELECT COALESCE(s.period, j.period) AS period, s.signups, s.submitted, j.cat, j.n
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
        _k AS (   -- latest KYC with a score row per application in the range
            SELECT DISTINCT ON (p.application_id) p.application_id, s.score
            FROM kyc_profiles p
            JOIN kyc_credit_scores s ON s.kyc_id = p.kyc_id
            WHERE p.application_id IN (SELECT application_id FROM _j WHERE application_id IS NOT NULL)
            ORDER BY p.application_id, p.created_at DESC
        )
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
    return run_query(f"""
        WITH {_frame(flt.scope)},
        _x AS (
            SELECT d.dim, d.seg, r.cat
            FROM _r r
            CROSS JOIN LATERAL (VALUES
                ('Age', CASE WHEN r.age IS NULL THEN 'Unknown'
                             WHEN r.age < 21 THEN 'Under 21' WHEN r.age < 25 THEN '21-24'
                             WHEN r.age < 30 THEN '25-29' WHEN r.age < 35 THEN '30-34'
                             WHEN r.age < 45 THEN '35-44' WHEN r.age <= 58 THEN '45-58'
                             ELSE 'Over 58' END),
                ('Income', COALESCE(NULLIF(r.income_range, ''), 'Unknown')),
                ('Employment', COALESCE(NULLIF(r.employment_type, ''), 'Unknown')),
                ('State', COALESCE(NULLIF(r.state, ''), 'Unknown')),
                ('Platform', CASE WHEN r.is_app IS TRUE THEN 'App' WHEN r.is_app IS FALSE THEN 'Web'
                                  ELSE 'Unknown' END)
            ) AS d(dim, seg)
            WHERE {flt.sig_in}
        )
        SELECT dim, seg, COUNT(*) AS signups,
               COUNT(*) FILTER (WHERE cat IS NOT NULL)                AS rejected,
               COUNT(*) FILTER (WHERE cat = 'Internal (system checks)') AS internal,
               COUNT(*) FILTER (WHERE cat = 'Manual (credit team)')   AS manual,
               COUNT(*) FILTER (WHERE cat = 'Lender')                 AS lender
        FROM _x GROUP BY 1, 2
        HAVING COUNT(*) >= {int(min_n)}
    """, flt.params)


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
