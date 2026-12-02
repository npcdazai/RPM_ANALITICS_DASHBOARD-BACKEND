# COPY of app/services/_sql/journeys.py at git HEAD (pre-rewrite).
# Used only by the parity tests as the reference implementation.
# Two deliberate definition changes are applied here too, so the parity test
# keeps proving the SQL restructuring is equivalent (INTEL_PORT_PLAN.md
# Phase −1 / §0.2, docs/intel/DEFINITIONS.md):
#   * IST conversion: `ts AT TIME ZONE 'Asia/Kolkata'` (was 'UTC' → IST,
#     which bucketed timestamptz values by UTC day);
#   * disbursed_at: the disbursal DATE of the completed disbursement row, with
#     the time of day from kyc_profiles.lender_last_sync_at only when that falls
#     on the same date (02-Dec-2026; was COALESCE(lender_last_sync_at, disbursed_at));
#   * LEFT JOIN core_users (02-Dec-2026; journeys with no user row were dropped).
"""Journey-grain CTE builder.

Mirrors Manish's `intel/data.py::JOURNEY_SQL` + derived flag block
(data.py:144-195) one row per `journey_workflows.workflow_id`, with every
stage timestamp and boolean mask the Executive Overview needs. All KPI
queries in `repositories/executive_overview.py` wrap this CTE and apply
their own filters.

Source of truth: Mis_portal_manish/intel/data.py (2026-11-11).
"""
from app.services._sql.platform import pf_users

# NOTE: the timezone rule matches the CURRENT app code (single conversion; the
# UTC/IST day-attribution fix was applied to app/ and to this copy outside the
# performance rewrite). Everything else is the git-HEAD SQL, so the parity
# tests isolate the structural rewrite.
_IST = "AT TIME ZONE 'Asia/Kolkata'"

# Test users to exclude from every KPI (mirrors Mis_portal_manish/exclusions.py)
TEST_USER_IDS = (
    "6aa157ddb09d568f28833d2e",   # CUST2026000021 / test user, LN2026000001 (Ruloans)
)


def _not_test(col: str) -> str:
    if not TEST_USER_IDS:
        return "TRUE"
    quoted = ", ".join(f"'{u}'" for u in TEST_USER_IDS)
    return f"{col} NOT IN ({quoted})"


def journeys_cte(channel: str = "all") -> str:
    """Returns the SQL for the `_j` journey frame as the first CTE block.

    Caller prepends ``WITH`` and appends additional CTEs / a final SELECT.
    Includes the Manish test-user filter and the Web/App platform filter.
    `channel` here is the platform split ('all' | 'web' | 'app').
    """
    pf = pf_users(channel, "u.phone_number")
    not_test = _not_test("w.user_id")
    return f"""
    _orphan_kyc AS MATERIALIZED (
        SELECT o.kyc_id, o.user_id, o.created_at
        FROM kyc_profiles o
        WHERE o.application_id IS NOT NULL
          AND NOT EXISTS (
              SELECT 1 FROM journey_workflows w4
              WHERE w4.application_id = o.application_id
          )
    ),
    _journeys_raw AS (
        SELECT
            w.workflow_id AS journey_id,
            w.user_id,
            RIGHT(REGEXP_REPLACE(COALESCE(u.phone_number, ''), '\\D', '', 'g'), 10) AS phone,
            (w.created_at {_IST}) AS signup_at,
            COALESCE(NULLIF(utm.utm_source, ''), 'unknown') AS utm_source,
            w.current_step,
            w.is_rejected,
            LOWER(COALESCE(w.rejected_by, '')) AS rejected_by_lc,
            (w.last_activity_at {_IST}) AS last_activity_at,
            COALESCE(NULLIF(TRIM(k.lender_name), ''), NULLIF(TRIM(w.lender_name), '')) AS lender,
            af.af_at,
            af.af_amount,
            (lli.created_at {_IST}) AS submitted_at,
            lli.approval_status AS lender_decision,
            (lli.approved_at {_IST}) AS approved_at,
            (lli.rejected_at {_IST}) AS lender_rejected_at,
            l.loan_id,
            l.status AS loan_status,
            (l.closed_at {_IST}) AS closed_at,
            CASE WHEN d.loan_id IS NOT NULL
                 THEN CASE WHEN (k.lender_last_sync_at {_IST})::date = (d.disbursed_at {_IST})::date
                           THEN (k.lender_last_sync_at {_IST}) ELSE (d.disbursed_at {_IST}) END END AS disbursed_at,
            t.principal_amount,
            t.processing_fee
        FROM journey_workflows w
        LEFT JOIN core_users u ON u.user_id = w.user_id
        LEFT JOIN journey_workflow_utm utm ON utm.workflow_id = w.workflow_id
        LEFT JOIN LATERAL (
            SELECT k2.kyc_id FROM kyc_profiles k2
            WHERE k2.application_id = w.application_id
            ORDER BY k2.created_at DESC LIMIT 1
        ) k0 ON w.application_id IS NOT NULL
        LEFT JOIN LATERAL (
            SELECT o.kyc_id FROM _orphan_kyc o WHERE o.user_id = w.user_id
            ORDER BY ABS(EXTRACT(EPOCH FROM o.created_at - w.created_at)) LIMIT 1
        ) ko ON w.application_id IS NOT NULL AND k0.kyc_id IS NULL
        LEFT JOIN kyc_profiles k ON k.kyc_id = COALESCE(k0.kyc_id, ko.kyc_id)
        LEFT JOIN LATERAL (
            SELECT
                (MIN(p.completed_at) FILTER (WHERE p.status = 'completed')) {_IST} AS af_at,
                (ARRAY_AGG(p.amount ORDER BY p.completed_at)
                    FILTER (WHERE p.status = 'completed'))[1] AS af_amount
            FROM billing_payments p
            WHERE p.kyc_id = k.kyc_id
              AND p.payment_type = 'assessment_fee'
              AND COALESCE(p.is_simulation, FALSE) = FALSE
        ) af ON k.kyc_id IS NOT NULL
        LEFT JOIN LATERAL (
            SELECT x.approval_status, x.created_at, x.approved_at, x.rejected_at
            FROM lending_lender_integrations x
            WHERE x.application_id = w.application_id
            ORDER BY x.created_at DESC LIMIT 1
        ) lli ON w.application_id IS NOT NULL
        LEFT JOIN LATERAL (
            SELECT l2.loan_id, l2.status, l2.closed_at
            FROM lending_loans l2
            WHERE l2.application_id = w.application_id
            ORDER BY l2.created_at DESC LIMIT 1
        ) l ON w.application_id IS NOT NULL
        LEFT JOIN lending_loan_disbursements d
               ON d.loan_id = l.loan_id AND d.status = 'completed'
        LEFT JOIN lending_loan_terms t ON t.loan_id = l.loan_id
        WHERE {not_test}
          {pf}
    ),
    _j_flagged AS (
        SELECT jr.*,
            -- derived boolean flags (data.py:166-174)
            (jr.disbursed_at IS NOT NULL AND jr.loan_status IN ('active', 'closed')) AS disbursed,
            (jr.is_rejected IS TRUE AND jr.rejected_by_lc = 'quickmoney') AS screening_exit,
            (jr.lender_decision = 'rejected'
             OR (jr.is_rejected IS TRUE
                 AND jr.rejected_by_lc <> ''
                 AND jr.rejected_by_lc <> 'quickmoney')) AS lender_rejected,
            (jr.submitted_at IS NOT NULL OR jr.lender_decision IS NOT NULL) AS submitted,
            ((jr.lender_decision = 'approved')
             OR (jr.disbursed_at IS NOT NULL AND jr.loan_status IN ('active','closed'))) AS approved,
            (jr.af_at IS NOT NULL) AS af_paid,
            COALESCE(NULLIF(jr.phone, ''), jr.user_id::text) AS ckey
        FROM _journeys_raw jr
    ),
    _first_loan AS (
        -- min disbursed_at per customer across ALL data (phone fallback user_id)
        SELECT ckey, MIN(disbursed_at) AS first_disb_at
        FROM _j_flagged
        WHERE disbursed = TRUE
        GROUP BY ckey
    ),
    _loan_seq AS (
        -- sequence of this disbursal within the customer's disbursal history
        SELECT journey_id,
               ROW_NUMBER() OVER (
                   PARTITION BY ckey ORDER BY disbursed_at
               ) AS loan_seq
        FROM _j_flagged
        WHERE disbursed = TRUE
    ),
    _j AS (
        SELECT j.*,
            fl.first_disb_at,
            ls.loan_seq,
            (COALESCE(ls.loan_seq, 0) > 1) AS repeat_loan,
            (j.af_at IS NOT NULL AND fl.first_disb_at IS NOT NULL
                AND fl.first_disb_at < j.af_at) AS repeat_af,
            (fl.first_disb_at IS NOT NULL
                AND fl.first_disb_at < j.signup_at) AS repeat_cust
        FROM _j_flagged j
        LEFT JOIN _first_loan fl ON fl.ckey = j.ckey
        LEFT JOIN _loan_seq ls   ON ls.journey_id = j.journey_id
    )
    """
