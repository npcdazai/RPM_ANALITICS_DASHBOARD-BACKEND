-- Rollback of 019_charges_share_by_type.sql: drop the rules row it inserted,
-- so the previous rules row is current again. Rows saved AFTER it (by people
-- on Commercial rules) already contain the typed charges_share and are kept;
-- the service still reads them. Workers pick the change up within 60 s.
BEGIN;
DELETE FROM qcm.intel_rules WHERE saved_by = 'migration-019';
COMMIT;
