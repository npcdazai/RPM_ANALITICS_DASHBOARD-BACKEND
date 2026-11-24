-- Rollback for 010_rollup_change_indexes.sql
-- Stop the rollup worker first. Autocommit mode (no transaction). Safe to re-run.
DROP INDEX CONCURRENTLY IF EXISTS public.idx_core_users_synced_at;
DROP INDEX CONCURRENTLY IF EXISTS public.idx_kyc_profiles_synced_at;
DROP INDEX CONCURRENTLY IF EXISTS public.idx_baf_synced_at;
DROP INDEX CONCURRENTLY IF EXISTS public.idx_payments_synced_at;
DROP INDEX CONCURRENTLY IF EXISTS public.idx_wf_synced_at;
DROP INDEX CONCURRENTLY IF EXISTS public.idx_utm_updated_at;
DROP INDEX CONCURRENTLY IF EXISTS public.idx_loans_synced_at;
DROP INDEX CONCURRENTLY IF EXISTS public.idx_disb_synced_at;
DROP INDEX CONCURRENTLY IF EXISTS public.idx_terms_synced_at;
DROP INDEX CONCURRENTLY IF EXISTS public.idx_li_synced_at;
DROP INDEX CONCURRENTLY IF EXISTS public.idx_bre_synced_at;
DROP INDEX CONCURRENTLY IF EXISTS public.idx_kycscore_synced_at;
DROP INDEX CONCURRENTLY IF EXISTS public.idx_fblogs_synced_at;
