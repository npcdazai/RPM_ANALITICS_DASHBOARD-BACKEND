-- 012_intel_config_tables.sql
--
-- STATUS: WRITTEN, NOT APPLIED. Rollback: 012_intel_config_tables.rollback.sql
-- Depends on: 007 (qcm.intel_rules).
--
-- Editable Lending-Intelligence inputs move into the main database's `qcm`
-- schema (INTEL_PORT_PLAN.md §0.1). `qcm` becomes the single source of truth;
-- scripts/import_intel_config.py copies the portal's rows once.
--
-- Column lists follow Mis_portal_manish/intel/ops.py:21-35 exactly (same
-- names and meaning) so the one-time import is a straight copy, plus the
-- audit columns the portal already had.
--
-- Safe to re-run.

BEGIN;

-- Day-wise targets uploaded on the Target / Collections pages.
-- metric ∈ signups | af | disb_count | disb_amount | coll_amount (ops.py:60-61).
CREATE TABLE IF NOT EXISTS qcm.intel_daily_targets (
    day          date        NOT NULL,
    metric       text        NOT NULL,
    value        numeric     NOT NULL,
    uploaded_at  timestamptz NOT NULL DEFAULT now(),
    uploaded_by  text,
    PRIMARY KEY (day, metric)
);

CREATE TABLE IF NOT EXISTS qcm.intel_upload_log (
    id           bigserial   PRIMARY KEY,
    kind         text,
    month        text,
    rows         int,
    uploaded_by  text,
    uploaded_at  timestamptz NOT NULL DEFAULT now(),
    note         text
);

CREATE TABLE IF NOT EXISTS qcm.intel_expenses (
    id           bigserial   PRIMARY KEY,
    day          date        NOT NULL,
    category     text        NOT NULL,
    description  text,
    amount       numeric     NOT NULL,
    created_by   text,
    created_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS intel_expenses_day_idx ON qcm.intel_expenses (day);

-- Who works each loan: internal team or an agency. History kept with
-- valid_from / valid_to (an upload closes the previous open row).
CREATE TABLE IF NOT EXISTS qcm.collection_allocations (
    id           bigserial   PRIMARY KEY,
    loan_number  text        NOT NULL,
    alloc_type   text        NOT NULL,          -- internal | agency
    agency_name  text,
    agent_name   text,
    valid_from   timestamptz NOT NULL,
    valid_to     timestamptz,
    batch_id     text,
    uploaded_by  text,
    uploaded_at  timestamptz NOT NULL DEFAULT now(),
    note         text
);
CREATE INDEX IF NOT EXISTS collection_alloc_loan_idx
    ON qcm.collection_allocations (loan_number, valid_from DESC);

-- intel_rules (007) is reused unchanged: one JSONB document per save, latest
-- row wins. Add a lookup index for the history listing.
CREATE INDEX IF NOT EXISTS intel_rules_saved_idx ON qcm.intel_rules (saved_at DESC);

COMMIT;
