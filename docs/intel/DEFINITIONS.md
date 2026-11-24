# Lending Intelligence: definitions and known differences

This document covers the port of the Manish MIS portal's 25 Lending Intelligence pages into this backend. It is the reference for:
- every definition the port chose deliberately;
- every place where the backend differs from the portal on purpose.

The plan is [`../../../INTEL_PORT_PLAN.md`](../../../INTEL_PORT_PLAN.md). The portal's own specification is `Mis_portal_manish/docs/LENDING_INTELLIGENCE_LOGIC.md`.

A difference may be whitelisted in `scripts/intel_parity/live_whitelist.json` only if this document gives the reason for it.

## 1. Time zone (Phase −1)

**Decision: `ts AT TIME ZONE 'Asia/Kolkata'`.**

Source timestamps are `timestamptz`. The backend used to convert them with `ts AT TIME ZONE 'UTC' AT TIME ZONE 'Asia/Kolkata'`. On a `timestamptz` column, that expression yields the UTC wall clock re-labelled as IST. As a result, `::date` bucketed every event by its **UTC** day, and anything between 00:00 and 05:30 IST landed on the previous day.

The portal already used the correct form (`data.py`: `created_at at time zone 'Asia/Kolkata'`). Both now agree.

- **Changed in:** `app/services/_sql/journeys.py`, `app/repositories/executive_overview.py` and `app/repositories/disbursements.py`.
- **Also changed in the frozen SQL in `tests/legacy/*_head.py`**, so the Executive Overview parity test still proves that the rewrite is equivalent.
- **Effect:**
  - Reported day totals move between adjacent days, by about 2–3 % of events according to the assessment.
  - `analytics.journey_facts` and `analytics.daily_metrics` must be **fully backfilled** after deploying, because the stored timestamps carry the old shift.
  - On 2026-11-24, production `lending_loan_disbursements.disbursed_at` had no rows between 00:00 and 05:30 IST, so disbursal day totals do not move. Signup and AF totals do.
- **Sign-off:** the business owner must accept the change before it ships (plan: risks table).

## 2. `disbursed_at`

**Decision: `COALESCE(kyc_profiles.lender_last_sync_at, lending_loan_disbursements.disbursed_at)`, counted only when a completed disbursement row exists.** This is the portal's definition (`data.py:56`).

The disbursement row's own timestamp is kept as `journey_facts.disbursed_txn_at`, so the business can switch definitions without another migration.

Read-only comparison on production (2026-11-24) covered 10,762 disbursed loans (status active or closed):

| Measure | Value |
|---|---|
| No `lender_last_sync_at` | 2 |
| IST day differs between the two definitions | **3,835 (36 %)** |
| Median `lender_last_sync_at − disbursed_at` | +5.1 h |

The name `lender_last_sync_at` suggests a "last synced" time that can move later as the lender syncs again. That would make the portal's disbursal day drift. This needs a business decision. Until it is taken, the backend follows the portal so that parity holds.

## 3. Lender names and the lender slicer

- The portal matches lenders by **full legal name, exactly**, both in `enrich()` and in the `lf` slicer.
- The backend's older pages use short tokens (`fintree`) with a substring match.
- Intel pages accept either:
  - a full name;
  - `none` (no lender assigned yet);
  - a short alias, which `app/services/_intel_rules.py::canonical_lender` maps to the full name (`LENDER_ALIASES`).
- Rule rows written with short names (the migration 007 seed) are canonicalised on read.
- **Blank lender:** the portal keeps `''` as its own lender (`COALESCE` without `NULLIF`), while the backend frame treats it as missing. Production has **no** blank or padded lender names (checked read-only on 2026-11-24), so the two agree on real data. The parity harness turns the fixture's deliberate `''` lenders into NULL (`tests/db/fixtures.py::load_parity_extras`).

## 4. Rules: one store, two shapes

`qcm.intel_rules` is the single store, and the latest row wins. Its document shape is the portal's (`rules.py` DEFAULTS).

- The flatter migration-007 seed (`pf_rate`, `gst` as a fraction, `partner_af_share`) is converted on read by `_upgrade()`.
- The Executive Overview keeps its flat-rate commission formula (`loan × (pf_rate − client share) ÷ (1 + GST)`).
- The intel pages use the portal's per-loan formula (`(processing_fee − principal × client share) ÷ (1 + GST)`, from `enrich()`).

Moving the Executive Overview onto the per-loan formula is a product decision. It is not part of this port.

## 5. Malformed dates in step data

The portal casts `personal_details.step_data->>'date_of_birth'` straight to `date` once it matches `^\d{4}-\d{2}-\d{2}`. One impossible date such as `2026-02-30` therefore makes the portal's whole journey query fail.

The backend uses `analytics.try_date()` (migration 013), which turns such a value into NULL. The parity fixtures avoid impossible dates for that reason.

## 6. Precomputed vs request-time

| Value | Where it is computed |
|---|---|
| Journey columns and per-row flags | Rollup worker → `analytics.journey_facts` |
| Cross-journey flags (`first_disb_at`, `loan_seq`, `repeat_*`, `restarted`) | Worker, recomputed for every journey of each affected customer |
| `campaign_family` | Worker, from `analytics.campaign_touches` (phones hashed with a pepper) |
| Loan book and payment waterfall | Worker → `analytics.loan_book`, `analytics.loan_payments`: a full rebuild on every pass (about 18k loans) |
| DPD, NPA, recoveries after NPA | Request time (`loan_book_cte`), because they depend on "now" and on the `npa_days` rule |
| Money columns (partner share, QM commission) | Request time (`enriched_cte`), because they depend on the rules |

The plan says the loan-book waterfall is computed "in Python in the worker". It is written as one set-based SQL statement in the worker instead. The result is the same and it involves no per-loan round trips.

## 7. Page-specific notes

**How these were measured:**
- **Harness:** the offline harness, `python -m scripts.intel_parity.run --port <local> --rebuild`.
- **Method:** it runs the real portal code and the backend services on the same disposable fixture database.
- **Date:** results from the combined run on 2026-11-24.

| Page | Cases | Notes |
|---|---|---|
| overview | 36/36 | "Near expiry (day 25–30)" counts lead age from "now". The portal uses its data build time and the backend uses query time, so a lead crossing day 25 between the two can differ by 1. That happened once in a fork run. |
| channels | 36/36 | Includes the campaign-family view with real families, which checks `campaign_family` end to end. |
| lender | 66/66 | |
| matrix | 36/36 | |
| af | 36/36 | Same "now" note as overview. |
| repeat | 18/18 | Needs repeat customers in the data (`tests/db/fixtures_0repeat.py`). Without any, the portal's own repeat page raises an error. |
| segments | 108/108 | Returns bands only, never raw DOB or pincode. |
| funnel | 10/18 | Every number, row and title matches. The 8 differing cases differ only in the order of equal-count items in hover lists: the portal's tie order is the row order of an unsorted query, so it cannot be reproduced. The backend breaks ties by label. |
| dayfunnel | 36/36 | |
| daily, monthly, quarterly, yearly | 11/11, 8/8, 6/6, 5/5 | |
| target | 9/9 | The "as of" time in the title shows the `journey_facts` refresh time. |
| forecast | 7/7 | Depends on "today". In a long run where the two sides execute minutes apart it can drift. Re-run on its own if needed. |
| campaigns | 48/48 | Reads only `analytics.campaign_*`. Shows the import time as `data_until`. |
| collections | 54/54 | |
| npa | 48/54 | One detail row differs. For a loan with no lender, the portal shows `Nan` (a float NaN passed to `lender_name`), while the backend shows "No lender". This is a portal display bug and it was not copied. |
| alloc | 36/36 | If the same loan appears twice in one upload, the portal leaves two open rows; the backend applies the rows in order. |
| limits | 2/2 | `PUT /limits` replaces the whole list, as the portal form does. |
| economics | 18/18 | |
| leads | 72/72 | Page 1 matches. Paging is keyset (`next_after` cursor) instead of offset. Phone search is exact only, because analytics stores only a phone hash. The CSV export adds a masked `phone` column. |
| standards | 18/18 | |
| api | 4/4 | Capped at a 31-day range. Uses bound parameters, where the portal interpolated the dates into SQL. |
| rules, meta | not compared | These mirror portal endpoints (`app.py:727-755`), not page functions. |

**Nullable flags.** `analytics.journey_facts` flags (`lender_rejected`, `disbursed`, …) are nullable, as defined in migration 009. For example, `lender_rejected` is NULL when `lender_decision` is NULL. Intel SQL must write negations as `COALESCE(flag, FALSE)` or `flag IS NOT TRUE`; a plain `NOT flag` silently drops those rows. The portal treats such rows as False.
