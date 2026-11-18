-- 004_remove_applications_permission.sql
--
-- Drop the `dash.applications` permission along with its matrix edges.
-- The Applications page itself has been removed from the dashboard.
--
-- Safe to re-run: deletes are keyed on the permission key.

BEGIN;

DELETE FROM qcm.group_permissions
WHERE permission_key = 'dash.applications';

DELETE FROM qcm.permissions
WHERE key = 'dash.applications';

COMMIT;
