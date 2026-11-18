-- Migration 001 — create qcm.app_users
--
-- Introduces the first dashboard-owned writable table. The table lives in
-- the same QuickMoney Postgres database as the operational data, under a
-- dedicated `qcm` schema so the dashboard's own state is grouped in one
-- namespace that can be granted / revoked / backed up separately.
--
-- Until this runs, the backend falls back to env-based single-user auth
-- (AUTH_USERNAME + AUTH_PASSWORD_HASH) with that user assigned the
-- `superadmin` role at runtime.
--
-- Written for: the DBA who runs this on first install. Idempotent — safe
-- to re-apply; nothing is dropped.

BEGIN;

CREATE SCHEMA IF NOT EXISTS qcm;

CREATE TABLE IF NOT EXISTS qcm.app_users (
    id              BIGSERIAL PRIMARY KEY,
    username        TEXT        NOT NULL UNIQUE,
    -- PBKDF2-HMAC-SHA256 hash in the service's own format:
    --   pbkdf2_sha256$<iterations>$<salt_hex>$<hash_hex>
    -- Set by `python set_password.py`, same format as the current env-based hash.
    password_hash   TEXT        NOT NULL,
    role            TEXT        NOT NULL
                    CHECK (role IN ('viewer', 'admin', 'superadmin')),
    -- Operational metadata.
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_by      TEXT                 DEFAULT NULL,
    -- `updated_at` is maintained by the writer (DBA SQL, future admin UI).
    -- No trigger — too few writes to justify the PL/pgSQL. If it drifts, the
    -- audit log (Phase B2) is the source of truth for "when did this change".
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    -- For account lock without deletion. NULL = active.
    disabled_at     TIMESTAMPTZ          DEFAULT NULL,
    -- Last successful login. Nullable so we can distinguish "never signed in".
    last_login_at   TIMESTAMPTZ          DEFAULT NULL
);

-- Case-insensitive login — usernames are compared lowercase on login, so the
-- unique constraint above is paired with a lower(username) index for lookup.
CREATE UNIQUE INDEX IF NOT EXISTS app_users_username_lower
    ON qcm.app_users (lower(username));

COMMIT;


-- ────────────────────────────────────────────────────────────────────────────
-- SEED DATA
--
-- The current environment-based user (AUTH_USERNAME) is migrated into the
-- table as the first superadmin. Run this block ONCE on first install, with
-- the real username and hash substituted. The backend keeps working in
-- env-fallback mode until this row exists.
--
-- Generate the hash on the backend host:
--   python set_password.py <plaintext>
-- which prints `pbkdf2_sha256$...` — paste it below.
--
-- Uncomment and edit before running:
--
-- INSERT INTO qcm.app_users (username, password_hash, role, created_by)
-- VALUES (
--     'admin',
--     'pbkdf2_sha256$240000$<salt>$<hash>',
--     'superadmin',
--     'migration-001'
-- )
-- ON CONFLICT (username) DO NOTHING;


-- ────────────────────────────────────────────────────────────────────────────
-- ROLE MANAGEMENT RECIPES
--
-- There is no admin UI in Phase A1. A superadmin adds / promotes / disables
-- users with these SQL statements:
--
-- There is no trigger on `updated_at` — bump it explicitly in each UPDATE
-- so the column stays meaningful. (The audit log in Phase B2 is still the
-- source of truth for "when did this change"; `updated_at` is a quick glance.)
--
-- Add a new user:
--   INSERT INTO qcm.app_users (username, password_hash, role, created_by)
--   VALUES ('rishi', 'pbkdf2_sha256$240000$...', 'admin', 'admin');
--
-- Promote an existing user:
--   UPDATE qcm.app_users SET role='admin', updated_at=NOW()
--     WHERE username='rishi';
--
-- Disable a user (keeps history, blocks login):
--   UPDATE qcm.app_users SET disabled_at=NOW(), updated_at=NOW()
--     WHERE username='rishi';
--
-- Re-enable:
--   UPDATE qcm.app_users SET disabled_at=NULL, updated_at=NOW()
--     WHERE username='rishi';
--
-- Rotate a password (use set_password.py to generate the hash):
--   UPDATE qcm.app_users SET password_hash='pbkdf2_sha256$...', updated_at=NOW()
--     WHERE username='rishi';
