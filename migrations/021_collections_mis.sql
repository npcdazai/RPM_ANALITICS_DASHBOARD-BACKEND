-- 021_collections_mis.sql
--
-- Rollback: 021_collections_mis.rollback.sql
-- Depends on: 003 (qcm.permissions / qcm.groups / qcm.group_permissions),
--             011 (intel page permissions), 015 (modules).
--
-- Collections MIS page (port of the MIS portal's /quickmoney/collections, QuickMoney only):
--   * page permission  dash.collections_mis       (module: collections)
--   * write permission dash.collections_mis.edit  ("NPA already paid to lenders" entries)
--   * qcm.collections_npa_ledger: append-only history of those entries (latest per month + lender wins).
--
-- Grants: the page goes to every role that already sees Servicing & collections (dash.collections) or NPA
-- (dash.npa); the write permission to roles holding dash.alloc.edit; both to Admin.
--
-- Additive and idempotent: no existing table, row or permission is changed.

BEGIN;

INSERT INTO qcm.permissions (key, label, category, sort_order) VALUES
    ('dash.collections_mis',      'Collections MIS',                          'Intel · Collections', 330),
    ('dash.collections_mis.edit', 'Collections MIS: enter NPA already paid',  'Intel · Write',       365)
ON CONFLICT (key) DO UPDATE SET
    label      = EXCLUDED.label,
    category   = EXCLUDED.category,
    sort_order = EXCLUDED.sort_order;

INSERT INTO qcm.group_permissions (group_id, permission_key, granted_by)
SELECT DISTINCT gp.group_id, 'dash.collections_mis', 'migration-021'
FROM qcm.group_permissions gp
WHERE gp.permission_key IN ('dash.collections', 'dash.npa')
ON CONFLICT DO NOTHING;

INSERT INTO qcm.group_permissions (group_id, permission_key, granted_by)
SELECT DISTINCT gp.group_id, 'dash.collections_mis.edit', 'migration-021'
FROM qcm.group_permissions gp
WHERE gp.permission_key = 'dash.alloc.edit'
ON CONFLICT DO NOTHING;

INSERT INTO qcm.group_permissions (group_id, permission_key, granted_by)
SELECT g.id, p.key, 'migration-021'
FROM qcm.groups g
CROSS JOIN (VALUES ('dash.collections_mis'), ('dash.collections_mis.edit')) AS p(key)
WHERE lower(g.name) = 'admin'
ON CONFLICT DO NOTHING;

CREATE TABLE IF NOT EXISTS qcm.collections_npa_ledger (
    id          bigserial   PRIMARY KEY,
    month       date        NOT NULL,                 -- settlement month (1st of the month)
    entity      text        NOT NULL DEFAULT 'qm',
    lender      text        NOT NULL,                 -- ruloans | fintree
    prev        numeric     NOT NULL DEFAULT 0,       -- value it replaced (for the history view)
    val         numeric     NOT NULL,                 -- NPA already paid to the lender, rupees
    created_by  text,
    created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS collections_npa_ledger_month_idx ON qcm.collections_npa_ledger (month, lender);

COMMIT;
