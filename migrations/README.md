# migrations/

Hand-written, numbered SQL migrations for the dashboard's own writable schema
(`qcm`), which lives in the same QuickMoney Postgres database as the
operational data. The dashboard's read-only queries against QuickMoney's own
tables are NOT touched by anything in here.

## How to run

These are plain `.sql` files — run them with any Postgres client, in numeric
order, against the QuickMoney Postgres host. For example:

```bash
psql "postgres://admin@3.7.198.101/QuickMoney_internal" \
     -f migrations/001_create_app_users.sql
```

(Use whichever Postgres role owns DDL on the database — the service-level
read-only user that the dashboard uses day-to-day won't have `CREATE SCHEMA`
grants, which is the point. `admin` works for now but should give way to a
dedicated `qcm_writer` role once more than one migration lands.)

Each file wraps the schema changes in a single `BEGIN;` / `COMMIT;` so a
mid-migration failure leaves the DB untouched. Seed inserts are commented out;
uncomment and edit before running on a fresh install.

## Why not Alembic

The service already does one thing and does it carefully. Adding Alembic
for what is currently one table and will likely be three or four introduces
a dependency and a workflow for no real benefit. Review these at the SQL level,
apply them manually, record the number in the deploy log.

## Numbering

`NNN_short_name.sql`. Numbers are sequential and never reused, even if a
migration is reverted — write `NNN_revert_…sql` instead. Each file carries a
`-- Depends on:` header so dependencies are explicit.

## Index

| # | Purpose | Status |
|---|---|---|
| 001 | Create `qcm.app_users` — role-based auth | **Shipped 2026-11-05** (schema present; zero rows — env fallback still serves the one admin user) |
| 002 | Create `qcm.audit` — forensic trail for login / RBAC / future admin actions | **Pending** — code writes to this table via the write pool; on missing table the audit service degrades to a structured stderr log and the request still succeeds |
| 003 | Create `qcm.groups` + `qcm.permissions` + `qcm.group_permissions` + `app_users.group_id` — Track 3 permission matrix (6 seed groups × 14 page permissions + default matrix) | **Pending** — code reads this to decide dashboard-page access; on missing tables every authenticated user is treated as "no permissions" and sees an empty sidebar. Run migration 003 before cutover. |
| 004–010 | See each file's header (004 permission cleanup, 005 token version, 006 Executive Overview permission, 007 `qcm.intel_rules`, 008 dashboard indexes, 009 `analytics` schema, 010 rollup change indexes) | See file headers |
| 011 | Lending Intelligence page permissions (`dash.<page>`, `dash.leads.pii`, `dash.*.edit`) + default grants | **Written, not applied.** Intel routes return 403 until applied and granted |
| 012 | Lending Intelligence config tables in `qcm` (day-wise targets, upload log, expenses, collection allocations) | **Written, not applied.** Then run `python -m scripts.import_intel_config --src … --apply` once. From then on `qcm` is authoritative: the portal must stop editing rules or read `qcm` |
| 013 | `analytics.journey_facts` extended columns, `analytics.loan_book`, `analytics.loan_payments`, `analytics.campaign_touches`, `analytics.campaign_daily`, `analytics.try_date()` | **Written, not applied.** Apply after 009/010, deploy the new worker, then FULL backfill (`python -m app.workers.rollup backfill`) |
| 014 | Partial event-date indexes for daily Intel submitted, approved, rejected and screening scans | **Applied 2026-11-24** to the configured backend database. Depends on 013; created concurrently. |
| 021 | Collections MIS: `dash.collections_mis` (+ `.edit`) permissions with default grants, and `qcm.collections_npa_ledger` (NPA already paid entries) | **Written, not applied.** Additive. Until applied the Collections MIS page returns 403 and the ledger is empty |

## Backend behavior before vs after each migration

- Before 001: `app/core/security.py` uses `AUTH_USERNAME` + `AUTH_PASSWORD_HASH`
  from `.env` as a single superadmin. All role gates behave as if that user is
  a superadmin. One log warning fires the first time an auth attempt tries to
  read `qcm.app_users` and the table is missing.
- After 001: the backend reads from `qcm.app_users` first; falls back to env
  only if the table has no row for the submitted username. Once the env user
  is inserted into the table (see the seed block in 001), the fallback is
  unused and the env vars can be removed from `.env` in a later cleanup.
