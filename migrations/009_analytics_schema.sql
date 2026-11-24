-- Migration 009 — incremental KPI rollup tables (analytics schema)
--
-- STATUS: WRITTEN, NOT APPLIED. Rollback: 009_analytics_schema.rollback.sql
--
-- Depends on: 010_rollup_change_indexes.sql should be applied BEFORE the rollup
-- worker is started in incremental mode (without those indexes each
-- incremental pass scans the source tables sequentially).
--
-- What this enables
--   app/workers/rollup.py maintains these tables incrementally; the API reads
--   them only when ANALYTICS_ROLLUPS_ENABLED=1 AND the backfill has completed
--   AND the last incremental run is fresh (app/repositories/rollups.py).
--   Until then the dashboard keeps using its live queries — applying this
--   migration on its own changes no dashboard behavior.
--
-- Ownership / privileges
--   Run as the role that should own the schema. The worker uses the
--   application's existing DB connection settings (no new role is created by
--   this migration); that role needs INSERT/UPDATE/DELETE/SELECT on these
--   tables and CREATE TEMP on the database. Granting those is a DBA decision
--   and is intentionally NOT part of this file.
--
-- Idempotent. One transaction.

BEGIN;

CREATE SCHEMA IF NOT EXISTS analytics;

-- One row per (metric, IST calendar day, dimension).
--   cnt        rows matching the metric's predicate on that day
--   cnt_a/b    secondary filtered counts (e.g. rejected; approved/rejected; >=700/<700)
--   amount     SUM of the metric's main amount (NULL when every source value is NULL,
--              exactly like SUM() in the live query)
--   amount2    SUM of a second amount (e.g. net disbursed)
--   amount_n   COUNT of non-NULL amount values (for exact AVG = SUM/amount_n)
CREATE TABLE IF NOT EXISTS analytics.daily_metrics (
    metric      text        NOT NULL,
    day         date        NOT NULL,
    dim1        text        NOT NULL DEFAULT '',
    cnt         bigint      NOT NULL,
    cnt_a       bigint      NOT NULL DEFAULT 0,
    cnt_b       bigint      NOT NULL DEFAULT 0,
    amount      numeric,
    amount2     numeric,
    amount_n    bigint      NOT NULL DEFAULT 0,
    updated_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (metric, day, dim1)
);

-- One row per non-test journey: the Executive Overview frame before the
-- cross-journey window flags (those are computed at query time because they
-- depend on the Web/App filter). No raw phone number is stored: `ckey` is an
-- md5 of the customer key and is only used for grouping.
CREATE TABLE IF NOT EXISTS analytics.journey_facts (
    journey_id          character(24) PRIMARY KEY,
    user_id             character(24) NOT NULL,
    ckey                text          NOT NULL,
    is_app              boolean,                 -- NULL when phone is NULL (IN/NOT IN semantics)
    signup_at           timestamptz,
    utm_source          text,
    current_step        text,
    is_rejected         boolean,
    rejected_by_lc      text,
    last_activity_at    timestamptz,
    lender              text,
    af_at               timestamptz,
    af_amount           numeric(14,2),
    submitted_at        timestamptz,
    lender_decision     text,
    approved_at         timestamptz,
    lender_rejected_at  timestamptz,
    loan_id             character(24),
    loan_status         text,
    closed_at           timestamptz,
    disbursed_at        timestamptz,
    principal_amount    numeric(14,2),
    processing_fee      numeric(14,2),
    -- Per-row flags. Nullable ON PURPOSE: the live frame computes them with
    -- SQL three-valued logic (e.g. `lender_decision = 'approved' OR …` is NULL
    -- when lender_decision is NULL), and `FILTER (WHERE flag)` / `NOT flag`
    -- treat NULL differently from FALSE. Storing NULL keeps results identical.
    disbursed           boolean,
    screening_exit      boolean,
    lender_rejected     boolean,
    submitted           boolean,
    approved            boolean,
    af_paid             boolean,
    refreshed_at        timestamptz   NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS journey_facts_user_idx ON analytics.journey_facts (user_id);
CREATE INDEX IF NOT EXISTS journey_facts_ckey_idx ON analytics.journey_facts (ckey);

-- Progress per source table (or 'journey_facts').
CREATE TABLE IF NOT EXISTS analytics.rollup_watermarks (
    source           text        PRIMARY KEY,
    synced_upto      timestamptz,             -- changes up to here have been processed
    backfilled_at    timestamptz,             -- set when the initial backfill completed
    last_success_at  timestamptz,
    last_error       text,
    last_error_at    timestamptz,
    consecutive_failures integer NOT NULL DEFAULT 0,
    rows_written     bigint      NOT NULL DEFAULT 0,
    lag_seconds      numeric                  -- now() - synced_upto at the end of the last run
);

-- One row per worker run (audit trail of the pipeline itself).
CREATE TABLE IF NOT EXISTS analytics.rollup_runs (
    id           bigserial   PRIMARY KEY,
    mode         text        NOT NULL,        -- backfill | incremental | reconcile | verify
    started_at   timestamptz NOT NULL DEFAULT now(),
    finished_at  timestamptz,
    status       text        NOT NULL DEFAULT 'running',  -- running | ok | failed
    details      jsonb       NOT NULL DEFAULT '{}'::jsonb,
    error        text
);
CREATE INDEX IF NOT EXISTS rollup_runs_started_idx ON analytics.rollup_runs (started_at DESC);

COMMIT;
