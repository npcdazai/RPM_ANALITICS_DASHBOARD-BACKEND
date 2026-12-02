"""Journey-grain CTE builders.

Mirrors Manish's `intel/data.py::JOURNEY_SQL` + derived flag block
(data.py:144-195): one row per `journey_workflows.workflow_id`, with every
stage timestamp and boolean mask the Executive Overview needs. All KPI
queries in `repositories/executive_overview.py` wrap the frame and apply their
own filters.

Two sources produce the same `_j` frame:

  * ``journeys_cte(channel)``       — LIVE: joins the operational tables.
  * ``journey_facts_cte(channel)``  — PRECOMPUTED: reads
    ``analytics.journey_facts`` (maintained by app/workers/rollup.py) and
    applies only the cross-journey window flags at query time.

Both apply the test-user exclusion and the Web/App platform filter with the
same semantics (see `_is_app_expr`).

Performance note (2026-11 rewrite)
    The orphan-KYC fallback used to be a LATERAL subquery that, for every
    workflow, scanned and sorted the whole materialized `_orphan_kyc` CTE
    (no index on a CTE): planner cost ~1.6e9 per query. It is now a single
    set-based `DISTINCT ON` join (`_ko`) computed once per statement.
    Semantics are unchanged; ties on the time distance are now broken by
    kyc_id (previously arbitrary).

Source of truth: Mis_portal_manish/intel/data.py (2026-11-11).
"""
from app.services._sql.platform import pf_users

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


# Journey step order (Mis_portal_manish/intel/data.py:112-114). `step_idx` is
# the position of `current_step` in this list; unknown steps map to 0.
STEP_ORDER = (
    "login_signup", "personal_details", "assessment_fee_payment", "pan_verification",
    "professional_details", "ekyc_ckyc", "selfie_match", "address_submission", "credit_queue",
    "loan_application", "bank_details", "agreement_signing", "enach_mandate", "pdq_check",
    "disbursement",
)
STEP_IDX = {s: i for i, s in enumerate(STEP_ORDER)}


def _step_idx_expr(col: str) -> str:
    whens = " ".join(f"WHEN '{s}' THEN {i}" for i, s in enumerate(STEP_ORDER))
    return f"(CASE {col} {whens} ELSE 0 END)"


# Extended columns (intel pages). Mirrors JOURNEY_SQL in
# Mis_portal_manish/intel/data.py:33-64 column for column.
_EXT_COLS = f""",
            u.customer_id,
            w.application_id,
            COALESCE(NULLIF(utm.utm_medium, ''), 'unknown') AS utm_medium,
            w.rejection_reason AS journey_rejection_reason,
            (k.created_at {_IST}) AS kyc_started_at,
            CASE WHEN k.ekyc_status IN ('completed', 'verified', 'success') OR k.aadhaar_verified
                 THEN (COALESCE(k.aadhaar_verified_at, k.updated_at) {_IST}) END AS kyc_done_at,
            COALESCE(af.af_attempts, 0) AS af_attempts,
            COALESCE(lli.rejection_reason, k.lender_rejection_reason) AS lender_rejection_reason,
            l.loan_number,
            COALESCE(NULLIF((l.charges -> 'overdue') ->> 'total_charges', '')::numeric, 0) AS charges_applied,
            t.interest_amount,
            t.total_amount AS repay_amount,
            (l.due_date {_IST}) AS due_at,
            CASE WHEN d.loan_id IS NOT NULL THEN (d.disbursed_at {_IST}) END AS disbursed_txn_at,
            COALESCE(NULLIF(LOWER(ud.gender), ''), NULLIF(LOWER(pd.step_data ->> 'gender'), '')) AS gender,
            COALESCE(ud.dob, CASE WHEN (pd.step_data ->> 'date_of_birth') ~ '^\\d{{4}}-\\d{{2}}-\\d{{2}}'
                                  THEN analytics.try_date(LEFT(pd.step_data ->> 'date_of_birth', 10)) END) AS dob,
            COALESCE(ud.state, NULLIF(ad.step_data ->> 'state', '')) AS state,
            NULLIF(pd.step_data ->> 'pin_code', '') AS pincode,
            COALESCE(e.employment_type, ue.employment_type) AS employment_type,
            COALESCE(NULLIF(e.raw ->> 'income_range', ''), ue.income_range) AS income_range"""

# The extended joins. Each one is a LATERAL ... LIMIT 1 so a duplicate step or
# detail row can never fan a journey out into two fact rows (journey_id is the
# fact table's primary key); the portal joins them directly.
_EXT_JOINS = """
        LEFT JOIN LATERAL (
            SELECT x.gender, x.dob, x.state FROM kyc_user_details x
            WHERE x.kyc_id = k.kyc_id LIMIT 1
        ) ud ON k.kyc_id IS NOT NULL
        LEFT JOIN LATERAL (
            SELECT s.step_data FROM journey_workflow_steps s
            WHERE s.workflow_id = w.workflow_id AND s.step_name = 'personal_details'
              AND jsonb_typeof(s.step_data) = 'object'
            ORDER BY s.completed_at DESC NULLS LAST LIMIT 1
        ) pd ON TRUE
        LEFT JOIN LATERAL (
            SELECT s.step_data FROM journey_workflow_steps s
            WHERE s.workflow_id = w.workflow_id AND s.step_name = 'address_submission'
              AND jsonb_typeof(s.step_data) = 'object'
            ORDER BY s.completed_at DESC NULLS LAST LIMIT 1
        ) ad ON TRUE
        LEFT JOIN LATERAL (
            SELECT x.employment_type, x.raw FROM kyc_employment x
            WHERE x.kyc_id = k.kyc_id LIMIT 1
        ) e ON k.kyc_id IS NOT NULL
        LEFT JOIN LATERAL (
            -- employment saved under another KYC of the same customer (latest one)
            SELECT e2.employment_type, NULLIF(e2.raw ->> 'income_range', '') AS income_range
            FROM kyc_profiles k3 JOIN kyc_employment e2 ON e2.kyc_id = k3.kyc_id
            WHERE k3.user_id = w.user_id AND e2.employment_type IS NOT NULL
            ORDER BY k3.created_at DESC LIMIT 1
        ) ue ON e.employment_type IS NULL"""


def journeys_raw_sql(*, wf_filter: str = "TRUE", user_filter: str = "TRUE",
                     extra_cols: str = "", extended: bool = False,
                     prefilter: bool | None = None) -> tuple[str, str]:
    """Return (helper_ctes, raw_select) for the live journey frame.

    `wf_filter`   — predicate on journey_workflows aliased `w` / `w5`, already
                    written for alias `{w}` (used by the rollup worker to limit
                    the frame to changed workflows). Default: all.
    `user_filter` — predicate on kyc_profiles aliased `o` limiting the
                    orphan-KYC candidates (worker: affected users only).
    `extra_cols`  — additional select-list items (worker: ckey hash, is_app).
    `extended`    — add the intel-page columns (`_EXT_COLS`) and their joins.
                    Only the rollup worker uses it; it needs migration 013
                    (`analytics.try_date`).

    The caller adds the platform / test-user WHERE clause.

    `disbursed_at` (02-Dec-2026): the disbursal DATE of the completed disbursement row, with the time of day
    from kyc_profiles.lender_last_sync_at when that falls on the same date (the last-sync time alone moved
    105 loans into other months); only when a completed disbursement row exists. The disbursement row's own
    timestamp is kept as `disbursed_txn_at` in the extended frame. See
    docs/intel/DEFINITIONS.md for the comparison that drove this choice.

    `prefilter` (default: on whenever `wf_filter` is not "TRUE") selects the
    filtered workflows into a MATERIALIZED CTE `_wf` first and builds the frame
    from it. Without it the planner builds the frame for every journey (incl.
    the AF-payment aggregate over every KYC) and applies the filter last: a
    9k-journey incremental rollup pass took ~300 s and hit the worker's
    statement timeout. Same rows either way (the WHERE clause stays).
    """
    if prefilter is None:
        prefilter = wf_filter.strip().upper() != "TRUE"
    wf_src = "_wf" if prefilter else "journey_workflows"
    wf_cte = (f""",
    _wf AS MATERIALIZED (
        SELECT * FROM journey_workflows w WHERE ({wf_filter.format(w='w')})
    )""" if prefilter else "")
    helper = f"""
    _orphan_kyc AS MATERIALIZED (
        SELECT o.kyc_id, o.user_id, o.created_at
        FROM kyc_profiles o
        WHERE o.application_id IS NOT NULL
          AND ({user_filter})
          AND NOT EXISTS (
              SELECT 1 FROM journey_workflows w4
              WHERE w4.application_id = o.application_id
          )
    ),
    _ko AS MATERIALIZED (
        -- Nearest-in-time orphan KYC per workflow (same rule as before, but
        -- one hash join + one sort instead of a scan per workflow).
        SELECT DISTINCT ON (w5.workflow_id) w5.workflow_id, o.kyc_id
        FROM journey_workflows w5
        JOIN _orphan_kyc o ON o.user_id = w5.user_id
        WHERE w5.application_id IS NOT NULL
          AND ({wf_filter.format(w='w5')})
        ORDER BY w5.workflow_id,
                 ABS(EXTRACT(EPOCH FROM o.created_at - w5.created_at)),
                 o.kyc_id
    ){wf_cte}"""
    raw = f"""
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
            -- 02-Dec-2026: the DAY comes from the disbursement row (= MIS / Disbursements page). kyc.lender_last_sync_at
            -- is a LAST-sync time that moves on every re-sync (105 loans sat in the wrong month); it is used only for the
            -- time of day, and only when it falls on the disbursal date.
            CASE WHEN d.loan_id IS NOT NULL
                 THEN CASE WHEN (k.lender_last_sync_at {_IST})::date = (d.disbursed_at {_IST})::date
                           THEN (k.lender_last_sync_at {_IST}) ELSE (d.disbursed_at {_IST}) END END AS disbursed_at,
            t.principal_amount,
            t.processing_fee
            {_EXT_COLS if extended else ""}
            {extra_cols}
        FROM {wf_src} w
        LEFT JOIN core_users u ON u.user_id = w.user_id   -- 02-Dec-2026: keep journeys whose user row is missing (2 loans)
        LEFT JOIN journey_workflow_utm utm ON utm.workflow_id = w.workflow_id
        LEFT JOIN LATERAL (
            SELECT k2.kyc_id FROM kyc_profiles k2
            WHERE k2.application_id = w.application_id
            ORDER BY k2.created_at DESC LIMIT 1
        ) k0 ON w.application_id IS NOT NULL
        LEFT JOIN _ko ko
               ON ko.workflow_id = w.workflow_id
              AND w.application_id IS NOT NULL AND k0.kyc_id IS NULL
        LEFT JOIN kyc_profiles k ON k.kyc_id = COALESCE(k0.kyc_id, ko.kyc_id)
        LEFT JOIN LATERAL (
            SELECT
                (MIN(p.completed_at) FILTER (WHERE p.status = 'completed')) {_IST} AS af_at,
                (ARRAY_AGG(p.amount ORDER BY p.completed_at)
                    FILTER (WHERE p.status = 'completed'))[1] AS af_amount,
                COUNT(*) AS af_attempts
            FROM billing_payments p
            WHERE p.kyc_id = k.kyc_id
              AND p.payment_type = 'assessment_fee'
              AND COALESCE(p.is_simulation, FALSE) = FALSE
        ) af ON k.kyc_id IS NOT NULL
        LEFT JOIN LATERAL (
            SELECT x.approval_status, x.created_at, x.approved_at, x.rejected_at,
                   x.rejection_reason
            FROM lending_lender_integrations x
            WHERE x.application_id = w.application_id
            ORDER BY x.created_at DESC LIMIT 1
        ) lli ON w.application_id IS NOT NULL
        LEFT JOIN LATERAL (
            SELECT l2.loan_id, l2.status, l2.closed_at, l2.loan_number, l2.charges, l2.due_date
            FROM lending_loans l2
            WHERE l2.application_id = w.application_id
            ORDER BY l2.created_at DESC LIMIT 1
        ) l ON w.application_id IS NOT NULL
        LEFT JOIN lending_loan_disbursements d
               ON d.loan_id = l.loan_id AND d.status = 'completed'
        LEFT JOIN lending_loan_terms t ON t.loan_id = l.loan_id
        {_EXT_JOINS if extended else ""}
        WHERE ({wf_filter.format(w='w')})"""
    return helper, raw


# Derived per-row flags (data.py:166-174). Shared by both sources.
_FLAGS = """
            (jr.disbursed_at IS NOT NULL AND jr.loan_status IN ('active', 'closed', 'overdue')) AS disbursed,  -- 01-Dec-2026: overdue loans are disbursed loans (were dropped: 2,421 loans)
            (jr.is_rejected IS TRUE AND jr.rejected_by_lc = 'quickmoney') AS screening_exit,
            (jr.lender_decision = 'rejected'
             OR (jr.is_rejected IS TRUE
                 AND jr.rejected_by_lc <> ''
                 AND jr.rejected_by_lc <> 'quickmoney')) AS lender_rejected,
            (jr.submitted_at IS NOT NULL OR jr.lender_decision IS NOT NULL) AS submitted,
            ((jr.lender_decision = 'approved')
             OR (jr.disbursed_at IS NOT NULL AND jr.loan_status IN ('active', 'closed', 'overdue'))) AS approved,
            (jr.af_at IS NOT NULL) AS af_paid"""

# Cross-journey flags (first loan per customer, loan sequence). Computed at
# query time in both sources because they depend on the *filtered* frame
# (the Web/App filter changes which journeys a customer has).
_WINDOW_TAIL = """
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


def journeys_cte(channel: str = "all") -> str:
    """LIVE journey frame as the first CTE block(s), ending in `_j`.

    Caller prepends ``WITH`` and appends additional CTEs / a final SELECT.
    Includes the Manish test-user filter and the Web/App platform filter.
    `channel` here is the platform split ('all' | 'web' | 'app').
    """
    pf = pf_users(channel, "u.phone_number")
    not_test = _not_test("w.user_id")
    helper, raw = journeys_raw_sql()
    return f"""{helper},
    _journeys_raw AS ({raw}
          AND {not_test}
          {pf}
    ),
    _j_flagged AS (
        SELECT jr.*,{_FLAGS},
            COALESCE(NULLIF(jr.phone, ''), jr.user_id::text) AS ckey
        FROM _journeys_raw jr
    ),{_WINDOW_TAIL}"""


def journey_facts_cte(channel: str = "all") -> str:
    """PRECOMPUTED journey frame from `analytics.journey_facts`, ending in `_j`.

    The facts table stores the raw per-journey columns and per-row flags for
    every non-test journey, plus:
      * `ckey`   — md5 of the customer key (phone, else user_id). Only used
                   for grouping, so the raw phone number is not duplicated.
      * `is_app` — the result of `phone_number IN (app phones)` with SQL
                   three-valued semantics (NULL when the phone is NULL), so
                   `IS TRUE` / `IS FALSE` reproduce the live IN / NOT IN
                   filters exactly.
    """
    if channel == "app":
        pf = "AND f.is_app IS TRUE"
    elif channel == "web":
        pf = "AND f.is_app IS FALSE"
    else:
        pf = ""
    return f"""
    _j_flagged AS (
        SELECT f.journey_id, f.user_id, f.signup_at, f.utm_source, f.current_step,
               f.is_rejected, f.rejected_by_lc, f.last_activity_at, f.lender,
               f.af_at, f.af_amount, f.submitted_at, f.lender_decision,
               f.approved_at, f.lender_rejected_at, f.loan_id, f.loan_status,
               f.closed_at, f.disbursed_at, f.principal_amount, f.processing_fee,
               f.disbursed, f.screening_exit, f.lender_rejected, f.submitted,
               f.approved, f.af_paid, f.ckey
        FROM analytics.journey_facts f
        WHERE TRUE {pf}
    ),{_WINDOW_TAIL}"""


# Select-list used by the rollup worker to build analytics.journey_facts rows
# from the live frame (see app/workers/rollup.py).
FACT_EXTRA_COLS = """,
            md5(COALESCE(NULLIF(RIGHT(REGEXP_REPLACE(COALESCE(u.phone_number, ''), '\\D', '', 'g'), 10), ''),
                         w.user_id::text)) AS ckey,
            (u.phone_number IN (SELECT DISTINCT phone_number FROM comms_firebase_logs)) AS is_app"""


def journey_fact_flags() -> str:
    """Per-row flag expressions over alias `jr` (for the worker's INSERT)."""
    return _FLAGS


# Extended per-row flags over alias `jr` (Mis_portal_manish/intel/data.py:156-200).
# The cross-journey flags (first_disb_at, loan_seq, repeat_*, restarted) and
# campaign_family are NOT here: the worker recomputes them per customer after
# the insert (app/workers/rollup.py::refresh_customer_flags).
_SCREENING = "(jr.is_rejected IS TRUE AND jr.rejected_by_lc = 'quickmoney')"
_LENDER_REJ = ("(jr.lender_decision = 'rejected' OR (jr.is_rejected IS TRUE "
               "AND jr.rejected_by_lc <> '' AND jr.rejected_by_lc <> 'quickmoney'))")
_EXT_FLAGS = f""",
            -- partner channel = UTM source, plus " / medium" when the medium is a
            -- sub-channel name (not a numeric click id and not 'unknown')
            CASE WHEN jr.utm_medium !~ '^\\d{{4,}}$' AND jr.utm_medium <> 'unknown'
                 THEN jr.utm_source || ' / ' || jr.utm_medium ELSE jr.utm_source END AS channel,
            {_step_idx_expr('jr.current_step')} AS step_idx,
            ({_step_idx_expr('jr.current_step')} >= {STEP_IDX['loan_application']}) AS app_done,
            (jr.kyc_done_at IS NOT NULL
             OR {_step_idx_expr('jr.current_step')} >= {STEP_IDX['address_submission']}) AS kyc_done,
            CASE WHEN COALESCE({_LENDER_REJ}, FALSE) THEN 'Lender'
                 WHEN {_SCREENING} AND jr.current_step = 'credit_queue' THEN 'Manual (credit team)'
                 WHEN {_SCREENING} THEN 'Internal (system checks)' END AS rej_category,
            (FLOOR(EXTRACT(EPOCH FROM jr.signup_at - jr.dob::timestamp) / 86400) / 365.25)::numeric(6,2) AS age"""


def journey_fact_ext_flags() -> str:
    return _EXT_FLAGS


# sha256 of the 10-digit phone plus a server-side pepper (bound parameter
# `%(pepper)s`). Used only to join journeys to WhatsApp campaign touches, which
# store the same hash; the raw phone never lands in the analytics schema.
def phone_hash_expr(phone_col: str) -> str:
    return (f"CASE WHEN COALESCE({phone_col}, '') <> '' THEN "
            f"encode(sha256(convert_to({phone_col} || %(pepper)s, 'UTF8')), 'hex') END")


def not_test_predicate(col: str) -> str:
    return _not_test(col)
