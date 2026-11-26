-- 015_rbac_roles_modules_sessions.sql
--
-- Rollback: 015_rbac_roles_modules_sessions.rollback.sql
-- Depends on: 001 (app_users), 003 (groups / permissions / group_permissions),
--             005 (token_version).
-- Applied by: `python -m app.auth.migrate`. It runs this file and then the
--             idempotent Python seed (app/auth/seed.py: seed_auth).
--
-- Moves the dashboard to a many-to-many RBAC model without dropping anything:
--
--   * qcm.groups IS the roles table. The API calls these rows "roles". Ids,
--     names and existing grants all stay the same.
--   * qcm.user_roles: user <-> role, many-to-many. It is backfilled from
--     app_users.group_id. group_id is kept and synced to the user's first
--     role, so a rollback (or an older backend build) still sees each user's
--     group.
--   * qcm.permissions gains a numeric `id` (the role API takes permissionIds)
--     plus `description` and `created_at`. `key` is still the slug and the PK.
--   * qcm.user_modules: per-user feature allocation, separate from roles. It
--     is backfilled once, when the table is first created: every existing
--     user gets every non-admin module, and superadmin-tier users also get
--     `admin`. Nobody loses a page.
--   * qcm.tokens: active sessions, one per user. Only sha256(token) is
--     stored. Logout and force-logout delete these rows.
--   * qcm.activity_logs: one row per successful /api/auth call.
--   * app_users gains email, name and password_set. password_hash becomes
--     nullable for invited users who have not set a password yet.
--
-- Idempotent. Safe to re-run.

BEGIN;

-- ── Users ───────────────────────────────────────────────────────────────────
ALTER TABLE qcm.app_users ADD COLUMN IF NOT EXISTS email        TEXT;
ALTER TABLE qcm.app_users ADD COLUMN IF NOT EXISTS name         TEXT;
ALTER TABLE qcm.app_users ADD COLUMN IF NOT EXISTS password_set BOOLEAN NOT NULL DEFAULT TRUE;
ALTER TABLE qcm.app_users ALTER COLUMN password_hash DROP NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS app_users_email_lower
    ON qcm.app_users (lower(email)) WHERE email IS NOT NULL;

-- ── Permissions: numeric id + description ───────────────────────────────────
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_schema = 'qcm' AND table_name = 'permissions'
                     AND column_name = 'id') THEN
        ALTER TABLE qcm.permissions ADD COLUMN id BIGSERIAL;
        ALTER TABLE qcm.permissions ADD CONSTRAINT permissions_id_key UNIQUE (id);
    END IF;
END $$;
ALTER TABLE qcm.permissions ADD COLUMN IF NOT EXISTS description TEXT;
ALTER TABLE qcm.permissions ADD COLUMN IF NOT EXISTS created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW();

-- Role names are compared case-insensitively (409 ROLE_NAME_TAKEN).
CREATE UNIQUE INDEX IF NOT EXISTS groups_name_lower ON qcm.groups (lower(name));

-- ── user_roles (many-to-many) ───────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS qcm.user_roles (
    user_id     BIGINT      NOT NULL REFERENCES qcm.app_users(id) ON DELETE CASCADE,
    role_id     BIGINT      NOT NULL REFERENCES qcm.groups(id)    ON DELETE CASCADE,
    assigned_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    assigned_by TEXT                 DEFAULT NULL,
    PRIMARY KEY (user_id, role_id)
);
CREATE INDEX IF NOT EXISTS user_roles_role_idx ON qcm.user_roles (role_id);

INSERT INTO qcm.user_roles (user_id, role_id, assigned_by)
SELECT u.id, u.group_id, 'migration-015'
FROM qcm.app_users u
WHERE u.group_id IS NOT NULL
ON CONFLICT DO NOTHING;

-- The Admin role holds every permission (granted by the seed). Existing
-- superadmins get it, because the admin endpoints are now gated by
-- permissions (users.*, roles.*, ...) rather than by the superadmin tier.
INSERT INTO qcm.groups (name, description, is_system, created_by)
SELECT 'Admin', 'Full access: every permission, including user and role administration',
       TRUE, 'migration-015'
WHERE NOT EXISTS (SELECT 1 FROM qcm.groups WHERE lower(name) = 'admin');

INSERT INTO qcm.user_roles (user_id, role_id, assigned_by)
SELECT u.id, g.id, 'migration-015'
FROM qcm.app_users u
JOIN qcm.groups g ON lower(g.name) = 'admin'
WHERE u.role = 'superadmin'
ON CONFLICT DO NOTHING;

-- ── user_modules (per-user feature allocation) ──────────────────────────────
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.tables
                   WHERE table_schema = 'qcm' AND table_name = 'user_modules') THEN
        CREATE TABLE qcm.user_modules (
            user_id    BIGINT      NOT NULL REFERENCES qcm.app_users(id) ON DELETE CASCADE,
            module_key TEXT        NOT NULL,
            granted_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (user_id, module_key)
        );
        -- One-time backfill, only when the table is first created, so a later
        -- re-run never re-grants a module an admin removed on purpose. Keep in
        -- step with app/auth/modules.py (the seed deletes unknown keys).
        INSERT INTO qcm.user_modules (user_id, module_key)
        SELECT u.id, m.key
        FROM qcm.app_users u
        CROSS JOIN (VALUES ('overview'), ('business'), ('sources'), ('journey'),
                           ('collections'), ('money'), ('records'), ('analytics'),
                           ('metrics')) AS m(key);
        INSERT INTO qcm.user_modules (user_id, module_key)
        SELECT u.id, 'admin' FROM qcm.app_users u WHERE u.role = 'superadmin';
    END IF;
END $$;

-- ── tokens (active sessions) ────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS qcm.tokens (
    id          BIGSERIAL   PRIMARY KEY,
    user_id     BIGINT      NOT NULL REFERENCES qcm.app_users(id) ON DELETE CASCADE,
    -- sha256(JWT) hex. The raw token is never stored, so a database read
    -- cannot be replayed as a login.
    token_hash  TEXT        NOT NULL UNIQUE,
    expires_at  TIMESTAMPTZ NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    client_ip   TEXT                 DEFAULT NULL,
    user_agent  TEXT                 DEFAULT NULL
);
CREATE INDEX IF NOT EXISTS tokens_user_idx    ON qcm.tokens (user_id);
CREATE INDEX IF NOT EXISTS tokens_expires_idx ON qcm.tokens (expires_at);

-- ── activity_logs ───────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS qcm.activity_logs (
    id          BIGSERIAL   PRIMARY KEY,
    user_id     BIGINT               REFERENCES qcm.app_users(id) ON DELETE SET NULL,
    username    TEXT                 DEFAULT NULL,
    method      TEXT        NOT NULL,
    path        TEXT        NOT NULL,
    status_code INT         NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS activity_logs_user_ts_idx ON qcm.activity_logs (user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS activity_logs_ts_idx      ON qcm.activity_logs (created_at DESC);

COMMIT;
