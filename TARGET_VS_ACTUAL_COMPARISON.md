# Target vs Actual Performance — Reference vs Target Comparison

Reference (source of truth): `Mis_portal_manish` · Target: `QuickMoney_Backend_CMS_Revamp`
Date: 25-Nov-2026

Companion documents: `TARGET_VS_ACTUAL_IMPLEMENTATION_REPORT.md` (what was changed) and
`TARGET_VS_ACTUAL_TEST_REPORT.md` (how equivalence was proven).

---

## 1. Reference implementation (Mis_portal_manish)

### 1.1 Execution flow

```
static/intel.html  page 'target'  (PAGES[1], pageBar 'target', bindOps)
   │  GET  api/intel/target?month=YYYY-MM&from&to&basis&view&channel&lf
   ▼
app.py:906  api_intel(page)  →  _intel_page (app.py:684)
   │  _intel_filters (app.py:673): d0/d1 (IST today), basis, dim/dim_label (view=family → campaign_family), channel, lf
   │  cache key = (page, filters, data built_at)   — data rebuilt every 15 min (INTEL_REFRESH = 900)
   ▼
intel/metrics.py:1575  page_target (wrapper)  →  metrics.py:1263 _base_target
   │  frame(): intel/data.py JOURNEY_SQL on the QM replica → pandas frame (one row per journey_workflow)
   │  _filter(): global slicers channel (on f["dim"]) and lf ('none' = lender IS NULL)
   │  rules.current()["targets"][month]  (intel_rules table in the portal's local DB)
   │  ops.daily_targets(): intel_daily_targets (local DB) — uploaded day values override monthly ÷ days
   ▼
JSON {month, has_target, target_inputs, plan, kpis[8], sections[5], needs[]}
   ▼
intel.html renders KPI tiles, tables (status pills met/short/running/upcoming), the cumulative line chart
```

Writes (all in `app.py`, no authentication in the portal):

| Action | Endpoint | Code |
|---|---|---|
| Save target (Target ₹, ATS, AF→disb %, Signup→AF %, Collection ₹) | `GET` then `POST /api/intel/rules` with the whole rules document | intel.html:322-331, rules.py:121-126 |
| Download day-wise format | `GET /intel/targets/template?month=` | app.py:774, ops.py:314 |
| Upload day-wise targets (CSV / XLSX) | `POST /intel/targets/upload` (multipart `file`, `who`) | app.py:782, ops.py:326 |
| Clear month's uploads | `POST /intel/targets/clear?month=` | app.py:793, ops.py:353 |

### 1.2 Database objects

| Object | Use |
|---|---|
| QM replica: `journey_workflows`, `kyc_profiles`, `lending_loans`, AF payments, lender applications… (JOURNEY_SQL) | actuals; timestamps converted `AT TIME ZONE 'Asia/Kolkata'` |
| local `intel_rules` | `targets[YYYY-MM] = {disb_amount, ats, af_to_disb_pct, signup_to_af_pct, coll_amount?}` |
| local `intel_daily_targets (day, metric, value, uploaded_by, uploaded_at)` PK (day, metric) | day-wise overrides; metrics `signups, af, disb_count, disb_amount, coll_amount` |
| local `intel_upload_log` | one row per upload |

### 1.3 Business logic (metrics.py:1252-1393, 1575-1616)

**Target chain** (`target_plan`): `disb_count = disb_amount ÷ ATS`; `daily_disb = disb_count ÷ days_in_month`;
`daily_af = daily_disb ÷ (AF→disb %/100)`; `daily_signups = daily_af ÷ (signup→AF %/100)`;
`daily_disb_amount = disb_amount ÷ days_in_month`.

**Actuals**: event-date counts per IST day: signups by `signup_at`, AF payments by `af_at`,
disbursals by `disbursed_at` where `disbursed` (= `disbursed_at` present AND `loan_status IN ('active','closed')`),
Disb ₹ = Σ `principal_amount`.

**Day status**: future → `upcoming`; today → `running`; past → `met` if Disb ₹ ≥ day target ₹ else `short`.

**Rates**: `_r(n, d) = round(100·n/d, 2)`, `None` when `d` is 0.

| Output | Formula |
|---|---|
| MTD (A) | Σ over non-upcoming days (incl. today's partial) |
| full days | completed days (today excluded) |
| vs pace to date | Σ full-day ₹ ÷ (daily target ₹ × #full days) |
| Needed per remaining day | max(0, target ₹ − Σ full-day ₹) ÷ remaining days incl. today |
| ≈ loans/day | needed ₹ ÷ (MTD ATS or target ATS) |
| Projected month end | Σ full ₹ + run-rate × (days in month − #full) |
| Ratios "last 3 days" | same-day events over the 3 complete days before today (may reach previous month); `gap_pp = actual − target`, `ach` blanked |
| Daily AF needed | needed loans/day ÷ (3-day AF→disb % or target %) |
| By lender | disbursals in [month start, min(today, month end)], AF per lender in the same window; NULL lender dropped; + Overall |
| By channel / family | same window, grouped by `f["dim"]`, NULL dropped, sorted by ₹ desc |
| Chart | cumulative target vs actual in ₹ lakh — built **before** the day-wise override (keeps the monthly split) |

**Day-wise wrapper**: if any day of the month has an upload, the daily table's targets become the uploaded
value where present, else monthly ÷ days. It recomputes per-day ach %, cumulative target/ach and met/short,
and adds a `src` column ("uploaded" / "monthly ÷ days") plus a note sentence.
`needs`: "Monthly target" when no target; "Monthly collection target" when a target exists without `coll_amount`.

**Serialisation**: `_clean` rounds row floats to 2 dp. KPI values are **not** rounded, and neither are the
override values the wrapper writes after `_clean`.

---

## 2. Target implementation (QuickMoney_Backend_CMS_Revamp) — as found

The module already existed as a direct port:

| Layer | File |
|---|---|
| Routes | `app/routers/intel_period.py` — `GET /api/intel/target`, `GET /target/template`, `POST /target/upload`, `POST /target/clear`, `PUT /target/inputs` (+ the shared `POST /api/intel/rules`) |
| Request handling | `app/routers/_intel_common.py` — `resolve_filters`, `key_of`, `require_ready`, `envelope` |
| Service | `app/services/intel_target.py` — `target_plan`, `monthly_from_rules`, `daily_targets`, `page`, `template_csv`, `upload`, `clear` |
| SQL helpers | `app/services/_sql/intel.py` — `filters_sql`, `in_range`, `r`, `kpi`, `table`, `chart`, `clean` |
| Repository | `app/repositories/intel_targets.py` — `qcm.intel_daily_targets`, `qcm.intel_upload_log` |
| Rules | `app/services/_intel_rules.py` — `targets` validation identical to rules.py:121-126; `update()` merges by month |
| Data | `analytics.journey_facts` (rollup of the same journey definition; `timestamptz`, session TZ Asia/Kolkata) |
| Permissions | `dash.target` (view), `dash.targets.edit` (template/upload/clear/inputs) — migration 011 |
| Frontend | `QuickMoney_Frontend_CMS_Revamp/src/features/intel/components/PageBar.jsx` (`TargetBar`, `DayTargetUpload`) |

---

## 3. API-by-API comparison

| Reference | Target | Method | Status |
|---|---|---|---|
| `/api/intel/target` | `/api/intel/target` | GET | Equivalent business output; response wrapped in envelope (`filters`, `meta`, `needs`) |
| `/intel/targets/template?month=` | `/api/intel/target/template?month=` | GET | Equivalent (same CSV bytes: BOM, CRLF, header, `round(v,2)`, filename `QM_daily_targets_<Mon><YYYY>.csv`). Default month: **was server-local date → fixed to IST** |
| `/intel/targets/upload` | `/api/intel/target/upload` | POST multipart | Equivalent result `{days, values, bad_dates, from, to}`. Header-only file message **fixed** |
| `/intel/targets/clear?month=` | `/api/intel/target/clear?month=` | POST | Equivalent; returns superset `{ok, month, deleted}` |
| `POST /api/intel/rules` (whole document, from "Save target") | `PUT /api/intel/target/inputs` (month inputs only) | PUT | **Was different** — see D1. Fixed |

No new endpoint was added.

### Request parameters (GET /target)

| Parameter | Reference | Target |
|---|---|---|
| `month` | `YYYY-MM` (first 7 chars), default IST current month | same; invalid → 422 |
| `from`/`to` | accepted, not used by this page | accepted (also `date_from`/`date_to`), not used; range > 400 days → 422 (shared validator) |
| `basis` | accepted, not used | same |
| `view=family` | switches the slicer dimension and last table to Campaign family | same |
| `channel` | value of the dimension | same; unknown value → 422 |
| `lf` / `lender` | full lender name or `none` | same (short names canonicalised); unknown → 422 |
| anything else | ignored | 422 `unknown parameter(s)` |

---

## 4. Response JSON comparison

| Element | Reference | Target (as found) | Now (after pass 2) |
|---|---|---|---|
| Top level | page dict | page dict + `filters` + `meta{built_at, data_until, loan_book_at, source, rules_version}` + `needs` always present | unchanged — additive envelope the React page needs (freshness line, filters echo) |
| `columns` entries | `[key, label, fmt]` | `{"key","label","fmt"}` | **`[key, label, fmt]`** (React table and Excel export read both) |
| KPI objects | `{label, value, fmt, note}` | + `pending: false` | **`{label, value, fmt, note}`** |
| Chart section | no `note` | `note: ""` | **no `note`** |
| KPI values | unrounded floats | rounded to 2 dp | **unrounded** |
| Day-wise override values (`t_*`, `t_cum_amt`) | unrounded (written after `_clean`) | rounded to 2 dp | **unrounded — override applied after cleaning, as in the portal** |
| Every key, row, section title, note, status, ordering | — | identical | identical (strict JSON comparison, test report §1) |

---

## 5. Database & business-logic differences

| # | Area | Reference | Target (as found) | Impact | Action |
|---|---|---|---|---|---|
| D1 | Save target payload | the form posts all 4 inputs; a blank one becomes `0` (JS `+''`), so the save is refused ("targets must be positive") | frontend omits blank fields → backend saved a **partial** target (e.g. no ATS) → next `GET /target` raised `KeyError` → **HTTP 500** | broken page | **Fixed** (blank → 0, same refusal) |
| D2 | `_counts` SQL | n/a (pandas) | `WITH x AS (SELECT * …)` referenced 3× → Postgres materialises the whole filtered `journey_facts` (682k rows) per call | 1.8–4.5 s per call | **Fixed** — three index-backed range scans, identical rows |
| D3 | Cache freshness of "today" | cache keyed on data build time (≤ 15 min) | key = filters (server-local dates) + rules version; refreshed only on DB change | stale running-day / full-day split across IST midnight on a quiet DB | **Fixed** — IST date in the cache key |
| D4 | Template default month | `datetime.now(IST)` | `date.today()` (server-local) | wrong month 00:00–05:30 IST on the 1st on a UTC server | **Fixed** |
| D5 | Header-only upload file | "no valid dates found" | "first column must be 'date'…" | message only | **Fixed** |
| D6 | "today" | data build time (≤ 15 min old) | request time (IST) | only within 15 min of midnight | kept (documented, same as every target intel page) |
| D7 | "as of" in title | data build time | `analytics.rollup_watermarks.last_success_at` (journey_facts refresh) | same meaning | kept |
| D8 | Actuals source | live replica read every 15 min | `analytics.journey_facts` rollup | equal for equal source records; lags by the rollup's age (see test report §4) | not a module defect — documented |
| D9 | Upload date parsing | `pd.to_datetime(dayfirst=False)` (pandas 3: format inferred from the first value) | ISO + `%m/%d/%Y`, `%d %b %Y`, `%d-%b-%Y`, `%Y/%m/%d` | identical for the downloaded format (ISO) and Excel date cells; may differ for unusual free-text dates | kept, documented |
| D10 | Upload metadata | `who` from form field | authenticated username; 2 MB limit; audit row | auth preserved | kept |
| D11 | Access control | none | `dash.target` / `dash.targets.edit` (+ viewer role) | target is stricter | kept (must be preserved) |
| D12 | Float rounding of daily ATS | pandas float sum then `round` | exact numeric sum then `round` | ±₹0.01 only when the true value ends in exactly ½ paisa | not a defect |

### Reference behaviours reproduced as-is (not changed — business owner decision)

* **Collection-only month target → HTTP 500 in both.** The Collections page can save `targets[month] = {coll_amount}`
  without the four disbursal inputs. `page_target` then raises `KeyError` in the reference and in the target.
  Fixing it would introduce a rule the reference does not have (e.g. "treat as no target").
* **Overdue loans drop out of historical disbursal counts in both.** `disbursed` requires
  `loan_status IN ('active','closed')`, so a loan that later turns `overdue` stops counting on the day it was
  disbursed. Example: 102 October loans did exactly that between 24-Nov 18:03 and 25-Nov 11:23 (test report §4).
  Past months' achievement % therefore falls as loans become overdue. This is the reference's definition.

---

## 6. Missing functionality

None. Every reference function of this screen exists in the target: KPIs, the overall table, the chart, the daily
table with day-wise override, lender and channel/family tables, needs, target save, template, upload and clear.
The defects listed as D1–D5 were incorrect behaviour, not missing features; all five are fixed.

## 7. Frontend mapping (QuickMoney_Frontend_CMS_Revamp) vs intel.html

| Reference behaviour | React (as found) | Status |
|---|---|---|
| `fmt()` rules (inr / pct 1 dp / pp sign / int / auto per row) | `lib/intelFormat.js` identical | OK |
| Table colouring: ach ≥100 green, ≥90 amber, else red; pp gap sign; status pills | `SectionTable.jsx` identical | OK |
| Click a "by channel / family" row → filter the dashboard to it (`link`) | `IntelPage` passed `onChannelClick`, the table reads `onLink` → **rows not clickable** (every intel page) | **Fixed** |
| Row tooltips show the active filters | passed `activeFiltersText`, table reads `activeFilters` → filter line missing | **Fixed** |
| Status line "Live data to … (refreshed N min ago)" | data time only, no age → a stale rollup was invisible | **Fixed** (age shown, amber after 60 min) |
| Template file `QM_daily_targets_<Mon><YYYY>.csv` | saved as `QM_targets_template_<month>.csv` | **Fixed** |
| Save target posts all inputs (blank = 0) | omits blanks | handled server-side (D1) |
| Month picker, inputs prefilled from saved target, upload / clear, KPI tiles, needs panel, cumulative line chart | present | OK |

## 8. Data freshness — the cause of every live difference

`analytics.journey_facts` is kept current by `app/workers/rollup.py`. Its change detection does see
loan-status, KYC, lender and disbursement changes. But on 24-Nov 18:35 the incremental pass **failed with a
statement timeout** and nothing has refreshed since. The facts SELECT for 9,129 changed journeys took 303 s:
the planner builds the frame for all ~686k journeys (including the AF aggregate over all 523k KYC rows) and
applies the "changed" filter last. Fixed in `_sql/journeys.py` (`prefilter`), see the implementation report.

ClickHouse / DuckDB: not needed. The differences were not engine-bound. The page reads 4 aggregates
(≈1 s total after D2), and the data gap was a failing refresh job, which a second engine would not fix
(it would need the same refresh). Adding one would mean a third copy of the journey definition to keep
identical to the portal.
