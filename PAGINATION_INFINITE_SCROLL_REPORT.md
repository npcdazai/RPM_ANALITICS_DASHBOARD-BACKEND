# Server-side pagination + infinite scrolling — report

Date: 25-Nov-2026 · Backend: `QuickMoney_Backend_CMS_Revamp` · Frontend: `QuickMoney_Frontend_CMS_Revamp`

## 1. Approach

**One contract for every record-list table** (`app/services/_paging.py`):

| Request | Meaning |
|---|---|
| `page` | 1-based page (default 1) |
| `page_size` | 10 / 25 / 50 / 100 (default 25; other values snap up, max 100) |
| `limit` / `offset` | alternative addressing (`limit` = page size; `offset` must be a multiple of it) |
| `sort`, `dir` | a column the table whitelists; `asc` / `desc` |
| `q` | free-text search over the table's searchable columns (≤ 80 chars, `%` `_` `\` literal) |
| `format=csv` | (intel tables) stream every matching row as CSV instead of one page |

Response: `{rows, total, page, page_size, pages, offset, limit, has_next, has_previous, sort, dir, q}`.
For database-paged tables `total` and `pages` are `null` (not counted, see §8); lists computed in
Python still report them.

**Database-level paging.** The table's SELECT is wrapped as
`… WHERE <search> ORDER BY <sort> <dir> NULLS LAST, <unique tiebreak> LIMIT page_size + 1 OFFSET …`;
the extra row is dropped and only sets `has_next` (no `COUNT(*) OVER ()` since 2026-11-30, §8). The unique tiebreak
makes the order total, so consecutive pages can neither repeat nor skip a row. Sort keys map to SQL
expressions through a whitelist and are never interpolated from the request.

**Frontend: both features coexist** (`src/hooks/usePagedInfinite.js` on React Query `useInfiniteQuery`):

- **Window model:**
  - The table shows a window of consecutive pages starting at `startPage`.
  - Scrolling near the bottom of the table body appends `startPage+1, +2, …`.
  - Prev / Next / a page number / First / Last start a new window at that page, and the table scrolls to its top.
  - The "current page" is the last page loaded, so Next after scrolling to page 3 goes to page 4.
- **Resets:** a change to the filters, search (debounced 300 ms), sort or page size returns to page 1.
- **Request safety:** React Query keeps one request per key and aborts superseded requests (AbortSignal → axios). The hook also never starts a second next-page fetch while one is running, and rows are de-duplicated by key as a safety net.
- **First render:** the page response embeds page 1 of each intel table, so the first render makes no extra request.

## 2. Tables updated

### Record lists — now paged on the server, with infinite scroll

| Page | Table | Before | Now | Paging level |
|---|---|---|---|---|
| Intel › Repeated customer | Repaid customers | Python, **latest 300** | all customers (4,051 in 31 days) | **SQL** (DISTINCT ON + lateral) |
| Intel › Lead explorer | Journeys | keyset Prev/Next only (20) | pages, page size, sort on 16 columns | **SQL** |
| Intel › NPA | NPA accounts — detail | Python, **latest 500** | all NPA accounts | server, computed list* |
| Intel › Collection allocation | Allocation history | Python, **latest 1000** (by loan no.) | all rows, same default order | server, computed list* |
| Intel › Collection allocation | Upload log | `LIMIT 30` | all rows | **SQL** |
| Intel › Revenue & expenses | Manual expenses | unbounded | paged | **SQL** |
| Intel › WhatsApp campaigns | Every campaign | unbounded | paged (period total row kept) | **SQL** |
| Campaign Analysis | Campaigns | unbounded, full list in `/summary` | paged, searchable, sortable | **SQL** (LeadOps DB) |
| Admin › Users | Users | full list | paged, searchable, sortable | **SQL** |
| Admin › Audit log | Audit log | offset, no total, Newer/Older | full contract with total | **SQL** |

\* NPA status, DPD, recovery split and allocation credit are computed in Python from the loan-book
ledger; that is the portal's logic. Rewriting it in SQL only to page it would risk changing those numbers.
These two tables therefore page the **computed list on the server**, cached per filter set
(`intel_tables.cached_rows`). The browser still receives one page at a time; the paging is not done in
the database.

### Aggregate tables — unchanged (deliberately)

Per day, per lender, per channel, per bucket and per metric tables (the Target page, period comparisons,
funnel, collections ageing, channel and lender splits, and the rest). Their rows are the result of
aggregation, totals and ratios are computed over all of them, and the row count is bounded by design
(≤ 31 days, a handful of lenders, …). Splitting them into pages would mean paging a result, not records.
Exceptions that grow with time are listed in §8.

## 3. APIs

| Method & path | Change |
|---|---|
| `GET /api/intel/{page}/table/{table_id}` | **new**, generic paged endpoint for the 7 intel record lists (registry `app/services/intel_tables.py`). It takes the page's own filters, validated by the page router's `PAGE_EXTRAS` (unknown params → 422), requires the page's permission (`dash.<page>`), and supports `format=csv` |
| `GET /api/intel/{repeat,leads,npa,alloc,economics,campaigns}` | record-list sections now carry `paging{id,total,page,page_size,pages,has_next,has_previous,sort,dir,q,sortable,searchable,page_sizes}` and page 1 rows. Lead explorer: the legacy `after=` cursor request still works unchanged |
| `GET /api/campaign/list` | **new**, paged campaign list (same filters as `/summary`) |
| `GET /api/campaign/summary` | new `campaigns=false` to omit the full list (the page uses it); default unchanged |
| `GET /api/admin/users/page` | **new**, paged users (`/admin/users` unchanged) |
| `GET /api/admin/audit/page` | **new**, paged audit with total (`/admin/audit` unchanged) |
| `POST /api/intel/export/{page}` (Excel) | paged tables are exported in full, fetched 100 rows per statement |

### Example

```
GET /api/intel/repeat/table/repaid_customers?from=2026-10-25&to=2026-11-24&page=2&page_size=25&sort=repaid_amount&dir=desc&q=fintree
```
```json
{
  "filters": {"d0": "2026-10-25", "d1": "2026-11-24", "basis": "cohort", "dim": "channel", "dim_label": "Channel"},
  "rows": [
    {"_id": "<journey id>", "customer_id": "CUST…", "loan_number": "LN…", "lender": "FINTREE FINANCE PRIVATE LIMITED",
     "disbursed_at": "2026-10-18 22:47", "repaid_at": "2026-11-24 17:51", "repaid_amount": 5230.0,
     "repeated": "No", "new_loan_at": null, "new_amount": null, "new_lender": null, "days": null}
  ],
  "total": 3120, "page": 2, "page_size": 25, "pages": 125, "offset": 25, "limit": 25,
  "has_next": true, "has_previous": true, "sort": "repaid_amount", "dir": "desc", "q": "fintree"
}
```
Errors: `422` for a bad `page`, `page_size`, `offset`, `sort` or `dir`, or an unknown filter; `403` without the page permission; `404` for an unknown table.

## 4. Files

**Backend: new**
- `app/services/_paging.py`
- `app/services/intel_tables.py`
- `app/routers/intel_tables.py`
- `tests/test_paging.py`

**Backend: modified**
- `app/main.py`
- `app/services/_sql/intel.py` (`paged_table`)
- `intel_repeat.py`, `intel_leads.py`, `intel_npa.py`, `intel_alloc.py`, `intel_economics.py`, `intel_campaigns.py`
- `export_jobs.py`
- `services/campaign.py`, `repositories/campaign.py`, `routers/campaign.py`
- `repositories/audit.py`, `repositories/groups.py`, `routers/admin_permissions.py`
- `tests/test_intel_campaigns.py`, `tests/test_intel_book.py`

**Frontend: new**
- `src/hooks/usePagedInfinite.js`
- `src/lib/pagedModel.js` (+ `.test.js`), `src/lib/pageWindow.js`
- `src/components/table/PaginationBar.jsx`, `InfiniteScroll.jsx`, `PagedDataTable.jsx`
- `src/features/intel/components/PagedSectionTable.jsx`

**Frontend: modified**
- `src/features/intel/pages/IntelPage.jsx`
- `src/features/intel/components/SectionTable.jsx` (exports `Cell`)
- `src/features/intel/components/PageBar.jsx`
- `src/features/analytics/api.js`, `src/features/analytics/pages/CampaignPage.jsx`
- `src/features/admin/api.js`, `AuditPage.jsx`, `UsersPage.jsx`

No business logic or calculation changed. Every default order reproduces the previous order, and only the caps were removed.

## 5. UI

- **Kept:** each table keeps its card, title, CSV button, note, total row, cell formatting and colouring (same `Cell`), and its click-to-filter rows.
- **Added:**
  - sortable headers with arrows
  - a debounced search box (except on the Lead explorer, which keeps its page-level search because it also drives the KPI)
  - a scrollable body (70 vh) with a sticky header
  - skeleton rows while a page loads, and "Loading more…" or "All N rows loaded" at the bottom
  - a footer with "Showing a–b of N · Page x of y", rows per page, and First / Prev / 1 … x … last / Next / Last
  - empty, no-match and error-with-Retry states
- **CSV:** downloads every matching row from the server, with the same filters, search and sort.
- **Lead explorer:** its Prev/Next bar was removed (paging now lives in the table). This also fixes two reported bugs: a stale cursor survived filter changes, and "Export CSV" was never wired up.

## 6. Performance (live DB)

| Table | Page response | One page from the table endpoint |
|---|---|---|
| Repaid customers | 2.8 s (whole page) | **0.43 s** |
| Lead explorer | 0.78 s | **0.48 s** |
| NPA accounts | 5.7 s | 3.0 s first time (ledger), then served from cache |
| Campaign list | n/a | 1.2 s |
| Admin users / audit | n/a | 0.28 s / 0.18 s |

- **Smaller payloads:** `/campaign/summary` no longer ships 1,047 campaign rows to the browser, and the repeat page embeds 25 rows instead of 300.
- **One statement per page:** ~~rows and total come together (`COUNT(*) OVER ()`)~~ superseded by §8: no count at all, `LIMIT n+1` for `has_next`. No N+1: phones for the Lead explorer are fetched once per page.
- **No extra request on first render:** page 1 for the repeat and campaigns tables is cut from the list the page already computes, in the same order as the SQL path (verified equal).
- **Indexes:** the existing ones on `journey_facts` cover the default sorts; no new index was justified by the measurements.

## 7. Tests

| Suite | Result |
|---|---|
| Backend unit (`pytest tests`) | **183 passed**, 87 skipped (local-DB suites), 0 failed. New: 23 in `test_paging.py` covering parsing/validation (10 sizes/offsets, 7 rejections), envelope flags, whitelisted ORDER BY with tiebreak, LIKE escaping, the computed-list pager (nulls last, stable ties, coverage, search) and chunked export iteration. Plus campaign and allocation/NPA fixtures |
| Live HTTP, every paged endpoint through the real app (read-only, write guard) | **105/108**; details below |
| Frontend model + React Query `InfiniteQueryObserver` scenarios | **11/11**; details below |
| Lint / production build | clean for all changed files / succeeds |

**Live HTTP: what passed.** Across 7 tables, each check passed:
- page 1 from the endpoint equals the embedded page 1
- every page walked: no duplicates, count equals total (4,051 repaid customers; 35,504 journeys, walked for 6,100)
- 4 × 25 rows equal the first 100 at size 100
- offset/limit equals the page
- past the end returns empty with the same total
- sorting is ordered across page boundaries (asc and desc)
- search narrows results; no match returns 0
- CSV has the right row count
- validation and permission errors (422 / 403 / 404)

The campaign list, users and audit endpoints also passed, as did the legacy list endpoints (unchanged).

**Live HTTP: the 3 failures.**
- Allocation history and Every campaign have **no data** in this database (0 allocations, 0 rows in `analytics.campaign_funnel`), so those pages show their existing empty state. Both tables are covered by fixture tests instead.
- Campaign list page 1 ≠ the old list's order. This was a real bug (the tiebreak within a date) and is **fixed**. All 1,047 rows now match except one pair, which has identical date, entity and name in the source data and was in arbitrary order before.

**Frontend scenarios (11/11):**
- initial load, then scroll appending pages until the end (103 rows, 5 requests, no gaps or duplicates)
- jump to page 3, then scroll
- scroll to page 3, then Next goes to page 4
- page-size and sort changes reload page 1
- search narrows and pages within the matches
- two concurrent next-page calls send one request

The 11 scenarios ran under plain Node with a minimal `describe/it/expect` shim, because vitest is unreliable here (§8).

## 8. Remaining issues

- **vitest is unreliable here:**
  - Earlier today all 9 existing test files passed when run one at a time.
  - Since about 13:36, every run fails before executing any test with `Cannot read properties of undefined (reading 'config')`. That includes untouched files, and holds with a separate cache dir.
  - A `npm run dev` started at that time is the only change I found. I didn't stop it.
  - Node is v26.11.1 and vitest 5.0.5.
- **NPA and Allocation history** are paged server-side from a computed, cached list, not in SQL (see §2).
- **Aggregate tables that grow with time** were left unpaged (they are results, not records):
  - Fees daily (all history)
  - Daily funnel (≤ 400 days)
  - Campaigns "by send date" (uncapped range)
  - NPA daily grain (all history)
- **Offset paging** costs O(offset) on very deep pages. The Lead explorer at 35k journeys is ~0.5 s per page today. Keyset paging per sort column would be the next step if it grows a lot.
- **Lead explorer search** stays page-level, because it also drives the "Matching journeys" KPI. The table has no second search box.

## 8. Update 2026-11-30: database-paged tables no longer count rows

**Why.** `COUNT(*) OVER ()` made every page request (scroll, sort, search, next page) materialise and
sort the whole filtered set just to report "of N". Pagination now only needs to know whether a next
page exists.

**Contract change.**
- `paged_query` fetches `page_size + 1` rows; `has_next` = the extra row exists. `total` and `pages`
  are `null`. Past the end returns `[]` with `has_next: false` (no second COUNT).
- `paged_rows` (lists computed in Python: NPA, allocation history, embedded page 1 of repeat/campaigns)
  keeps `total`/`pages`: the length is free there.
- Paged statements run with `max_parallel_workers_per_gather = 0` (`run_query(serial=True)`, `SET LOCAL`).
  Without the window count the planner preferred a parallel full scan of `analytics.journey_facts`
  (1.2 GB, read from disk) over the cached bitmap scan: Lead explorer page went 0.80 s → **5.19 s**
  before this; 0.31 s with it.
- `paged_query(..., ctes=...)` puts CTEs at the top level. A `WITH` inside the wrapped `(…) x` subquery
  stops Postgres flattening it, so an index matching the ORDER BY could never be used.
- Lead explorer: the **"Matching journeys" KPI stays exact**, computed once per page payload by
  `intel_leads.matching_count` (plain `COUNT(*)`, 66 ms for a month); table paging never counts. The
  legacy `after=` cursor request is unchanged.
- Migration `017_journey_facts_leads_order_index.sql` (**written, not applied**) adds
  `(signup_at DESC NULLS LAST, journey_id DESC)` so the Lead explorer's default order can stop after
  `page_size + 1` rows instead of sorting the date window.

**Measured on production (read-only EXPLAIN ANALYZE, warm, November 2026 filter).**

| Request | Before | After (017 not applied) |
|---|---|---|
| Lead explorer page payload (page 1 + KPI) | 804 ms | 378 ms (312 + 66) |
| Lead explorer scroll / sort (page 3, by AF date) | 816 ms | 315 ms |
| Admin audit page 1 | 0.3 ms | 0.2 ms |

**UI.** When `total` is null the footer shows "Showing a–b · Page x" with First / Prev / Next (no page
numbers, no Last); the table bottom says "End of list"; the section header shows the loaded count with
"+" while more pages exist; CSV is enabled whenever rows are shown; Audit and Users headers omit the
count. Tables whose endpoint still reports a total look exactly as before.
