# Target vs Actual Performance — Implementation Report

Date: 25-Nov-2026 · Reference: `Mis_portal_manish` · Target: `QuickMoney_Backend_CMS_Revamp`
Difference IDs (D1…) refer to `TARGET_VS_ACTUAL_COMPARISON.md` §5.

## 1. Files modified

| File | Change |
|---|---|
| `app/routers/intel_period.py` | D1 save-target payload semantics; D3 IST date in the `/target` cache key; D4 IST default month for template/clear/inputs |
| `app/services/intel_target.py` | D2 `_counts` / `_af_by_lender` SQL; D5 upload header handling (`_read_head_rows`) |
| `tests/test_intel_period.py` | 7 new regression tests |

No file was created in `app/`. No migration, table, index, endpoint or permission was added or removed.
Unrelated modules were not touched. The two pre-existing uncommitted edits in `migrations/` are not part of this work.

### Pass 2 (same day): identical response JSON, data freshness, frontend mapping

| File | Change |
|---|---|
| `app/services/intel_target.py` | `/target` emits the portal's exact shapes: columns `[key, label, fmt]` (`_col`), KPIs `{label, value, fmt, note}` unrounded (`_kpi`), chart without `note`; day-wise override applied **after** row cleaning (portal order), so override targets stay unrounded and met/short uses the cleaned actuals |
| `app/services/_sql/journeys.py` | `journeys_raw_sql(prefilter=…)`: when a workflow filter is given (rollup incremental + backfill batches), the filtered `journey_workflows` rows are selected into a MATERIALIZED CTE first. Default (live pages, `wf_filter="TRUE"`) unchanged. Today's 9,237-journey pass: timeout at 590 s → 25 s; 56/56 columns identical to stored rows on 4,493 unchanged journeys |
| `QuickMoney_Frontend_CMS_Revamp/src/features/intel/pages/IntelPage.jsx` | `SectionTable` props fixed (`onLink`, `activeFilters`): linked rows click-to-filter again, tooltips show filters; status line shows "(refreshed N min ago)", amber after 60 min |
| `QuickMoney_Frontend_CMS_Revamp/src/features/intel/api.js` (+ test) | template saved under the server's name `QM_daily_targets_<Mon><YYYY>.csv` |
| `tests/test_intel_period.py` | asserts the portal column / KPI shapes |

## 2. API endpoints updated

### `PUT /api/intel/target/inputs` (D1)

Before: blank fields were dropped from the patch, so `{"month":"2026-11","disb_amount":40000000}` was **saved**
as a partial target. The next `GET /api/intel/target?month=2026-11` then failed in `target_plan` with
`KeyError: 'ats'` → HTTP 500. The React form sends exactly such payloads whenever a field is left empty.

After: the payload is built like the portal's "Save target" (intel.html:326-327):

```python
t = {k: (0 if payload.get(k) in (None, "") else payload.get(k))
     for k in ("disb_amount", "ats", "af_to_disb_pct", "signup_to_af_pct")}
t["coll_amount"] = (payload.get("coll_amount") or 0)      # 0 → dropped by validation = "no collection target"
```

A blank input is now refused with `400 invalid target: targets must be positive`, as in the reference.
A blank Collection ₹ removes the collection target, as in the reference. Validation itself is unchanged
(`_intel_rules.validate`, identical to rules.py:121-126).

### `GET /api/intel/target` (D3)

The cache key is now `intel_target_{key_of(f)}_{IST date}`. The page's "today" drives the running day, the
full-day split, the remaining days and the 3-day ratio window. Previously, a quiet DB (no generation bump)
could keep serving a value computed before IST midnight. The portal's cache follows its 15-minute data build,
so it rolls over within 15 minutes.

### `GET /target/template`, `POST /target/clear`, `PUT /target/inputs` — default month (D4)

`_month_or_400(None)` now returns the IST month (`now_ist()`), as in app.py:777. It previously used the shared
validator's `date.today()`, which is server-local.

### `POST /api/intel/target/upload` (D5)

`upload()` checks for the `date` column on the **header**, not the first data row. A header-only file now fails
with "no valid dates found", as in the reference. A file without a `date` column still gets
"first column must be 'date' (YYYY-MM-DD) — download the format to see it". `read_table()` keeps its signature.

## 3. Database changes

None (schema, indexes and data are untouched). All validation ran read-only.

## 4. Business-logic changes

None to the formulas. Every target, actual, achievement, pace, variance (gap pp), need, projection, lender and
channel figure was already a faithful port. The differential test proves this on 18 scenarios, with 0
business-value differences (see the test report). D1 restores the reference's input contract; it is not a new rule.

Deliberately **not** changed (reference behaviour; changing it would be a new business rule):

* a month whose target holds only `coll_amount` returns HTTP 500 in both implementations;
* loans that turn `overdue` leave the historical disbursal counts in both implementations.

## 5. Performance improvements

`_counts` (daily signups / AF / disbursals) previously used one CTE `x AS (SELECT * FROM journey_facts WHERE <slicers>)`
referenced three times. Postgres materialises such a CTE, which copied the whole filtered table (682,442 rows)
on every page build. It is now three independent range scans, each matching an existing index from migration 013:

| Branch | Predicate | Index |
|---|---|---|
| signups | `signup_at` range | `journey_facts_signup_idx` |
| AF payments | `af_paid AND af_at` range | `journey_facts_af_idx … WHERE af_paid` |
| disbursals | `disbursed AND disbursed_at` range | `journey_facts_disb_idx … WHERE disbursed` |

`af_paid` is defined as `af_at IS NOT NULL` (`_sql/journeys.py:248`), so adding it changes no row. The same
predicate was added to `_af_by_lender`.

Measured on the live database (Oct 29 – Nov 30 window, best of 3, rows compared old vs new):

| Slicer | Old | New | Same rows |
|---|---|---|---|
| none | 3,676 ms | 907 ms | yes (81) |
| channel = cready / whatsapp | 4,468 ms | 977 ms | yes (81) |
| lender = Fintree | 1,768 ms | 1,039 ms | yes (80) |

The page still runs 4 queries (counts, lender groups, AF per lender, dimension groups) plus the uploads and
watermark lookups. No N+1 pattern; no new index was needed.
