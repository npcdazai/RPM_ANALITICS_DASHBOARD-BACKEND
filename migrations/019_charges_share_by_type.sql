-- 019_charges_share_by_type.sql
--
-- Rollback: 019_charges_share_by_type.rollback.sql
-- Depends on: 007 (qcm.intel_rules).
--
-- Charges sharing with lenders becomes per lender AND per charge type
-- (owner decision, 11-Dec-2026). The commercial rules document's
-- `charges_share` changes from [{lender, lender_share_pct}] to
-- [{lender, charge_type: bounce|penal, qm_share_pct, effective_from}]
-- (qm_share_pct = % of the charge QuickMoney keeps; the lender gets the rest).
-- Decided defaults:
--     RULOANS  bounce 100% QuickMoney · penal 100% QuickMoney
--     FINTREE  bounce   0% QuickMoney (100% Fintree) · penal 100% QuickMoney
--     any other lender: no row = 100% QuickMoney for both (editable on
--     Commercial rules).
--
-- Rules are versioned (every save is a new row, latest wins), so this
-- migration does not edit a row: it inserts ONE new row = the latest rules
-- with `charges_share` replaced, saved_by 'migration-019', so the change is
-- visible in the rules history like any other save. Legacy rows are still
-- read correctly (the service converts {lender, lender_share_pct} to one row
-- per type), so the migration is only needed to put the decided defaults in
-- force when the live rules already carry a (legacy or empty) charges_share.
--
-- Idempotent: skipped when the latest rules row already has typed rows.

BEGIN;

INSERT INTO qcm.intel_rules (saved_by, note, rules)
SELECT 'migration-019',
       'Charges sharing per lender and charge type (owner decision 11-Dec-2026): '
       'Ruloans bounce 100% / penal 100% QuickMoney; Fintree bounce 0% (100% Fintree) / penal 100% QuickMoney; '
       'other lenders 100% QuickMoney.',
       COALESCE((SELECT r.rules FROM qcm.intel_rules r ORDER BY r.id DESC LIMIT 1), '{}'::jsonb)
       || jsonb_build_object('charges_share', jsonb_build_array(
            jsonb_build_object('lender', 'FINTREE FINANCE PRIVATE LIMITED', 'charge_type', 'bounce',
                               'qm_share_pct', 0,   'effective_from', '2026-01-01'),
            jsonb_build_object('lender', 'FINTREE FINANCE PRIVATE LIMITED', 'charge_type', 'penal',
                               'qm_share_pct', 100, 'effective_from', '2026-01-01'),
            jsonb_build_object('lender', 'RULOANS FINANCIAL SERVICES P LTD', 'charge_type', 'bounce',
                               'qm_share_pct', 100, 'effective_from', '2026-01-01'),
            jsonb_build_object('lender', 'RULOANS FINANCIAL SERVICES P LTD', 'charge_type', 'penal',
                               'qm_share_pct', 100, 'effective_from', '2026-01-01')))
WHERE NOT EXISTS (
    SELECT 1
    FROM (SELECT r.rules FROM qcm.intel_rules r ORDER BY r.id DESC LIMIT 1) latest,
         jsonb_array_elements(CASE WHEN jsonb_typeof(latest.rules -> 'charges_share') = 'array'
                                   THEN latest.rules -> 'charges_share' ELSE '[]'::jsonb END) e
    WHERE e ? 'charge_type');

COMMIT;
