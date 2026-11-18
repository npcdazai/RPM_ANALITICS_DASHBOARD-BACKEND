# Operations runbook

Who does what when something breaks or needs changing in production. One
page on purpose — if a procedure grows a decision tree, split it into its
own doc and link from here.

Companion to [`SCHEMA_MIGRATION_MAP.md`](SCHEMA_MIGRATION_MAP.md) (data
model) and `docs/architecture/*` (design). This doc is for the person on
call at 2 AM, not for the architecture review.

---

## 1. Users and roles

### 1.1 Who can do what

| Role | Can |
|---|---|
| `viewer` | Open the dashboard pages the user's group grants |
| `admin` | Everything a viewer sees + any admin-only endpoint added later |
| `superadmin` | Everything + user/group/permission management, audit log, force-logout |

Role gates *administrative capability*. Group permissions gate *which
dashboard pages the user can open*. The two axes are independent — see
[`docs/architecture/platform-concerns.md §3`](../../docs/architecture/platform-concerns.md#3-role-based-access-control-rbac).

### 1.2 Add a user

Preferred — from the UI:

1. Sign in as a superadmin.
2. Go to **/admin/users** → **Add user**.
3. Fill the form. The password field shows a live checklist of the policy
   rules; the server is the final gate.
4. Pick a group (or leave unassigned — the user will see an empty sidebar
   until a group is set).

SQL fallback (DBA, if the UI is down):

```sql
INSERT INTO qcm.app_users (username, password_hash, role, group_id, created_by)
VALUES ('rushi',
        'pbkdf2_sha256$240000$<salt_hex>$<hash_hex>',  -- see set_password.py
        'viewer',
        (SELECT id FROM qcm.groups WHERE name = 'Finance'),
        'dba');
```

Generate the hash with `python set_password.py` so the plaintext never
appears in shell history.

### 1.3 Change a user's role

- **UI:** /admin/users → inline role dropdown. Takes effect on the user's
  next request. The role lives in the JWT; the backend re-reads
  permissions from the DB per request so group changes propagate instantly
  too.
- **Guard:** the UI and the service layer both refuse to demote the only
  active superadmin — there is deliberately no override. If you need to
  demote the last one, promote another user first.

### 1.4 Disable / enable a user

- **UI:** /admin/users → **Disable** / **Enable** button per row.
- **Effect:** `disabled_at` is stamped. The token validator rejects every
  subsequent request for that user — they are kicked on the next request,
  not one JWT-TTL window later.
- **Guard:** cannot disable yourself; cannot disable the only active
  superadmin.

### 1.5 Reset a password

- **UI:** /admin/users → **Reset** button per row. Opens a modal with the
  policy checklist. On success the user's `token_version` is bumped, which
  invalidates every outstanding session for that user.
- **Policy** lives in [`app/core/password_policy.py`](../app/core/password_policy.py).
  Current rules: 10–128 chars, mixed case, digit, symbol, no username
  substring, not in the common-password blocklist.
- **Policy endpoint:** `GET /api/admin/password-policy` returns the rules
  the UI mirrors.

### 1.6 Force-logout a user (revoke all sessions)

- **UI:** /admin/users → **Logout** button per row.
- **Mechanism:** bumps `qcm.app_users.token_version`. The JWT carries a
  `tv` claim; mismatched `tv` rejects on the next request. Env-fallback
  user has no row and is not affected.
- **When to use it:** account compromise, device loss, departing employee
  before their session cookie expires.

### 1.7 Groups and the permission matrix

- /admin/permissions — rows are groups, columns are dashboard-page
  permissions. Click a cell to toggle; **Save** replaces the group's
  permission set.
- **Add / Rename / Delete** group from the left-hand panel.
- **System groups** are protected (no delete/rename).
- A group with users assigned cannot be deleted — reassign users first.

---

## 2. Rate limits

### 2.1 Defaults

| Target | Limit | Env var |
|---|---|---|
| Any authenticated user (per minute) | 60 req/min | `RATE_LIMIT_PER_USER_PER_MIN` |
| `POST /api/auth/login` (per client IP) | 10 req/min | `RATE_LIMIT_LOGIN_PER_IP_PER_MIN` |
| SSE `/api/events` | Counted at open-time only (one connection, not one per heartbeat) | — |

Implementation: Redis INCR per minute. Fails open if Redis is unavailable
(every request succeeds; a loud log line fires). The alternative — hard
failing every request — would be worse during a cache outage.

### 2.2 Emergency: disable rate limits

Raise the per-user limit to something that will never bite:

```
# in backend/.env
RATE_LIMIT_PER_USER_PER_MIN=100000
RATE_LIMIT_LOGIN_PER_IP_PER_MIN=100000
```

Then restart uvicorn. There is no runtime flag — this is a restart-level
operation on purpose; "disable in prod via ENV" is auditable and reverts
automatically on the next deploy if the env is rolled back.

For a truly dark outage where `uvicorn` cannot be restarted, flush the
rate-limit keys in Redis (keys are `rl:*`):

```
redis-cli --scan --pattern 'rl:*' | xargs redis-cli DEL
```

Cost: one minute of leniency. The minute after, limits resume at the
configured values.

### 2.3 Raising a single user's limit

There is no per-user override today. If one user needs more headroom
(known batch job, migration script), either:
- Raise the global limit for the duration, or
- Issue the batch a dedicated service account and whitelist its IP at
  nginx.

Per-user allowlist is in the Track 1 backlog risk register
([brd.md §10](../../docs/architecture/brd.md)) — add if it becomes a
recurring request.

---

## 3. Audit log

### 3.1 Where it lives

Table: `qcm.audit`. Indexes on `(ts DESC)`, `(action, ts DESC)`,
`(actor_username, ts DESC)`.

Written synchronously by [`app/services/audit.py`](../app/services/audit.py);
degrades to a stderr JSON line on DB failure so the record is at least
recoverable from the log pipeline.

Browse in the UI at **/admin/audit** (superadmin only), or query SQL
directly:

```sql
SELECT ts, actor_username, action, outcome, metadata
FROM qcm.audit
WHERE action LIKE 'admin.user.%'
  AND ts >= NOW() - INTERVAL '7 days'
ORDER BY ts DESC
LIMIT 100;
```

### 3.2 Common queries

**Who did what to user X in the last 30 days:**
```sql
SELECT ts, actor_username, action, outcome, metadata
FROM qcm.audit
WHERE metadata->>'username' = 'rushi'
  AND ts >= NOW() - INTERVAL '30 days'
ORDER BY ts DESC;
```

**Every RBAC denial today:**
```sql
SELECT ts, actor_username, actor_role, metadata->>'path' AS path,
       metadata->>'required_role' AS required
FROM qcm.audit
WHERE action = 'rbac.access_denied'
  AND ts >= date_trunc('day', NOW())
ORDER BY ts DESC;
```

**Login failure rate per hour today:**
```sql
SELECT date_trunc('hour', ts) AS hour, COUNT(*) AS failures
FROM qcm.audit
WHERE action = 'auth.login_failure'
  AND ts >= date_trunc('day', NOW())
GROUP BY 1 ORDER BY 1 DESC;
```

### 3.3 Retention

No purge job today. Table grows ~linearly with request volume on audited
actions (admin + auth + export only, not every request).

Retention policy is a pending business decision — proposed 2 years, see
[brd.md §12.2 #6](../../docs/architecture/brd.md). When it lands, add a
monthly cron that `DELETE FROM qcm.audit WHERE ts < NOW() - INTERVAL '2
years'` inside a transaction.

### 3.4 What does NOT go in audit

- No request bodies.
- No raw query strings.
- No full `Authorization` header.
- PII in metadata is redacted by [`app/core/pii.py`](../app/core/pii.py)
  before persist.

If something leaks, patch the redactor — don't delete the row.

---

## 4. JWT

### 4.1 Rotating the secret

JWT HS256, secret from `JWT_SECRET` in `backend/.env`. Rotation is a
hard event: every outstanding session is invalidated, because tokens
signed with the old key no longer verify.

Steps:
1. Decide a quiet window — every user will be logged out.
2. Change `JWT_SECRET` in `.env` to a fresh 64+ char random string.
3. Restart uvicorn.
4. Confirm `/api/auth/me` on an old token returns 401.
5. Communicate.

There is no key rotation / `kid` support today. Build it when a graceful
rotation becomes a real requirement.

### 4.2 Changing TTL

Default `JWT_EXPIRE_HOURS=1`. Lower = faster role-change propagation,
more re-logins. Higher = slower propagation, fewer re-logins. Policy
decision; do not change without product sign-off.

---

## 5. Migrations

Hand-rolled SQL in [`migrations/`](../migrations/). Numeric prefix, one
transaction per file, idempotent where possible (see the files for
patterns).

### 5.1 Running a new migration

```bash
# Local dev
python scripts/run_one_migration.py migrations/0NN_*.sql

# Prod (DBA)
psql "$DB_URL" -f migrations/0NN_*.sql
```

Each file starts with `BEGIN;` and ends with `COMMIT;` so a mid-migration
failure leaves the DB untouched.

### 5.2 What's applied today

Check against the file list in `migrations/`. There's no tracking table
(see `migrations/README.md` for the rationale — Alembic was weighed and
rejected). The invariant is: every file in `migrations/` has been applied
to every environment.

If you're unsure whether a file has been applied, check the shape it
creates:

| File | Verification |
|---|---|
| 001 | `\d qcm.app_users` shows a `password_hash` column |
| 002 | `\d qcm.audit` returns a row |
| 003 | `SELECT COUNT(*) FROM qcm.permissions;` returns ≥ 14 |
| 004 | `SELECT 1 FROM qcm.permissions WHERE key='dash.applications';` returns 0 rows |
| 005 | `\d qcm.app_users` shows a `token_version` column |

---

## 6. When the dashboard is broken

Quick triage order, fastest-to-slowest:

1. **Can you reach `/healthz`?** No → uvicorn is down or nginx can't reach
   it. Check uvicorn logs; if it's running, check nginx.
2. **Is Redis reachable?** `redis-cli ping`. If not, the dashboard still
   works — caching is disabled, requests are slower, rate limiting fails
   open. Loud log lines will say so.
3. **Is Postgres reachable?** `psql "$DB_URL" -c 'SELECT 1'`. If not,
   every data route 500s. Dashboard is dead until it's back.
4. **CORS lockdown broke a client?** Check `CORS_ORIGINS` in `.env`.
   Startup logs a warning if empty.
5. **401 everywhere?** JWT_SECRET changed, or every token is in fact
   expired. Check with `jwt.io` + the secret.
6. **One user is locked out but others work?** Check `disabled_at` and
   `token_version` on their row. If both look fine, check their role
   against the page's permission requirement.

---

## 7. Tests

```bash
pip install -r requirements-dev.txt    # one-time
pytest -q                               # ~1 second; no DB required
python scripts/check_cache_keys.py      # AST-based, no DB required
python -m scripts.golden verify --tag <tag>  # requires uvicorn + Redis
```

If `pytest` or `check_cache_keys` fail, don't deploy. If `golden` drifts,
annotate the drift as expected (per the phase it corresponds to) or treat
it as a regression.
