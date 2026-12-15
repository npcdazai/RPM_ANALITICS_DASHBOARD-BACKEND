-- Rollback of 021_collections_mis.sql. Grants cascade on delete. Drops the ledger table (its entries are lost).
BEGIN;
DELETE FROM qcm.group_permissions WHERE permission_key IN ('dash.collections_mis', 'dash.collections_mis.edit');
DELETE FROM qcm.permissions WHERE key IN ('dash.collections_mis', 'dash.collections_mis.edit');
DROP TABLE IF EXISTS qcm.collections_npa_ledger;
COMMIT;
