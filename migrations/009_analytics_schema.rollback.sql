-- Rollback for 009_analytics_schema.sql
--
-- Before running: set ANALYTICS_ROLLUPS_ENABLED=0 (or unset) and stop the
-- rollup worker. The API falls back to live queries automatically when the
-- tables are missing, so dropping them never breaks the dashboard.
--
-- Destroys only derived data (everything here can be rebuilt with
-- `python -m app.workers.rollup backfill`). Safe to re-run.

BEGIN;
DROP TABLE IF EXISTS analytics.rollup_runs;
DROP TABLE IF EXISTS analytics.rollup_watermarks;
DROP TABLE IF EXISTS analytics.journey_facts;
DROP TABLE IF EXISTS analytics.daily_metrics;
-- Drop the schema only if nothing else lives in it.
DROP SCHEMA IF EXISTS analytics RESTRICT;
COMMIT;
