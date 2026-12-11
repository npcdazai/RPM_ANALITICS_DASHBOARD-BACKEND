-- 020_add_infunnel_permission.sql
--
-- Rollback: 020_add_infunnel_permission.rollback.sql
-- Depends on: 003 (qcm.permissions / qcm.groups / qcm.group_permissions),
--             011 (intel page permissions).
--
-- Page permission for the Lending Intelligence "In-funnel now" page
-- (/api/intel/infunnel, Journey group): who is in the funnel right now —
-- signed up but AF not paid, AF paid but not yet disbursed, ready for
-- disbursal.
--
-- Granted to every role (group) that already has the funnel pages:
-- `dash.funnel` (older conversion-funnel page, migration 003) or
-- `dash.funnel_tat` (intel Funnel & turnaround, migration 011), plus the
-- Admin role (which holds every permission). The page shows phone numbers
-- masked unless the user also has `dash.leads.pii`.
--
-- Idempotent.

BEGIN;

INSERT INTO qcm.permissions (key, label, category, sort_order) VALUES
    ('dash.infunnel', 'In-funnel now', 'Intel · Journey', 326)
ON CONFLICT (key) DO UPDATE SET
    label      = EXCLUDED.label,
    category   = EXCLUDED.category,
    sort_order = EXCLUDED.sort_order;

INSERT INTO qcm.group_permissions (group_id, permission_key, granted_by)
SELECT DISTINCT gp.group_id, 'dash.infunnel', 'migration-020'
FROM qcm.group_permissions gp
WHERE gp.permission_key IN ('dash.funnel', 'dash.funnel_tat')
ON CONFLICT DO NOTHING;

INSERT INTO qcm.group_permissions (group_id, permission_key, granted_by)
SELECT g.id, 'dash.infunnel', 'migration-020'
FROM qcm.groups g
WHERE lower(g.name) = 'admin'
ON CONFLICT DO NOTHING;

COMMIT;
