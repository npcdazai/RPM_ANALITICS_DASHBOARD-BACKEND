-- Migration 017 — ordered index for the Leads record list (default sort)
--
-- STATUS: WRITTEN, NOT APPLIED. Rollback: 017_journey_facts_leads_order_index.rollback.sql
--
-- Why: paged record lists no longer count every matching row (no
-- COUNT(*) OVER ()); they fetch page_size + 1 rows in the table's order. The
-- Leads table's default order is
--     signup_at DESC NULLS LAST, journey_id DESC
-- which no index matches (journey_facts_signup_idx is (signup_at) ASC with
-- NULLS LAST, and has no journey_id tiebreak), so Postgres still has to sort
-- every journey in the date window (~250k for one month) to return 25 rows:
-- 0.35 s serial on production 2026-11-30. With this index the default view
-- walks the index in order and stops after page_size + 1 rows (+ the OFFSET),
-- so early pages cost milliseconds. Other sort keys are unaffected.
--
-- HOW TO RUN: no transaction block (CONCURRENTLY). psql autocommit, outside
-- the rollup worker's busy minutes if possible.
--
-- Write overhead: one more B-tree entry per journey_facts insert. The rollup
-- worker DELETE+INSERTs every affected journey each pass (~12k rows/minute on
-- production), so this adds that many index entries per pass. journey_facts
-- is ~1.2 GB / ~720k rows; expect an index of roughly 30-40 MB (estimate).

CREATE INDEX CONCURRENTLY IF NOT EXISTS journey_facts_signup_desc_journey_idx
    ON analytics.journey_facts (signup_at DESC NULLS LAST, journey_id DESC);
