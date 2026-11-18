-- 006_add_executive_overview_permission.sql
--
-- Adds the `dash.executive_overview` permission for the new Business →
-- Executive Overview page. Seeds grants onto the natural audiences
-- (Operations full access, Finance + Business Sales + Risk for day-to-day
-- commercial review). Any other group gets access through the admin
-- Permissions matrix.
--
-- Safe to re-run: all inserts are idempotent.

BEGIN;

INSERT INTO qcm.permissions (key, label, category, sort_order) VALUES
    ('dash.executive_overview', 'Executive Overview', 'Business', 5)
ON CONFLICT (key) DO UPDATE SET
    label      = EXCLUDED.label,
    category   = EXCLUDED.category,
    sort_order = EXCLUDED.sort_order;

-- Operations: full access, consistent with migration 003.
INSERT INTO qcm.group_permissions (group_id, permission_key, granted_by)
SELECT g.id, 'dash.executive_overview', 'migration-006'
FROM qcm.groups g
WHERE g.name = 'Operations'
ON CONFLICT DO NOTHING;

-- Finance, Business Sales, Risk And Underwriting: Executive Overview is their
-- daily read, so grant by default. Superadmins can revoke in the matrix.
INSERT INTO qcm.group_permissions (group_id, permission_key, granted_by)
SELECT g.id, 'dash.executive_overview', 'migration-006'
FROM qcm.groups g
WHERE g.name IN ('Finance', 'Business Sales', 'Risk And Underwriting')
ON CONFLICT DO NOTHING;

COMMIT;
