-- Rollback of 014_campaign_aggregates.sql. Stop app/workers/campaigns_import.py first.
BEGIN;
DROP INDEX IF EXISTS analytics.campaign_touches_campaign_idx;
DROP TABLE IF EXISTS analytics.campaign_events;
DROP TABLE IF EXISTS analytics.campaign_funnel;
COMMIT;
