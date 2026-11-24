-- Rollback of 011_add_intel_page_permissions.sql. Grants cascade on delete.
BEGIN;
DELETE FROM qcm.permissions WHERE key IN (
    'dash.target', 'dash.daily', 'dash.monthly', 'dash.quarterly', 'dash.yearly',
    'dash.campaigns', 'dash.channels', 'dash.lender', 'dash.matrix', 'dash.limits',
    'dash.dayfunnel', 'dash.funnel_tat', 'dash.af', 'dash.segments', 'dash.repeat',
    'dash.collections', 'dash.npa', 'dash.alloc', 'dash.economics', 'dash.forecast',
    'dash.leads', 'dash.standards', 'dash.api', 'dash.rules',
    'dash.leads.pii', 'dash.rules.edit', 'dash.targets.edit', 'dash.alloc.edit',
    'dash.expenses.edit', 'dash.limits.edit', 'dash.standards.edit');
COMMIT;
