# Target vs Actual Performance — Test Report

Date: 25-Nov-2026 · Reference: `Mis_portal_manish` (pandas 3.1.1) · Target: `QuickMoney_Backend_CMS_Revamp` (Python 3.14)

Five layers of evidence:

1. a controlled-fixture differential test (both real implementations, identical data)
2. a live-data comparison with a journey-level explanation of every difference
3. HTTP tests of every endpoint through the real FastAPI app
4. the project's unit-test suite
5. a query benchmark

Nothing was written to any database: the live runs used read-only sessions, and the HTTP run replaced every
write function with a guard that fails the run.

## 1. Controlled-fixture differential test — business equivalence

**Method.** 4,000 deterministic journeys (20-Sep → 5-Dec-2026). They include edge cases: events at exactly
00:00:00 and 23:59:59.999 IST, disbursed rows with NULL principal, `disbursed_at` set on non-disbursed loans,
NULL lender and NULL campaign family. Rules hold four monthly targets (one with `coll_amount`). Uploads cover
full days, a partial day (amount only), a collection-only day, a future day and a December day.

* **Reference:** the real `intel.metrics.PAGES["target"]` (wrapper + base page + `ops.daily_targets`). Only
  `frame()` (→ fixture) and `ops.q` (→ fixture uploads) were replaced.
* **Target:** the real `app.services.intel_target.page`. Its SQL ran unchanged in the project Postgres
  (read-only, `timezone=Asia/Kolkata`), with `analytics.journey_facts` replaced by the same fixture rows via
  `jsonb_to_recordset` (a bound parameter). This tests the SQL date bucketing, slicers, `NULL` handling and grouping.
* "now" pinned to the same instant on both sides. The complete JSON was compared field by field.

**Normalisations applied before comparing** (conventions, comparison §4): column spec list → dict, KPI `pending`
dropped, chart `note: ""` dropped. Numbers within 0.0051 are counted separately as "rounding-only".

| Scenario | month | now (IST) | slicers / uploads | Result |
|---|---|---|---|---|
| nov_mid_noupload | 2026-11 | 25 Nov 15:30 | – / none | MATCH |
| nov_mid_upload | 2026-11 | 25 Nov 15:30 | – / all | MATCH |
| nov_default_month | (none) | 25 Nov 15:30 | – / all | MATCH |
| oct_past | 2026-10 | 25 Nov 15:30 | – / all | MATCH |
| dec_future | 2026-12 | 25 Nov 15:30 | – / all | MATCH |
| dec_running_upload | 2026-12 | 3 Dec 11:00 | – / all | MATCH |
| nov_first_day (no full day) | 2026-11 | 1 Nov 09:00 | – / all | MATCH |
| nov_second_day (midnight) | 2026-11 | 2 Nov 00:00 | – / all | MATCH |
| nov_last_day | 2026-11 | 30 Nov 22:00 | – / all | MATCH |
| nov_after_month | 2026-11 | 1 Dec 00:10 | – / all | MATCH |
| nov_channel_meta | 2026-11 | 25 Nov 15:30 | channel=Meta / all | MATCH* |
| nov_family_view | 2026-11 | 25 Nov 15:30 | view=family / none | MATCH |
| nov_family_filter | 2026-11 | 25 Nov 15:30 | family=fam_b / all | MATCH* |
| nov_lender_fintree | 2026-11 | 25 Nov 15:30 | lf=Fintree / all | MATCH |
| nov_lender_none | 2026-11 | 25 Nov 15:30 | lf=none / none | MATCH |
| nov_channel_and_lender | 2026-11 | 25 Nov 15:30 | Organic + Ruloans / all | MATCH |
| sep_no_target | 2026-09 | 25 Nov 15:30 | – / all | MATCH (has_target=false, needs) |
| feb27_empty_month (0 events, 28 days) | 2027-02 | 10 Feb 12:00 | – / none | MATCH |

**Totals: 0 business-value differences.** All KPIs (total target, total actual, achievement %, pace %, needed per
day, projection, MTD counts, ATS) match. So do all overall-table rows (target, actual, ach %, gap pp, need) and
every daily row (signups, AF, disbursals, ₹, targets, ach %, cumulative, cumulative ach %, status, src). The
lender-wise and channel/family-wise tables, the chart, section titles, notes and `needs` also match.

\* Three daily `ats` cells differ by ₹0.01. Exact-decimal check: the true values are 6,833.315, 5,680.675 and
8,061.755, each exactly half a paisa. pandas' float sum lands at …3150000000005 or …674999999999, which decides
the rounding direction. The target sums the numeric column exactly. This is float noise, not a logic difference.

1,687 values differ only in the 3rd decimal (≤ 0.005). All are KPI `value`s and day-wise override targets
(`t_amt`, `t_cum_amt`, `t_disb`, `t_af`, `t_signups`), which the reference emits unrounded and the target
rounds to 2 dp.

## 2. Live-data comparison

**Method.** The reference ran on its own live frame: `intel.data` JOURNEY_SQL on the QM replica, built
25-Nov 11:23 IST, 686,084 journeys. The target ran on `analytics.journey_facts`, which was last refreshed
24-Nov 18:17 IST (`synced_upto` 18:02). Both used identical rules and uploads taken from the target DB.
Production has a target only for 2026-10, so the same synthetic November target and 20 upload values were
added in memory to both runs. "now" was pinned to 24-Nov 00:30 IST.

| Scope | Signups ref / tgt | AF ref / tgt | Disbursals ref / tgt | Disb ₹ ref / tgt |
|---|---|---|---|---|
| Oct 2026, every day | 370,731 / 370,731 | 63,167 / 63,167 | 4,864 / 4,960 | 2,56,25,000 / 2,61,07,000 |
| Nov 1–22, every day | identical | identical | identical | identical |
| Nov 23 | 3,734 / 3,734 | 1,004 / 1,004 | 133 / 115 | — |
| Nov 24 (running day) | 6,924 / 4,986 | 1,158 / 794 | 123 / 9 | — |

**Every difference was traced journey by journey** (all 18,113 / 17,960 loan-bearing journeys, all 211,670
November journeys). All of them come from records that changed after the `journey_facts` snapshot:

| Difference | Journeys | Cause (facts snapshot → live) |
|---|---|---|
| Oct: counted only by target | 102 | `loan_status` `active` → `overdue`; the shared rule `status IN ('active','closed')` now excludes them in the reference |
| Oct: counted only by reference | 6 | `overdue` → `closed` (repaid), so they count again |
| Nov 23: counted only by reference | 18 | `ready_for_disbursement` → disbursed |
| Nov 24 | all | facts synced only to 24-Nov 18:02; the reference read the full day |
| Lender = Fintree signups, Nov 1–23 (115,062 / 115,021) | 41 | lender assigned after the snapshot (facts: NULL) |

Facts `refreshed_at` for every differing journey: 24-Nov 18:03–18:17. **No difference is attributable to the
module's logic or SQL.** Re-running after the rollup refreshes will converge.

> **Note for operations:** at test time `journey_facts` was ~17 hours old, yet `rollups.ready('journey_facts')`
> returned `True`, so the API serves the stale snapshot without warning. Check that the rollup worker is running.

## 3. HTTP / API tests — 40 / 40 passed

Real `app.main.app` via `TestClient`, live DB read-only. Only `require_auth` was overridden to inject a
principal. `run_write`/`run_write_tx` were replaced by a failing guard and `audit.write` by a no-op.
`rollups.ready` was forced true because of the stale watermark above.

| # | Request | Expected | Result |
|---|---|---|---|
| 1 | GET /target, no token | 401 | PASS |
| 2 | GET /target without `dash.target` | 403 | PASS |
| 3–6 | template / clear / upload / inputs without `dash.targets.edit` | 403 | PASS |
| 7 | GET /target month=2026-13 | 422 | PASS |
| 8 | GET /target unknown param | 422 | PASS |
| 9–10 | unknown channel / lender | 422 | PASS |
| 11–19 | GET /target month=2026-10 | 200; envelope + `month, has_target, target_inputs, plan, kpis, sections`; 8 KPIs, 5 sections in reference order; 31 complete days; KPI = Σ daily ₹ = overall actual; ach % = actual ÷ target; lender rows sum to Overall; `meta.built_at` | PASS |
| 20 | GET /target month=2026-09 (no target) | 200, `has_target=false`, need "Monthly target" | PASS |
| 21 | GET /target lf=none | 200 | PASS |
| 22 | GET /target view=family | 200, last table "MTD disbursals by Campaign family" | PASS |
| 23–26 | GET /target/template month=2026-10 | 200 text/csv, BOM, header `date,signups,af,disb_count,disb_amount,coll_amount`, 31 rows, filename `QM_daily_targets_Oct2026.csv`, disb_amount = monthly ÷ 31 | PASS |
| 27 | template month=bad | 400 | PASS |
| 28 | upload without `date` column | 400 "first column must be 'date'" | PASS |
| 29 | upload header only | 400 "no valid dates found" | PASS |
| 30 | upload only bad dates | 400 "no valid dates found" | PASS |
| 31 | upload non-numeric value | 400 "Could not read the file" | PASS |
| 32 | upload > 2 MB | 413 | PASS |
| 33 | upload without file | 422 | PASS |
| 34 | clear without month | 422 | PASS |
| 35 | clear month=2026-99 | 400 | PASS |
| 36 | inputs with a blank field | 400 "targets must be positive" (portal behaviour) | PASS |
| 37 | inputs negative | 400 | PASS |
| 38 | inputs bad month | 400 | PASS |
| 39 | no DB write attempted | — | PASS |

Successful writes (upload / clear / save on real tables) were deliberately not executed against the shared
database. Their logic is covered by unit tests with repository fakes.

## 4. Unit tests (regression) — 157 passed, 87 skipped, 0 failed

`venv\Scripts\python -m pytest tests -q` — the whole suite. The 87 skips are `tests/db/`, which run only against
a local disposable Postgres (`QM_TEST_PG_PORT`). New tests in `tests/test_intel_period.py`:

| Test | Covers |
|---|---|
| `test_upload_header_only_is_no_valid_dates_like_the_portal` | D5 |
| `test_counts_sql_uses_one_range_scan_per_event_column` | D2: no materialised CTE, 3 scans, `af_paid` / `disbursed` predicates, bound slicers |
| `test_page_target_monthly_split` | KPIs, pace 165 %, need ₹19,071.43 / day over 28 days, statuses met/short/running/upcoming, 3-day ratio incl. previous month, gap pp, needs |
| `test_page_target_uploaded_day_overrides_daily_table_not_chart` | override, `src`, cumulative target, status recompute, chart keeps the monthly split |
| `test_page_without_target_asks_for_one` | no-target response |
| `test_target_inputs_payload_matches_portal_save` | D1 with the real `validate()` |
| `test_target_month_default_is_ist` | D4 |

## 5. Calculation spot-check (unit fixture, by hand)

Target ₹6,00,000, ATS ₹5,000, AF→disb 40 %, signup→AF 25 %, November (30 days), today = 3 Nov:
count 120 → 4/day → AF 10/day → signups 40/day; ₹20,000/day. Actuals 1 Nov ₹50,000 (met), 2 Nov ₹16,000
(short), 3 Nov ₹6,000 (running). Pace = 66,000 ÷ 40,000 = 165 %. Needed = (6,00,000 − 66,000) ÷ 28 = ₹19,071.43.
3-day AF→disb = 14 ÷ 40 = 35 % → gap −5 pp. The service returns exactly these values.

## 6. Pass 2 — identical JSON, rollup fix, frontend

**Strict differential (no normalisation, tolerance 1e-9)**, re-run on the same 18 fixture scenarios after the
response-shape change. Keys, column specs, KPI objects, chart objects, rows and values are identical in all 18,
with two exceptions:
* 3 daily `ats` cells at an exact half-paisa (§1). This cannot happen on live data, where principal amounts are
  whole rupees;
* 2 KPI values differing in the last float bit (≤ 1e-9; summation order).

**Rollup worker (cause of every live difference, §2).** `python -m app.workers.rollup status` showed:
`journey_facts` last success 24-Nov 18:17, then `QueryCanceled: statement timeout`. Read-only measurements on
the live DB with the journey_facts SELECT the worker runs:

| Changed journeys | As deployed | With `prefilter` |
|---|---|---|
| 9,237 (today's backlog) | **timeout at 590 s** (same failure as the worker) | **25.2 s** |
| 235 | **timeout at 590 s** (cost does not depend on the set size) | 13.6 s |

Correctness: 4,493 journeys **unchanged** since the last successful refresh (3,000 random + 1,500 with loans)
were rebuilt with the new SQL and compared with the rows the old code stored. All **56 inserted columns are
identical** (timestamps compared as instants). The old plan can't finish in time, so this is the proof
of equivalence.

**Frontend.** `eslint` clean and `vite build` succeeds for the changed files. `npm test` (vitest 5.0.5,
Node v26.11.1) is unreliable here: whole-suite runs fail before any test with "Cannot read properties of
undefined (reading 'config')". Run one file at a time, all 9 files passed (46 tests, including the new
`targetTemplateName` tests) until ~13:36. After that every run failed the same way, untouched files
included. Not caused by these changes; see PAGINATION_INFINITE_SCROLL_REPORT.md §8.

**HTTP re-run** after the shape change: 40 / 40 passed. **Unit tests**: 157 passed, 87 skipped.

## 7. Remaining issues

| Issue | Where | Status |
|---|---|---|
| Month with only a collection target → HTTP 500 | both (reference behaviour) | not changed; needs a business decision |
| Overdue loans leave historical disbursal counts | both (reference definition) | not changed; needs a business decision |
| `journey_facts` stale since 24-Nov 18:17 (incremental pass timed out) | rollup worker | **code fixed** (`prefilter`); the worker must be redeployed and run (`python -m app.workers.rollup once`, then the usual `run` loop). Not run from here: it writes to the shared `analytics` schema |
| Other rollup sources report "not backfilled" | rollup worker | separate from this page (it reads only `journey_facts`) |
| vitest unreliable (Node 26 / vitest 5.0.5) | frontend tooling | pre-existing |
| Free-text upload dates in unusual formats may parse differently | D9 | documented; the downloaded format and Excel dates are identical |

Validation scripts (fixture generator, both runners, comparator, live runners, HTTP test, benchmark) were run
from the session scratchpad and are not part of the repository.
