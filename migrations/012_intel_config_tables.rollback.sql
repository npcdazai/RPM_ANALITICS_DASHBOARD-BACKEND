-- Rollback of 012_intel_config_tables.sql. DESTROYS uploaded targets,
-- expenses and allocations — export them first.
BEGIN;
DROP INDEX IF EXISTS qcm.intel_rules_saved_idx;
DROP TABLE IF EXISTS qcm.collection_allocations;
DROP TABLE IF EXISTS qcm.intel_expenses;
DROP TABLE IF EXISTS qcm.intel_upload_log;
DROP TABLE IF EXISTS qcm.intel_daily_targets;
COMMIT;
