-- Rollback for 018_mandates_synced_index.sql. Autocommit mode. Safe to re-run.
-- The rollup worker keeps working without it (sequential scan of lending_mandates).
DROP INDEX CONCURRENTLY IF EXISTS public.idx_mandates_synced_at;
