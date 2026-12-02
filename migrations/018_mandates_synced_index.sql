-- Migration 018 — change-tracking index on lending_mandates (02-Dec-2026)
--
-- Rollback: 018_mandates_synced_index.rollback.sql
--
-- Why: the rollup worker now rebuilds only the loan-book rows whose sources
-- changed since the last pass (app/workers/rollup.py::_AFFECTED_LOANS_SQL),
-- instead of all ~15k loans every minute. One of those sources is
-- lending_mandates (NACH debits). Without this index, "which mandates changed
-- since the last pass" is a sequential scan of the table (109 MB, 31k rows on
-- 02-Dec-2026) every minute. Same pattern as migration 010.
--
-- HOW TO RUN: as the table owner (postgres), autocommit (CONCURRENTLY cannot
-- run in a transaction). Build time: about a second.

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_mandates_synced_at
    ON public.lending_mandates (_synced_at);
