-- Migration 005 — add token_version to qcm.app_users
--
-- Supports the "force logout" admin action. The JWT now carries a `tv`
-- (token version) claim; the token validator rejects a token whose `tv`
-- does not match the row's current `token_version`.
--
-- Bumping `token_version` instantly revokes every outstanding session for
-- that user, even inside their JWT TTL window. Default = 1 so existing
-- rows are not pre-revoked.
--
-- Idempotent: safe to re-run.

BEGIN;

ALTER TABLE qcm.app_users
    ADD COLUMN IF NOT EXISTS token_version INTEGER NOT NULL DEFAULT 1;

COMMIT;
