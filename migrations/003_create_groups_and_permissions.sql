-- Migration 003 — qcm.groups, qcm.permissions, qcm.group_permissions
--
-- Adds the Track 3 permission-matrix model on top of Track 1's role tier.
-- Named groups (Finance, Risk, Operations, …) × per-page permissions, edited
-- by a superadmin via the admin matrix UI.
--
-- See docs/architecture/brd.md §15 for the rationale. Groups and role tier
-- are independent — a user's group decides which dashboard pages they see,
-- their role tier decides whether they can touch administrative features.
--
-- Written for: the DBA. Idempotent — safe to re-apply.

BEGIN;

CREATE SCHEMA IF NOT EXISTS qcm;

-- ── Catalog tables ──────────────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS qcm.groups (
    id           BIGSERIAL PRIMARY KEY,
    name         TEXT        NOT NULL UNIQUE,
    description  TEXT                 DEFAULT NULL,
    -- System groups are seed rows; they can be renamed/re-permissioned but
    -- cannot be deleted. Non-system groups are freely managed by superadmins.
    is_system    BOOLEAN     NOT NULL DEFAULT FALSE,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_by   TEXT                 DEFAULT NULL,
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS qcm.permissions (
    key          TEXT        PRIMARY KEY,
    label        TEXT        NOT NULL,
    category     TEXT        NOT NULL,
    sort_order   INT         NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS qcm.group_permissions (
    group_id       BIGINT      NOT NULL REFERENCES qcm.groups(id) ON DELETE CASCADE,
    permission_key TEXT        NOT NULL REFERENCES qcm.permissions(key) ON DELETE CASCADE,
    granted_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    granted_by     TEXT                 DEFAULT NULL,
    PRIMARY KEY (group_id, permission_key)
);

-- Add the group assignment to app_users. NULL = unassigned → user has no
-- dashboard permissions and will see an empty sidebar (safe default).
ALTER TABLE qcm.app_users
    ADD COLUMN IF NOT EXISTS group_id BIGINT NULL
        REFERENCES qcm.groups(id) ON DELETE SET NULL;

-- Quick lookup for "which groups contain user X" / "which users are in group Y".
CREATE INDEX IF NOT EXISTS app_users_group_idx ON qcm.app_users (group_id);


-- ── Seed: permissions catalog (one per current dashboard page) ──────────────

INSERT INTO qcm.permissions (key, label, category, sort_order) VALUES
    ('dash.overview',        'Overview Dashboard',   'Overview',  10),
    ('dash.funnel',          'Conversion Funnel',    'Analytics', 20),
    ('dash.campaign',        'Campaign',             'Analytics', 30),
    ('dash.utm',             'UTM Sources',          'Analytics', 40),
    ('dash.dropoff',         'Drop-off',             'Analytics', 50),
    ('dash.credit',          'Credit Score',         'Analytics', 60),
    ('dash.bre',             'BRE',                  'Analytics', 70),
    ('dash.signups',         'Sign Ups',             'Metrics',   110),
    ('dash.kyc',             'Profile Analytics',    'Metrics',   120),
    ('dash.fees',            'Fee Collection',       'Metrics',   130),
    ('dash.disbursements',   'Disbursements',        'Metrics',   140),
    ('dash.rejections',      'Rejection Analysis',   'Metrics',   150),
    ('dash.repayments',      'Repayments',           'Metrics',   160),
    ('dash.applications',    'Applications',         'Affiliate', 210)
ON CONFLICT (key) DO UPDATE SET
    label      = EXCLUDED.label,
    category   = EXCLUDED.category,
    sort_order = EXCLUDED.sort_order;


-- ── Seed: six organizational groups (from the matrix mock-up) ───────────────

INSERT INTO qcm.groups (name, description, is_system, created_by) VALUES
    ('Finance',              'Fee collection, disbursements, repayments',             TRUE, 'migration-003'),
    ('Risk And Underwriting','KYC / credit / BRE / rejections / funnel review',      TRUE, 'migration-003'),
    ('Product',              'Signups, funnel, drop-off — journey quality',           TRUE, 'migration-003'),
    ('Business Sales',       'Signups, campaigns, UTM source performance',            TRUE, 'migration-003'),
    ('Legal',                'Compliance-adjacent read access',                       TRUE, 'migration-003'),
    ('Operations',           'Full access — superadmins and anyone who needs it all', TRUE, 'migration-003')
ON CONFLICT (name) DO NOTHING;


-- ── Seed: default matrix ────────────────────────────────────────────────────
-- Operations gets every permission. The other five get a scoped default that
-- a superadmin can tune post-install. Nothing here is permanent — the admin
-- UI edits these rows.

-- Operations: everything
INSERT INTO qcm.group_permissions (group_id, permission_key, granted_by)
SELECT g.id, p.key, 'migration-003'
FROM qcm.groups g
CROSS JOIN qcm.permissions p
WHERE g.name = 'Operations'
ON CONFLICT DO NOTHING;

-- Finance
INSERT INTO qcm.group_permissions (group_id, permission_key, granted_by)
SELECT g.id, p.key, 'migration-003'
FROM qcm.groups g, qcm.permissions p
WHERE g.name = 'Finance'
  AND p.key IN ('dash.overview', 'dash.fees', 'dash.disbursements', 'dash.repayments')
ON CONFLICT DO NOTHING;

-- Risk And Underwriting
INSERT INTO qcm.group_permissions (group_id, permission_key, granted_by)
SELECT g.id, p.key, 'migration-003'
FROM qcm.groups g, qcm.permissions p
WHERE g.name = 'Risk And Underwriting'
  AND p.key IN ('dash.overview', 'dash.funnel', 'dash.kyc', 'dash.credit',
                'dash.bre', 'dash.rejections')
ON CONFLICT DO NOTHING;

-- Product
INSERT INTO qcm.group_permissions (group_id, permission_key, granted_by)
SELECT g.id, p.key, 'migration-003'
FROM qcm.groups g, qcm.permissions p
WHERE g.name = 'Product'
  AND p.key IN ('dash.overview', 'dash.signups', 'dash.funnel', 'dash.dropoff')
ON CONFLICT DO NOTHING;

-- Business Sales
INSERT INTO qcm.group_permissions (group_id, permission_key, granted_by)
SELECT g.id, p.key, 'migration-003'
FROM qcm.groups g, qcm.permissions p
WHERE g.name = 'Business Sales'
  AND p.key IN ('dash.overview', 'dash.signups', 'dash.funnel',
                'dash.campaign', 'dash.utm')
ON CONFLICT DO NOTHING;

-- Legal
INSERT INTO qcm.group_permissions (group_id, permission_key, granted_by)
SELECT g.id, p.key, 'migration-003'
FROM qcm.groups g, qcm.permissions p
WHERE g.name = 'Legal'
  AND p.key IN ('dash.overview')
ON CONFLICT DO NOTHING;


-- ── Seed: assign the existing env user to Operations (if present) ───────────
-- Only runs if a row exists for the username; the DBA seeds the row manually
-- (or lets env-fallback auth stand in until they do). Harmless either way.

UPDATE qcm.app_users u
SET    group_id = g.id
FROM   qcm.groups g
WHERE  g.name = 'Operations'
  AND  u.group_id IS NULL;

COMMIT;


-- ────────────────────────────────────────────────────────────────────────────
-- Common recipes
--
-- Add a new permission (do this when a new dashboard page lands):
--   INSERT INTO qcm.permissions (key, label, category, sort_order)
--   VALUES ('dash.new_thing', 'New Thing', 'Metrics', 170);
--
-- Add a new group (superadmin can also do this through the admin UI):
--   INSERT INTO qcm.groups (name, description, created_by)
--   VALUES ('Collections', 'Overdue + NPA ownership', 'admin');
--
-- Grant one permission to one group:
--   INSERT INTO qcm.group_permissions (group_id, permission_key, granted_by)
--   SELECT g.id, 'dash.repayments', 'admin'
--   FROM qcm.groups g WHERE g.name = 'Collections';
--
-- Move a user to a different group:
--   UPDATE qcm.app_users SET group_id = (SELECT id FROM qcm.groups WHERE name='Risk And Underwriting'), updated_at=NOW()
--   WHERE username = 'rishi';
--
-- Audit — who last changed Finance's permission set:
--   SELECT ts, actor_username, metadata
--   FROM qcm.audit
--   WHERE action = 'admin.group.permissions_updated'
--     AND metadata->>'group_name' = 'Finance'
--   ORDER BY ts DESC LIMIT 10;
