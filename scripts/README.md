# scripts/ — Phase 0 Golden Harness

Captures a byte-stable JSON (or CSV fingerprint) per endpoint and later re-runs the same calls to diff against the baseline. This is the safety net the three-layer refactor runs behind — see [`docs/architecture/three-layer-refactor.md §4`](../../docs/architecture/three-layer-refactor.md#4-phase-0--safety-net-first-no-production-code-touched).

**Nothing in this directory is imported by the running app.** It is a sibling of `app/`, outside the FastAPI package.

---

## Files

| File | Role |
|---|---|
| `golden.py` | CLI (`capture`, `verify`); run with `python -m scripts.golden …` from the backend root. |
| `_harness.py` | Primitives: auth, HTTP, canonical JSON, normalization/structural/CSV comparison, snapshot IO. |
| `_routes.py` | Hand-maintained route table — path + query variants + volatile keys + comparison tier per endpoint. |
| `.golden.local.json.example` | Reserved for future parameterized routes. No required keys today. |
| `snapshots/<tag>/<slug>.json` | Captured output per route-variant. One subdirectory per `--tag`. Committed to the repo. |

---

## The two-run workflow

The POR requires every cached route to be snapshotted **twice**: once with Redis working and once with Redis pointed at a dead port. The two paths serialize `datetime` values differently (`_json_default` → ISO `T`, `serialize_rows` → space-separated), and both shapes must stay stable through the refactor — this is what catches an accidental normalization.

### Prerequisites

- `pip install -r requirements.txt` already done (the harness only needs `requests`, which is already pinned).
- A `.env` with real DB creds so uvicorn can serve data.
- `AUTH_USERNAME` + `AUTH_PASSWORD` available either in the shell env, in `.env`, or passed via `--username` / `--password` on the CLI.
- `scripts/.golden.local.json` is reserved for future parameterized routes; no entries are required today.

### Capture

Run from `QuickMoney_Backend_CMS/`.

```bash
# Terminal 1 — real Redis
uvicorn app.main:app --port 8001
# Terminal 2
export AUTH_USERNAME=... AUTH_PASSWORD=...
python -m scripts.golden capture --tag redis-up
```

```bash
# Terminal 1 — kill the process, restart pointing at a dead port
REDIS_URL=redis://127.0.0.1:1 uvicorn app.main:app --port 8001
# Terminal 2
python -m scripts.golden capture --tag redis-down
```

Commit everything under `scripts/snapshots/`. Those files are the gate for every later PR.

### Verify (before every refactor merge)

Same two-step. Each must exit 0.

```bash
uvicorn app.main:app --port 8001
python -m scripts.golden verify --tag redis-up

REDIS_URL=redis://127.0.0.1:1 uvicorn app.main:app --port 8001
python -m scripts.golden verify --tag redis-down
```

On drift, `verify` prints a unified diff per route to stderr and exits 1. The expected failure mode after a correct refactor is **zero drift**.

---

## Comparison tiers

Set per route in `_routes.py`:

| Tier | What is compared | When to use |
|---|---|---|
| `raw` | Canonical JSON of the response body, exact equality. | Closed historic queries, static reference endpoints. Default. |
| `normalized` | Body with volatile keys (listed in the route entry) and any ISO-date-looking string blurred to `"<X>"`. | Any route whose SQL mentions `CURRENT_DATE`, `now()`, or a column with `datetime.now()` in Python. |
| `structural` | Only the key set and leaf types; values are discarded. | Hourly buckets, today/yesterday snapshots — the shape must not drift, the numbers legitimately do. |
| `csv` | Fingerprint of a streaming CSV: header row + total data-row count + first/last 5 rows. | For any future CSV-stream endpoint. No endpoint uses this today. |

Pick the strictest tier that still passes on a quiet system. Loosening a tier is a judgment call — document the reason in the route-entry comment.

---

## What to do when `verify` fails

1. **Read the unified diff first.** It names the field that drifted.
2. If the drift is **in a value you'd expect to change** (today's count moved because a new row landed), that's not refactor drift — your baseline is stale. Re-capture after confirming the SQL hasn't changed.
3. If the drift is **in shape** (key appeared / disappeared, type changed), stop. Either the response contract changed, or something was reordered through a `dict`-ordering accident. That's a bug in the refactor PR.
4. If a route is **newly 500** or returns `{"detail": "..."}`, the harness surfaces the whole body — look at it, don't guess.

Never fix a `verify` failure by widening the volatile list or dropping the route from `_routes.py` without a code comment pointing at the PR that justified it.

---

## Known limits

- **Live uvicorn only.** The harness does not spawn the server; you start it. This is deliberate — `TestClient` does not exercise the real cache or auth loop.
- **No concurrency.** Routes are hit sequentially so the cache gets a consistent chance to warm. Captures take ~1–3 minutes against a healthy local stack.
- **No fuzzing.** Variants are hand-picked in `_routes.py` to cover each cache-key shape. The point is not coverage of the input space, it is byte-stability of a known fixture.
- **Non-deterministic routes.** A few endpoints have intrinsically volatile data (today's pending disbursal count) — those are either on tier `normalized` with the field in the volatile list, or on tier `structural`. If `verify` keeps flapping on one, demote its tier and record why.

---

## Workflow during the refactor

1. Capture both tags on a clean baseline (today).
2. Commit `snapshots/`.
3. For each refactor PR (per [`three-layer-refactor.md §5`](../../docs/architecture/three-layer-refactor.md#5-backend-plan)):
   - Make the pure code-motion change.
   - Run `verify --tag redis-up` and `verify --tag redis-down`.
   - If both exit 0, the PR is mergeable. If either doesn't, fix the PR — do not re-baseline.
4. After **all** 7 phases land, re-capture once as the new baseline (optional, but useful to future-proof against the next refactor cycle).
