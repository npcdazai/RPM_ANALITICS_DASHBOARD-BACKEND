# Backend & database performance — audit, changes, measurements

Date: 25-Nov-2026 · FastAPI + psycopg2 (raw SQL, no ORM) + Redis endpoint cache · Postgres primary (shared with QuickMoney)

All numbers below were **measured**: the real app and the real database, read-only. Single-endpoint timings
ran in-process with the endpoint cache off, so each request did its full work: this is the backend share of
Chrome's *Waiting (TTFB)*. Load tests ran over HTTP against two local uvicorn instances (old code vs new
code) with identical settings.

## 1. Architecture as found

| Area | State |
|---|---|
| DB access | `app/core/database.py`: psycopg2 `ThreadedConnectionPool` (read pool, max 8 per worker, read-only sessions, 180 s `statement_timeout`); separate write pool (max 4); bounded wait for a free connection; per-query timing and caller → Prometheus |
| Caching | Redis endpoint cache keyed by DB data generation (`cache.cached_endpoint`), singleflight, `heavy=True` stale-while-revalidate (≤ `CACHE_HEAVY_TTL` 120 s) |
| Auth | JWT, then `auth_cache` (Redis, DB fallback) per request; one validation per request (FastAPI dependency cache) |
| Middleware | TrustedHost → RequestLog → RateLimit (Redis, fails open) → SizeCap → CORS → SecurityHeaders. **No compression** |
| Data | Intel pages read `analytics.journey_facts` (rollup); dashboard pages read operational tables live, unless the `analytics.daily_metrics` rollup is enabled and backfilled |
| Async | Sync endpoints run in the threadpool; the SSE stream (`/api/events`) is async and does its token check in the threadpool. No blocking calls on the event loop found |
| External APIs | None on the request path |

## 2. Where TTFB went (baseline, 56 endpoints the frontend calls)

| Stage | Finding |
|---|---|
| **DB connection acquisition** | **44.3 s in total across the 56 endpoints, 150–2,400 ms per request, with no contention.** Root cause: `minconn=0` makes psycopg2 **close every connection after one query** (`_putconn` keeps one only while fewer than `minconn` are idle), so every query paid a fresh TCP + TLS + Postgres auth handshake. |
| Authentication | 135–340 ms (median 183 ms). Same cause (its DB lookup opened a new connection), plus JWT decode |
| SQL execution | Dominant on the slow endpoints (table below) |
| Serialization | ≤ 1 ms everywhere |
| Response size | 0.1–16 kB raw, 3–4× smaller gzipped; download time negligible on LAN |

Slowest statements (per-query profile):

| Endpoint | Statement | Time | Cause |
|---|---|---|---|
| `/intel/api` | `_calls`, `_baseline` | 4.8 s + 5.0 s | lender-name lookup `SELECT DISTINCT … FROM kyc_profiles` (524k rows, seq scan) re-run inside **each of 3 parallel workers**, ×2 statements. Two near-identical scans of the call log |
| `/intel/api` | Easebuzz signal | 3.5 s | `COALESCE(initiated_at, updated_at)` range → 900 MB seq scan of `billing_payments`. Email and PAN rows each scan `journey_workflows` |
| `/dropoff/summary` | step completion | 13.8 s | all-time aggregate of `journey_workflow_steps` (10.9M rows). The "index-only" scan does **1.3M heap fetches**: stale visibility map, the table needs `VACUUM` |
| `/overview/platform-summary` | — | 7.5 s | `core_users` and `billing_payments` each scanned **4×** (one subquery per platform) |
| `/overview/today` | — | 2.9 s | `billing_assessment_fees` seq-scanned **4×**; users, KYC and disbursements 2–4× each |
| `/intel/{monthly,quarterly,yearly}` | lender split | 2 statements | per-lender rows and the overall row from **two identical scans** |
| `/fees/summary` | lender fees | 4.4 s | non-sargable `COALESCE(...) AT TIME ZONE ...::date` filter; no matching index on `billing_payments` |
| `/overview/monthly`, `/signups`, `/kyc` | monthly series | 1–5.4 s each | **live fallback**: the `daily_metrics` rollup that serves these is not backfilled |
| `/funnel/stages`, `/business/executive-overview` | — | 13.6 s, 8.4 s | full-history funnel / overview scans (already `heavy=True`) |

DB-level observations: `shared_buffers = 128MB` and `work_mem = 4MB` (Postgres defaults) on a database whose
hot tables are 0.4–3 GB, so most plans read from disk (e.g. 345k buffer reads for one statement). `pg_stat_statements` is not installed.

## 3. Changes made

| # | Change | Files | Results |
|---|---|---|---|
| 1 | **Connection reuse.** `_ReusePool`: starts empty (no eager connections; the crash-loop protection `minconn=0` was meant to give is kept) but keeps up to `maxconn` idle connections; closes connections idle > 5 min; a read-only SELECT that hits a dead pooled connection is retried once on a new one (never a timeout or SQL error; never writes). Ceiling unchanged (8 / 4 per worker) | `app/core/database.py`, `tests/test_db_pool.py` (6 tests) | unchanged |
| 2 | `/intel/api`: lender pairs cached in-process for 10 min (2 rows) and joined as an array; period and 7-day baseline from **one** scan with FILTER aggregates; Easebuzz window written as an index-usable OR for ranges ≤ 15 days (original form kept for longer ranges, where it is faster); Email/PAN from one materialized scan | `app/services/intel_api.py` | identical except for live-moving values (A/B: old vs new back-to-back) |
| 3 | `/overview/today`: today/yesterday counts and amounts from one FILTER scan per table instead of 2–4 sibling subqueries | `app/repositories/overview.py` | identical (A/B; the only diff, web "today signups", also differed old-vs-old: live data) |
| 4 | `/overview/platform-summary`: users and repayments by platform from one FILTER scan each instead of 4 | `app/repositories/overview.py` | identical (A/B, 3 ranges) |
| 5 | Period pages: per-lender + overall from **one** `GROUP BY GROUPING SETS ((lender), ())` scan instead of two | `app/services/intel_period.py` | identical (A/B with "now" frozen; per-lender and overall rows compared) |
| 6 | `heavy=True` (stale-while-revalidate, ≤ 120 s old) on measured > 5 s endpoints with slow-changing data: `/dropoff/summary` (all-time), `/credit/summary` (all-time), `/intel/overview`, `/intel/af` (journey_facts, rollup-refreshed). Money-today endpoints (`/fees/summary`) were **not** given this | `app/routers/dropoff.py`, `credit.py`, `intel_core.py` | n/a |
| 7 | **gzip** for responses ≥ 1 kB (Starlette never compresses `text/event-stream`, so SSE is unaffected) | `app/main.py` | unchanged |

No business logic, calculation, response shape, auth or permission was changed. No index was created and no
infrastructure was added.

## 4. Before → after

### Single request (server TTFB, cache off, 56 endpoints; full table in the run log)

| | Before | After |
|---|---|---|
| Connection-pool wait (sum over 56) | **44.3 s** | **0.0 s** |
| Auth (median) | 183 ms | 45 ms |
| Median endpoint speed-up | — | **2.0×** |
| Sum of all 56 | 267.6 s | 185.8 s (1.44×) |
| Payload (sum) | 296 kB raw | 74 kB gzipped on the wire |

Selected endpoints:

| Endpoint | Before | After |
|---|---|---|
| `/intel/api` | 19.1 s | **1.6 s** |
| `/credit/summary` | 6.8 s | 1.3 s |
| `/bre/summary` (14 queries) | 2.9 s | 0.9 s |
| `/overview/platform-summary` (7-day) | 2.3 s | 1.1 s |
| `/overview/today` | 2.3 s | 1.0 s |
| `/intel/target` | 2.0 s | 0.75 s |
| `/disbursements/summary` | 1.9 s | 0.53 s |
| `/intel/meta` | 879 ms | 150 ms |
| `/overview/hourly` | 441 ms | 135 ms |
| `/auth/me` | 250 ms | 54 ms |

**Measurement noise:** single cold SQL timings on this shared, under-buffered database vary up to ±2× run to
run. Endpoints whose SQL I did **not** touch moved either way: `/intel/forecast` 6.5 → 10.9 s, `/utm/mediums` 1.2 → 2.5 s,
`/overview/kpis` 1.5 → 1.8 s. Every SQL change was therefore also verified with **paired, alternated** old/new runs:

| Change | Old | New |
|---|---|---|
| `/intel/api` (7-day, 2 runs) | 10.5 s | 3.0 s (1.5 s warm) |
| Platform summary 7-day / 31-day / today | 5.6 / 10.5 / 0.5 s | 0.9 / 8.2 / 0.4 s |
| Today summary (all / web / app) | 1.9 / 2.9 / 1.1 s | 1.2 / 0.9 / 0.7 s |
| Period lender split, quarter (3 runs) | 6.3–10.8 s | 4.8–5.7 s |
| Period lender split, year (3 runs) | 6.3–8.2 s | 4.5–5.6 s |
| Easebuzz count, today / 7-day | 5.0 / 4.4 s | 0.03 / 0.56 s |

### Concurrency (mixed traffic, 48 requests per level; old and new code on identical local uvicorn, 1 worker, cache off)

| Concurrency | Throughput old → new | p50 | p95 | p99 | Errors |
|---|---|---|---|---|---|
| 1 | 0.74 → 0.84 req/s | 1.7 → 1.1 s | 3.0 → 3.3 s | 3.4 → 4.2 s | 0 / 0 |
| 4 | 1.13 → **2.23** | 3.6 → 1.8 s | 6.1 → 4.8 s | 12.9 → 5.2 s | 0 / 0 |
| 8 | 1.48 → **3.16** | 4.8 → 2.8 s | 9.9 → 6.2 s | 10.4 → 6.9 s | 0 / 0 |
| 16 | 1.17 → **3.08** | 11.5 → 4.1 s | 21.9 → 12.9 s | 31.3 → 12.9 s | 0 / 0 |

Wire size per request: 7.1 → 1.9 kB. Both versions degrade past 8 concurrent requests per worker, which is
the per-worker pool ceiling (`DB_MAX_CONNECTIONS = 8`) plus database I/O. At concurrency 1 the
difference is within noise: those requests are SQL-bound.

## 5. Regression checks

- **Unit tests:** 191 passed, 0 failed, 87 skipped (DB suites need a local disposable Postgres). New: pool lazy start, reuse, idle cap, recycle, dead-connection retry, no retry on timeout or SQL error.
- **Output equality:** old vs new output compared for every changed SQL path (above). All are identical; the only differences were live data moving between runs, shown by re-running the old code against itself.
- **No writes:** benchmarks and comparisons ran in read-only sessions, with write functions replaced by a failing guard. Nothing was written.

## 6. Recommendations (not applied: need your approval or another team's)

**Database: for the QuickMoney DB owners.** The migrations README limits this repo to its own `qcm` and
`analytics` schemas, so these are proposals, not migrations.

```sql
-- 1. Most-scanned table (358k seq scans); today/fee queries filter on paid-at ranges
--    (overview/today scanned it 4x at 400-670 ms each before change #3).
CREATE INDEX CONCURRENTLY idx_baf_paid_at ON public.billing_assessment_fees (processing_fee_paid_at)
  WHERE assessment_fee_confirmed;
-- 2. /fees/summary lender fees (4.4 s, walks idx_payments_day + heap). Needs the matching
--    sargable predicate in repositories/fees.py:
--    COALESCE(payment_time, completed_at) >= ('<d>'::date::timestamp AT TIME ZONE 'Asia/Kolkata')
CREATE INDEX CONCURRENTLY idx_payments_af_paidtime ON public.billing_payments ((COALESCE(payment_time, completed_at)))
  WHERE payment_type = 'assessment_fee' AND status = 'completed';
-- 3. journey_workflows created_at range filters (intel/api rejected signals ~1 s seq scan, rejections, overview)
CREATE INDEX CONCURRENTLY idx_wf_created ON public.journey_workflows (created_at);
-- 4. Visibility map: dropoff's index-only scan does 1.3M heap fetches
VACUUM (ANALYZE) public.journey_workflow_steps;
```

**Operations: largest remaining wins.**

1. **Backfill and enable the daily-metrics rollup** (`python -m app.workers.rollup backfill`, `ANALYTICS_ROLLUPS_ENABLED=1`, keep `rollup run` going). It replaces the live 1 GB scans behind `/overview/monthly` (2.2 s), `/signups`, `/kyc` and the fee series with reads of pre-aggregated rows. Also deploy the `journey_facts` timeout fix from earlier today: the facts rollup has been stalled since 24-Nov 18:17.
2. **Make sure Redis runs in production.** Every endpoint is cached by data generation, and with Redis down every request recomputes, which is what these benchmarks measured. `heavy=True` endpoints only help with Redis.
3. **Postgres memory:** `shared_buffers` 128 MB → ~25% of RAM, and review `work_mem` (4 MB). Most of the remaining SQL time is disk reads. Enable `pg_stat_statements` for ongoing slow-query tracking.
4. **Workers:** keep `workers × DB_MAX_CONNECTIONS` within the ~40-connection budget documented in `database.py`. Throughput per worker flattens at about 8 concurrent requests.
5. **Security, noticed while testing:** the JWT HMAC key is 15 bytes (PyJWT warns below 32). Rotate it to a 32+ byte secret.

## 7. Remaining bottlenecks

- Full-history scans: `/funnel/stages` 10.9 s, `/business/executive-overview` 9.8 s, `/intel/yearly` and `/intel/quarterly` 20–27 s, `/dropoff/summary` 14 s. All are `heavy` (stale-while-revalidate), so with Redis users get cached results while one background refresh runs. Making them cheap needs rollups or indexes (§6).
- Loan-book intel pages (`collections`, `npa`, `alloc`, `limits`, `economics`: 3–6 s) compute the ledger in Python from the whole loan book; this is ported reference logic.
- No OpenTelemetry was added: per-query timings, pool usage and cache hits already go to Prometheus (`/metrics`).
