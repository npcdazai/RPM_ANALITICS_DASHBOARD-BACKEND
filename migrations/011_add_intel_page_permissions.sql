-- 011_add_intel_page_permissions.sql
--
-- STATUS: WRITTEN, NOT APPLIED. Rollback: 011_add_intel_page_permissions.rollback.sql
-- Depends on: 003 (qcm.permissions / qcm.groups / qcm.group_permissions).
--
-- Page permissions for the Lending Intelligence pages ported from the Manish
-- MIS portal (INTEL_PORT_PLAN.md, Phase 1), plus write permissions for the
-- pages that edit configuration. Every /api/intel/<key> route requires
-- `dash.<key>` (see app/main.py); writes additionally require the matching
-- `dash.<thing>.edit` key.
--
-- `overview` keeps using `dash.executive_overview` (migration 006).
--
-- Grants:
--   * Operations: everything (same rule as migration 003).
--   * Finance: money, collections and records pages (read).
--   * Business Sales: business, sources and journey pages (read).
--   * Risk And Underwriting: journey, collections and records pages (read).
--   * Write permissions and `dash.leads.pii` (unmasked phone / name on the
--     lead explorer) are granted to NO group here: superadmins grant them in
--     the Permissions matrix to the people who edit configuration.
--
-- Safe to re-run: all inserts are idempotent.

BEGIN;

INSERT INTO qcm.permissions (key, label, category, sort_order) VALUES
    -- Business
    ('dash.target',       'Target vs Actual',          'Intel · Business',           301),
    ('dash.daily',        'Daily · DoD / WoW',         'Intel · Business',           302),
    ('dash.monthly',      'Monthly · MoM',             'Intel · Business',           303),
    ('dash.quarterly',    'Quarterly · QoQ',           'Intel · Business',           304),
    ('dash.yearly',       'Yearly · YoY',              'Intel · Business',           305),
    -- Sources & lenders
    ('dash.campaigns',    'WhatsApp campaigns',        'Intel · Sources & lenders',  311),
    ('dash.channels',     'Channel performance',       'Intel · Sources & lenders',  312),
    ('dash.lender',       'Lender',                    'Intel · Sources & lenders',  313),
    ('dash.matrix',       'Channel × lender',          'Intel · Sources & lenders',  314),
    ('dash.limits',       'Lender limits',             'Intel · Sources & lenders',  315),
    -- Journey
    ('dash.dayfunnel',    'Daily funnel',              'Intel · Journey',            321),
    ('dash.funnel_tat',   'Funnel & turnaround',       'Intel · Journey',            322),
    ('dash.af',           'AF & attribution',          'Intel · Journey',            323),
    ('dash.segments',     'Customer segments',         'Intel · Journey',            324),
    ('dash.repeat',       'Repeated customer',         'Intel · Journey',            325),
    -- Collections
    ('dash.collections',  'Servicing & collections',   'Intel · Collections',        331),
    ('dash.npa',          'NPA',                       'Intel · Collections',        332),
    ('dash.alloc',        'Collection allocation',     'Intel · Collections',        333),
    -- Money
    ('dash.economics',    'Revenue & expenses',        'Intel · Money',              341),
    ('dash.forecast',     'Forecast & planning',       'Intel · Money',              342),
    -- Records
    ('dash.leads',        'Lead explorer',             'Intel · Records',            351),
    ('dash.standards',    'Standards',                 'Intel · Records',            352),
    ('dash.api',          'API monitoring',            'Intel · Records',            353),
    ('dash.rules',        'Commercial rules',          'Intel · Records',            354),
    -- Sensitive / write
    ('dash.leads.pii',       'Lead explorer: unmasked phone & name', 'Intel · Write', 361),
    ('dash.rules.edit',      'Edit commercial rules',                'Intel · Write', 362),
    ('dash.targets.edit',    'Edit / upload targets',                'Intel · Write', 363),
    ('dash.alloc.edit',      'Upload collection allocations',        'Intel · Write', 364),
    ('dash.expenses.edit',   'Add / delete expenses',                'Intel · Write', 365),
    ('dash.limits.edit',     'Edit lender limits',                   'Intel · Write', 366),
    ('dash.standards.edit',  'Edit standards',                       'Intel · Write', 367)
ON CONFLICT (key) DO UPDATE SET
    label      = EXCLUDED.label,
    category   = EXCLUDED.category,
    sort_order = EXCLUDED.sort_order;

-- NOTE: the funnel page uses `dash.funnel_tat`, not `dash.funnel`, because
-- `dash.funnel` already gates the older /api/funnel page (migration 003).

-- Operations: every read page. Write keys and PII are left to the matrix.
INSERT INTO qcm.group_permissions (group_id, permission_key, granted_by)
SELECT g.id, p.key, 'migration-011'
FROM qcm.groups g, qcm.permissions p
WHERE g.name = 'Operations'
  AND p.category LIKE 'Intel · %'
  AND p.category <> 'Intel · Write'
ON CONFLICT DO NOTHING;

INSERT INTO qcm.group_permissions (group_id, permission_key, granted_by)
SELECT g.id, p.key, 'migration-011'
FROM qcm.groups g, qcm.permissions p
WHERE g.name = 'Finance'
  AND p.key IN ('dash.target', 'dash.daily', 'dash.monthly', 'dash.quarterly', 'dash.yearly',
                'dash.limits', 'dash.af', 'dash.collections', 'dash.npa', 'dash.alloc',
                'dash.economics', 'dash.forecast', 'dash.rules', 'dash.standards')
ON CONFLICT DO NOTHING;

INSERT INTO qcm.group_permissions (group_id, permission_key, granted_by)
SELECT g.id, p.key, 'migration-011'
FROM qcm.groups g, qcm.permissions p
WHERE g.name = 'Business Sales'
  AND p.key IN ('dash.target', 'dash.daily', 'dash.monthly', 'dash.quarterly', 'dash.yearly',
                'dash.campaigns', 'dash.channels', 'dash.lender', 'dash.matrix',
                'dash.dayfunnel', 'dash.funnel_tat', 'dash.af', 'dash.segments', 'dash.repeat',
                'dash.forecast')
ON CONFLICT DO NOTHING;

INSERT INTO qcm.group_permissions (group_id, permission_key, granted_by)
SELECT g.id, p.key, 'migration-011'
FROM qcm.groups g, qcm.permissions p
WHERE g.name = 'Risk And Underwriting'
  AND p.key IN ('dash.lender', 'dash.matrix', 'dash.dayfunnel', 'dash.funnel_tat',
                'dash.segments', 'dash.repeat', 'dash.collections', 'dash.npa', 'dash.alloc',
                'dash.leads', 'dash.api', 'dash.standards')
ON CONFLICT DO NOTHING;

COMMIT;
