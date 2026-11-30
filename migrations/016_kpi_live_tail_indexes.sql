-- Migration 016 — indexes for the live tail of the headline KPI totals
--
-- STATUS: WRITTEN, NOT APPLIED. Rollback: 016_kpi_live_tail_indexes.rollback.sql
--
-- Why: headline totals are rollup days + a live COUNT/SUM of rows dated on or
-- after the start of yesterday (IST) — app/repositories/rollups.headline_totals.
-- That tail needs an index on each KPI's date column. Checked on production
-- 2026-11-30 before writing this:
--   core_users.created_at             covered (core_users_created_at_idx, idx_users_created)
--   kyc_profiles.created_at           covered (kyc_profiles_created_at_idx, idx_kyc_created)
--   lending_loan_disbursements        covered for the row filter by idx_disb_status
--                                     (status, disbursed_at DESC); the covering index
--                                     below makes the tail index-only (no heap fetch)
--   kyc_credit_scores.fetched_at      NOT covered -> seq scan of ~540k rows
--   billing_assessment_fees
--     .processing_fee_paid_at         NOT covered -> seq scan of ~410k rows
-- Without these the totals stay exact; the tail is just slower.
--
-- HOW TO RUN: no transaction block (CONCURRENTLY). psql autocommit, one
-- statement at a time, outside sync peak hours.
--
-- Write overhead: one extra B-tree entry per insert/update of each table (the
-- partial ones only for rows matching their predicate). Sizes: kyc_credit_scores
-- ~312 MB heap, billing_assessment_fees ~143 MB, lending_loan_disbursements ~17 MB.

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_kycscore_fetched_at
    ON public.kyc_credit_scores (fetched_at);

-- Only paid, confirmed fees are counted; INCLUDE the amount for an index-only SUM.
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_baf_paid_at_confirmed
    ON public.billing_assessment_fees (processing_fee_paid_at)
    INCLUDE (assessment_fee_amount)
    WHERE assessment_fee_confirmed = true;

-- Completed disbursements by date with both summed amounts: index-only tail.
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_disb_completed_at_amounts
    ON public.lending_loan_disbursements (disbursed_at)
    INCLUDE (amount, net_disbursed_amount)
    WHERE status = 'completed';
