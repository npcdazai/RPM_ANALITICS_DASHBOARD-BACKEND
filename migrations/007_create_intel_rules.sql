-- 007_create_intel_rules.sql
--
-- Versioned commercial rules used by the Executive Overview (QM commission,
-- partner AF share, GST, lender client shares). Mirrors the Manish MIS
-- portal's `intel_rules` table: every save inserts a new row, latest row
-- wins, full audit history kept.
--
-- The payload is a single JSONB blob so a rules edit never needs a schema
-- change. The Python layer (`app/services/_intel_rules.py`) merges it onto
-- its defaults, so partial payloads are safe.
--
-- Safe to re-run: table create is idempotent, seed is on-conflict skipped.

BEGIN;

CREATE SCHEMA IF NOT EXISTS qcm;

CREATE TABLE IF NOT EXISTS qcm.intel_rules (
    id         BIGSERIAL     PRIMARY KEY,
    saved_at   TIMESTAMPTZ   NOT NULL DEFAULT NOW(),
    saved_by   TEXT                   DEFAULT NULL,
    note       TEXT                   DEFAULT NULL,
    rules      JSONB         NOT NULL
);

CREATE INDEX IF NOT EXISTS intel_rules_latest_idx ON qcm.intel_rules (id DESC);

-- Seed the starting row — values confirmed on the Manish portal as of
-- 11-Nov-2026. The service's DEFAULTS mirror this; the seed is here so an
-- operator browsing `qcm.intel_rules` sees the live values without having
-- to read Python source.
INSERT INTO qcm.intel_rules (saved_by, note, rules)
SELECT 'migration-007',
       'Initial values ported from Manish MIS portal (confirmed 11-Nov-2026).',
       jsonb_build_object(
         'pf_rate',              0.15,
         'gst',                  0.18,
         'partner_af_share',     0.50,
         'partner_window_days',  30,
         'lenders', jsonb_build_array(
           jsonb_build_object('lender', 'fintree', 'client_share_pct', 3.5,  'effective_from', '2026-01-01'),
           jsonb_build_object('lender', 'ruloans', 'client_share_pct', 2.25, 'effective_from', '2026-01-01'),
           jsonb_build_object('lender', 'ruloans', 'client_share_pct', 2.5,  'effective_from', '2026-07-01')
         )
       )
WHERE NOT EXISTS (SELECT 1 FROM qcm.intel_rules);

COMMIT;
