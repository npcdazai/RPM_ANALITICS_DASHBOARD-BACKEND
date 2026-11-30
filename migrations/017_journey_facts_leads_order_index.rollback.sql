-- Rollback for 017_journey_facts_leads_order_index.sql
-- Autocommit mode (no transaction). Safe to re-run. Leads pages stay correct
-- without it; the default view just sorts the date window again.
DROP INDEX CONCURRENTLY IF EXISTS analytics.journey_facts_signup_desc_journey_idx;
