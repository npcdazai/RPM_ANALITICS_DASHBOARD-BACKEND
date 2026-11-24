-- Migration 008 — indexes for dashboard query predicates
--
-- STATUS: WRITTEN, NOT APPLIED. Review, test on a production-like clone, then
-- have the DBA apply it. Rollback: 008_dashboard_indexes.rollback.sql
--
-- Depends on: nothing (public schema tables owned by the Mongo→PG sync).
--
-- HOW TO RUN
--   CREATE INDEX CONCURRENTLY cannot run inside a transaction block, so this
--   file has NO BEGIN/COMMIT. Run it with psql in autocommit mode (the default),
--   one statement at a time, outside the sync's peak window:
--       psql "<conn>" -v ON_ERROR_STOP=1 -f migrations/008_dashboard_indexes.sql
--   If a CONCURRENTLY build fails it leaves an INVALID index behind; drop it
--   with the matching rollback statement and re-run that one statement.
--   Check:  SELECT indexrelid::regclass FROM pg_index WHERE NOT indisvalid;
--
-- Evidence (read-only catalog audit, 24-Nov-2026): sequential scans and rows
-- read since statistics start —
--   billing_assessment_fees  346,796 seq scans / 41.3 B rows
--   journey_workflow_steps    19,382 seq scans / 50.5 B rows
--   journey_workflows        308,345 seq scans / 17.6 B rows
-- Existing indexes were reviewed first (pg_indexes); none of the below
-- duplicates an existing index.
--
-- Write overhead: every index adds work to the sync's INSERT/UPDATE/DELETE on
-- the table. journey_workflow_steps is re-written by delete+insert (~40 M
-- inserts / ~31 M deletes observed), so idx 4 is the most expensive to keep;
-- it is partial (status='completed' only) to limit that. Consider dropping
-- the unused indexes listed in docs/QUICKMONEY_POSTGRESQL_OPTIMIZATION.md at
-- the same time to offset the cost.
--
-- Build-time estimates (planning numbers only — NOT measured; depend on
-- storage throughput and concurrent load; CONCURRENTLY scans the table twice):
--   1 billing_assessment_fees   ~61 MB heap   → seconds
--   2 journey_workflows         ~248 MB heap  → under a minute
--   3 journey_workflows         ~248 MB heap  → under a minute
--   4 journey_workflow_steps    ~1.7 GB heap  → several minutes
--   5 billing_payments          ~860 MB heap  → a few minutes

-- 1. Assessment-fee events by payment time.
--    Used by: overview /kpis /today /hourly-fees /range /platform-summary /monthly,
--    fees /summary /monthly /daily /detail, funnel activity (af_paid).
--    Predicate: assessment_fee_confirmed = true AND processing_fee_paid_at <range>
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_baf_paid_at_confirmed
    ON public.billing_assessment_fees (processing_fee_paid_at)
    INCLUDE (assessment_fee_amount, user_id)
    WHERE assessment_fee_confirmed = true;

-- 2. Workflow lookup by application_id.
--    Used by: Executive Overview journey frame (orphan-KYC NOT EXISTS probe),
--    funnel /standing (join on application_id), ready-for-disbursement CTEs.
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_wf_application_id
    ON public.journey_workflows (application_id)
    WHERE application_id IS NOT NULL;

-- 3. Workflows by creation time.
--    Used by: rejections (all endpoints filter created_at ranges), monthly trends.
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_wf_created_at
    ON public.journey_workflows (created_at);

-- 4. Completed journey steps by completion time.
--    Used by: funnel /stages activity mode, funnel /counts.
--    Predicate: status = 'completed' AND completed_at <range>; GROUP BY step_code
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_steps_completed_at
    ON public.journey_workflow_steps (completed_at)
    INCLUDE (step_code, workflow_id)
    WHERE status = 'completed';

-- 5. Payments by type/status/time.
--    Used by: repayments /summary (KPIs, monthly, 90-day daily), overview /range,
--    /platform-summary (loan_repayment ranges).
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_payments_type_status_completed
    ON public.billing_payments (payment_type, status, completed_at);
