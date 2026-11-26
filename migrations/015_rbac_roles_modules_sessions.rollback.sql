-- Rollback for 015_rbac_roles_modules_sessions.sql
--
-- Restores the pre-015 shape: one group per user, no sessions table, no
-- modules, no activity log. app_users.group_id is re-derived from each
-- user's lowest-id role. The users.* / roles.* / permissions.* / audit.view
-- permission rows and the Admin group are deleted.
--
-- WARNING: users invited after 015 who never set a password have
-- password_hash NULL. They are deleted here, because the pre-015 column is
-- NOT NULL. Redeploy the pre-015 backend AFTER running this file.

BEGIN;

UPDATE qcm.app_users u
SET    group_id = r.role_id
FROM  (SELECT user_id, MIN(role_id) AS role_id
       FROM qcm.user_roles ur
       JOIN qcm.groups g ON g.id = ur.role_id
       WHERE lower(g.name) <> 'admin'
       GROUP BY user_id) r
WHERE  r.user_id = u.id;

DROP TABLE IF EXISTS qcm.activity_logs;
DROP TABLE IF EXISTS qcm.tokens;
DROP TABLE IF EXISTS qcm.user_modules;
DROP TABLE IF EXISTS qcm.user_roles;

DELETE FROM qcm.permissions
WHERE key LIKE 'users.%' OR key LIKE 'roles.%' OR key LIKE 'permissions.%' OR key = 'audit.view';
UPDATE qcm.app_users SET group_id = NULL
WHERE group_id IN (SELECT id FROM qcm.groups WHERE lower(name) = 'admin');
DELETE FROM qcm.groups WHERE lower(name) = 'admin' AND created_by = 'migration-015';
DROP INDEX IF EXISTS qcm.groups_name_lower;

ALTER TABLE qcm.permissions DROP COLUMN IF EXISTS created_at;
ALTER TABLE qcm.permissions DROP COLUMN IF EXISTS description;
ALTER TABLE qcm.permissions DROP CONSTRAINT IF EXISTS permissions_id_key;
ALTER TABLE qcm.permissions DROP COLUMN IF EXISTS id;

DELETE FROM qcm.app_users WHERE password_hash IS NULL;
ALTER TABLE qcm.app_users ALTER COLUMN password_hash SET NOT NULL;
DROP INDEX IF EXISTS qcm.app_users_email_lower;
ALTER TABLE qcm.app_users DROP COLUMN IF EXISTS password_set;
ALTER TABLE qcm.app_users DROP COLUMN IF EXISTS name;
ALTER TABLE qcm.app_users DROP COLUMN IF EXISTS email;

COMMIT;
