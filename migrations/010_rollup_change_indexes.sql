-- Migration 010 — change-tracking indexes for the incremental rollup worker
--
-- STATUS: WRITTEN, NOT APPLIED. Rollback: 010_rollup_change_indexes.rollback.sql
--
-- Why: each incremental pass of app/workers/rollup.py asks every source table
-- "which rows changed since the last pass?" (`_synced_at > watermark`, or
-- `updated_at` for journey_workflow_utm, which has no `_synced_at`). Without an
-- index that is a sequential scan of every source table every pass — exactly
-- the full-history work the rollups exist to remove. With these indexes a pass
-- touches only the changed rows.
--
-- Only needed if/when the rollup worker is enabled. Apply BEFORE starting the
-- worker in incremental mode.
--
-- HOW TO RUN: no transaction block (CONCURRENTLY). psql autocommit, one
-- statement at a time, outside sync peak hours.
--
-- Write overhead: one extra B-tree entry per insert/update on each table. The
-- sync stamps `_synced_at` on every write, so every write touches the index.
-- Largest tables: core_users (~760 MB heap), kyc_profiles (~803 MB),
-- billing_payments (~860 MB). Build-time estimates (planning only, NOT
-- measured): seconds to a few minutes per table.

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_core_users_synced_at
    ON public.core_users (_synced_at);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_kyc_profiles_synced_at
    ON public.kyc_profiles (_synced_at);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_baf_synced_at
    ON public.billing_assessment_fees (_synced_at);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_payments_synced_at
    ON public.billing_payments (_synced_at);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_wf_synced_at
    ON public.journey_workflows (_synced_at);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_utm_updated_at
    ON public.journey_workflow_utm (updated_at);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_loans_synced_at
    ON public.lending_loans (_synced_at);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_disb_synced_at
    ON public.lending_loan_disbursements (_synced_at);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_terms_synced_at
    ON public.lending_loan_terms (_synced_at);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_li_synced_at
    ON public.lending_lender_integrations (_synced_at);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_bre_synced_at
    ON public.lending_loan_bre_evaluations (_synced_at);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_kycscore_synced_at
    ON public.kyc_credit_scores (_synced_at);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_fblogs_synced_at
    ON public.comms_firebase_logs (_synced_at);
