-- Rollback of 020_add_infunnel_permission.sql. Grants cascade on delete.
BEGIN;
DELETE FROM qcm.group_permissions WHERE permission_key = 'dash.infunnel';
DELETE FROM qcm.permissions WHERE key = 'dash.infunnel';
COMMIT;
