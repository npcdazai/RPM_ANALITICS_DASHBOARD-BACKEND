-- 014_journey_facts_event_indexes.rollback.sql
-- Run with psql outside a transaction: DROP INDEX CONCURRENTLY cannot run
-- inside BEGIN/COMMIT.

DROP INDEX CONCURRENTLY IF EXISTS analytics.journey_facts_lender_idx;
DROP INDEX CONCURRENTLY IF EXISTS analytics.journey_facts_screening_event_idx;
DROP INDEX CONCURRENTLY IF EXISTS analytics.journey_facts_rejected_event_idx;
DROP INDEX CONCURRENTLY IF EXISTS analytics.journey_facts_approved_idx;
DROP INDEX CONCURRENTLY IF EXISTS analytics.journey_facts_submitted_idx;