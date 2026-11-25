-- 014_journey_facts_event_indexes.sql
--
-- STATUS: APPLIED to the configured backend database on 2026-11-24. Rollback: 014_journey_facts_event_indexes.rollback.sql
-- Depends on: 013 (extended journey_facts columns).
-- Run with psql outside a transaction: CREATE INDEX CONCURRENTLY cannot run
-- inside BEGIN/COMMIT. These partial indexes bound the daily period page's
-- submitted / approval / rejection / screening event scans to the selected days.

CREATE INDEX CONCURRENTLY IF NOT EXISTS journey_facts_submitted_idx
    ON analytics.journey_facts (submitted_at) WHERE submitted;
CREATE INDEX CONCURRENTLY IF NOT EXISTS journey_facts_approved_idx
    ON analytics.journey_facts (approved_at) WHERE approved;
CREATE INDEX CONCURRENTLY IF NOT EXISTS journey_facts_rejected_event_idx
    ON analytics.journey_facts ((COALESCE(lender_rejected_at, last_activity_at)))
    WHERE lender_rejected;
CREATE INDEX CONCURRENTLY IF NOT EXISTS journey_facts_screening_event_idx
    ON analytics.journey_facts (last_activity_at) WHERE screening_exit;
CREATE INDEX CONCURRENTLY IF NOT EXISTS journey_facts_lender_idx
    ON analytics.journey_facts (lender) WHERE lender IS NOT NULL;
