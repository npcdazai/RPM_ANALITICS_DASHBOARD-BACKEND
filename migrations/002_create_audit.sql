-- Migration 002 — create qcm.audit
--
-- Forensic trail for security- and compliance-relevant actions. Append-only
-- except for the purge job (not shipped yet; retention is 2 years per BRD
-- §12 decision 6 — ratified later with legal/compliance).
--
-- Written for: the DBA. Idempotent — safe to re-apply.

BEGIN;

CREATE SCHEMA IF NOT EXISTS qcm;

CREATE TABLE IF NOT EXISTS qcm.audit (
    id             BIGSERIAL PRIMARY KEY,
    ts             TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    request_id     TEXT,                                 -- matches the X-Request-Id header
    actor_user_id  BIGINT,                               -- FK-free on purpose; a deleted user keeps their trail
    actor_username TEXT,                                 -- denormalized for forensic readability
    actor_role     TEXT        CHECK (actor_role IS NULL OR actor_role IN ('viewer','admin','superadmin')),
    action         TEXT        NOT NULL,                 -- e.g. "auth.login_success", "rbac.access_denied"
    target_kind    TEXT,                                 -- e.g. "report", "user"
    target_hash    TEXT,                                 -- opaque; filters_hash for an export, user_id for a role change
    outcome        TEXT        NOT NULL
                   CHECK (outcome IN ('ok','failure','denied')),
    client_ip      INET,
    metadata       JSONB       NOT NULL DEFAULT '{}'::jsonb
);

-- Query patterns we expect:
--   WHERE ts BETWEEN a AND b           -- date-range exports
--   WHERE action = 'export.started'    -- specific action lookup
--   WHERE actor_username = 'x'         -- "who did X"
CREATE INDEX IF NOT EXISTS audit_ts_idx           ON qcm.audit (ts);
CREATE INDEX IF NOT EXISTS audit_action_ts_idx    ON qcm.audit (action, ts);
CREATE INDEX IF NOT EXISTS audit_actor_ts_idx     ON qcm.audit (actor_username, ts);

-- Defense-in-depth: nothing updates or deletes audit rows outside the (future)
-- purge job. Deny UPDATE/DELETE from the dashboard's writer role once we add a
-- dedicated qcm_writer. For now this is just documentation.

COMMIT;


-- ────────────────────────────────────────────────────────────────────────────
-- Common query recipes
--
-- Who exported something in the last 30 days:
--   SELECT ts, actor_username, action, target_kind, target_hash
--   FROM qcm.audit
--   WHERE action LIKE 'export.%' AND ts >= NOW() - INTERVAL '30 days'
--   ORDER BY ts DESC;
--
-- Failed login attempts per day, last week:
--   SELECT date_trunc('day', ts) AS day, COUNT(*)
--   FROM qcm.audit
--   WHERE action = 'auth.login_failure' AND ts >= NOW() - INTERVAL '7 days'
--   GROUP BY 1 ORDER BY 1;
--
-- RBAC denials by endpoint, last 24 hours:
--   SELECT metadata->>'path' AS path, COUNT(*)
--   FROM qcm.audit
--   WHERE action = 'rbac.access_denied' AND ts >= NOW() - INTERVAL '24 hours'
--   GROUP BY 1 ORDER BY 2 DESC;
