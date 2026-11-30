-- Rollback for 016_kpi_live_tail_indexes.sql
-- Autocommit mode (no transaction). Safe to re-run. Totals stay exact without
-- these indexes; the live tail just falls back to slower scans.
DROP INDEX CONCURRENTLY IF EXISTS public.idx_kycscore_fetched_at;
DROP INDEX CONCURRENTLY IF EXISTS public.idx_baf_paid_at_confirmed;
DROP INDEX CONCURRENTLY IF EXISTS public.idx_disb_completed_at_amounts;
