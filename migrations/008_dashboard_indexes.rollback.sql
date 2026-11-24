-- Rollback for 008_dashboard_indexes.sql
-- Run in autocommit mode (no transaction): DROP INDEX CONCURRENTLY cannot run
-- inside BEGIN/COMMIT. Safe to re-run.
DROP INDEX CONCURRENTLY IF EXISTS public.idx_baf_paid_at_confirmed;
DROP INDEX CONCURRENTLY IF EXISTS public.idx_wf_application_id;
DROP INDEX CONCURRENTLY IF EXISTS public.idx_wf_created_at;
DROP INDEX CONCURRENTLY IF EXISTS public.idx_steps_completed_at;
DROP INDEX CONCURRENTLY IF EXISTS public.idx_payments_type_status_completed;
