import os
import secrets
import logging
from pathlib import Path
from dotenv import load_dotenv

# Resolved from this file, not the working directory, so the same .env loads
# whether uvicorn is started from backend/ or from the repo root.
ENV_PATH = Path(__file__).resolve().parents[2] / ".env"
load_dotenv(ENV_PATH)

logger = logging.getLogger("rpm.config")

# ── PostgreSQL (read-only replica) ────────────────────────────────────────────
# No fallback values: credentials live in backend/.env alone. A missing setting
# must stop the process rather than silently connect somewhere unintended.
_REQUIRED_DB_VARS = ("DB_HOST", "DB_USER", "DB_PASSWORD", "DB_NAME")
_missing = [name for name in _REQUIRED_DB_VARS if not os.getenv(name)]
if _missing:
    raise RuntimeError(
        f"Missing required database setting(s): {', '.join(_missing)}. "
        f"Copy backend/.env.example to {ENV_PATH} and fill them in."
    )

DB_HOST = os.getenv("DB_HOST")
DB_PORT = int(os.getenv("DB_PORT", "5432"))
DB_USER = os.getenv("DB_USER")
DB_PASSWORD = os.getenv("DB_PASSWORD")
DB_NAME = os.getenv("DB_NAME")
# Rollup worker only (02-Dec-2026): its own role (qm_rollup: read public, write
# analytics, work_mem 64MB set on the role). Falls back to the app role.
ROLLUP_DB_USER = os.getenv("ROLLUP_DB_USER") or DB_USER
ROLLUP_DB_PASSWORD = os.getenv("ROLLUP_DB_PASSWORD") or DB_PASSWORD

# Pool ceiling, PER UVICORN WORKER. The replica allows 100 connections and other
# consumers already hold ~50, so every worker of this app must fit inside the
# remainder: total footprint is (uvicorn workers) x this value. 8 x 4 workers =
# 32, which leaves headroom. Raising this without counting workers is what
# exhausted the replica before.
DB_MAX_CONNECTIONS = int(os.getenv("DB_MAX_CONNECTIONS", "8"))

# Seconds psycopg2 waits for the TCP connect before giving up. The production
# defaults (30 read / 15 write) absorb a brief replica hiccup without failing
# requests. Locally, an unreachable host — IP not whitelisted, VPN down —
# instead makes every request hang for the full timeout, and the login path
# connects twice, so a dead DB costs ~75 s per attempt. Set these to 2-3 in a
# local .env to fail fast.
DB_CONNECT_TIMEOUT = int(os.getenv("DB_CONNECT_TIMEOUT", "30"))
DB_WRITE_CONNECT_TIMEOUT = int(os.getenv("DB_WRITE_CONNECT_TIMEOUT", str(min(DB_CONNECT_TIMEOUT, 15))))

# The two auxiliary request-path pools (campaigns, leadops) hit different hosts,
# so they get their own knobs rather than inheriting the main one.
CAMPAIGNS_DB_CONNECT_TIMEOUT = int(os.getenv("CAMPAIGNS_DB_CONNECT_TIMEOUT", "15"))
LEADOPS_CONNECT_TIMEOUT = int(os.getenv("LEADOPS_CONNECT_TIMEOUT", "15"))

if DB_HOST not in ("localhost", "127.0.0.1", "::1") and not os.getenv("ALLOW_REMOTE_DB"):
    # Reaching the replica across the public internet exposes the credentials to
    # the network path and makes every query pay WAN latency. The intended
    # deployment keeps Postgres on localhost (or reaches it through a tunnel or
    # private network), so an unexpected remote host is worth a loud warning —
    # not a hard failure, because local development legitimately needs it.
    # The host value itself is deliberately not logged: logs are shipped and
    # retained more widely than the .env file.
    logger.warning(
        "DB_HOST is not local. Prefer a private address or an SSH tunnel, "
        "and a dedicated read-only role rather than an admin account. "
        "Set ALLOW_REMOTE_DB=1 to silence this."
    )

# ── Dashboard login ───────────────────────────────────────────────────────────
# Credentials live in backend/.env (gitignored) — never in the frontend bundle.
# Set AUTH_PASSWORD_HASH (preferred) or AUTH_PASSWORD (plaintext, hashed on boot).
AUTH_USERNAME = os.getenv("AUTH_USERNAME", "")
AUTH_PASSWORD = os.getenv("AUTH_PASSWORD", "")
AUTH_PASSWORD_HASH = os.getenv("AUTH_PASSWORD_HASH", "")

# ── JWT signing ───────────────────────────────────────────────────────────────
JWT_SECRET = os.getenv("JWT_SECRET", "")
JWT_ALGORITHM = "HS256"
JWT_EXPIRE_HOURS = int(os.getenv("JWT_EXPIRE_HOURS", "1"))

# ── RBAC / account flows (app/auth/) ─────────────────────────────────────────
# Session TTL is JWT_EXPIRE_HOURS. The single-purpose emailed links get their own TTLs.
SET_PASSWORD_TOKEN_TTL_HOURS = int(os.getenv("SET_PASSWORD_TOKEN_TTL_HOURS", "72"))
RESET_PASSWORD_TOKEN_TTL_MINUTES = int(os.getenv("RESET_PASSWORD_TOKEN_TTL_MINUTES", "30"))
# Bootstrap admin: created by the seed only while qcm.app_users is empty, then
# kept on the Admin role with every module on every seed run.
BOOTSTRAP_ADMIN_EMAIL = os.getenv("BOOTSTRAP_ADMIN_EMAIL", "").strip()
BOOTSTRAP_ADMIN_NAME = os.getenv("BOOTSTRAP_ADMIN_NAME", "Administrator").strip()
BOOTSTRAP_ADMIN_PASSWORD = os.getenv("BOOTSTRAP_ADMIN_PASSWORD", "")
# Base URL of the dashboard, used to build the links in set/reset-password emails.
FRONTEND_BASE_URL = os.getenv("FRONTEND_BASE_URL", "http://localhost:5173").rstrip("/")
# Outgoing mail. With SMTP_HOST unset the links are logged on the server and
# returned to the admin who triggered them (create-user / reset-password).
SMTP_HOST = os.getenv("SMTP_HOST", "").strip()
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
SMTP_FROM = os.getenv("SMTP_FROM", "") or SMTP_USER
SMTP_SECURITY = os.getenv("SMTP_SECURITY", "starttls").strip().lower()   # starttls | ssl | none

# ── Centralized Redis cache ───────────────────────────────────────────────────
# One shared cache across all workers/instances, refreshed when the DB changes
# (its WAL position moves) rather than on fixed TTLs. See app/core/cache.py.
# If Redis is unreachable the app degrades to computing live (no crash).
REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")

# ── CORS ──────────────────────────────────────────────────────────────────────
# Comma-separated list of origins allowed to call the API from a browser. Empty
# means deny — no origin may make a credentialed cross-origin request. For local
# development put `CORS_ORIGINS=http://localhost:5173` (or whatever the Vite dev
# server runs on) in backend/.env; prod sets the real dashboard origin(s).
#
# `allow_credentials` is deliberately False: the frontend sends a bearer token
# (Authorization header), not a cookie, so credentialed CORS adds attack surface
# without a benefit. Methods and headers are the narrow set the dashboard
# actually uses — not `*`.
CORS_ORIGINS = [
    o.strip() for o in os.getenv("CORS_ORIGINS", "").split(",") if o.strip()
]
CORS_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]
CORS_HEADERS = ["Authorization", "Content-Type"]

if not CORS_ORIGINS:
    # Not a hard failure — a backend-only deploy (health probes, cron jobs
    # hitting it from the same host) is a legitimate zero-origin setup. But
    # the frontend will not work in that state, so make the choice visible.
    logger.warning(
        "CORS_ORIGINS is empty — browsers at every origin will be denied by "
        "CORS. For local dev set CORS_ORIGINS=http://localhost:5173 in "
        "backend/.env; prod should list the dashboard's real origin(s)."
    )

# ── Trusted hosts (Host-header allow-list) ────────────────────────────────────
# Comma-separated list of hostnames that may appear in the HTTP Host header.
# Empty means "accept any host" — the FastAPI default. Setting this to the
# real public hostname(s) prevents Host-header spoofing / cache poisoning via
# misrouted CDNs.
#
# In local dev leave it empty (which is also what happens if the var is
# missing). In prod set e.g. TRUSTED_HOSTS=api.quickmoney.in,api-stage.quickmoney.in
TRUSTED_HOSTS = [
    h.strip() for h in os.getenv("TRUSTED_HOSTS", "").split(",") if h.strip()
] or ["*"]

# ── Request size cap ─────────────────────────────────────────────────────────
# Reject POST/PUT bodies larger than this at the middleware layer before any
# handler runs. The dashboard is read-only — no uploads — so 1 MiB is already
# very generous (login payloads are a few hundred bytes).
MAX_REQUEST_BODY_BYTES = int(os.getenv("MAX_REQUEST_BODY_BYTES", str(1 * 1024 * 1024)))

# ── Rate limits ──────────────────────────────────────────────────────────────
# Token-bucket counters live in Redis (see app/middleware/rate_limit.py).
# When Redis is down the limiter fails open — safer than blocking every
# request. All values are per-minute.
RATE_LIMIT_PER_USER_PER_MIN = int(os.getenv("RATE_LIMIT_PER_USER_PER_MIN", "60"))
RATE_LIMIT_LOGIN_PER_IP_PER_MIN = int(os.getenv("RATE_LIMIT_LOGIN_PER_IP_PER_MIN", "10"))
# How often the poller reads the DB's WAL position (seconds). One cheap call.
CACHE_WATERMARK_POLL_SECONDS = int(os.getenv("CACHE_WATERMARK_POLL_SECONDS", "3"))
# Freshness <-> DB-load dial. A busy DB changes on every poll, so refreshes are
# capped: the cache advances to new data at most once per this many seconds, and
# each endpoint is recomputed at most once per window however many users look at
# it. Data on screen is therefore at most this old.
CACHE_MIN_REFRESH_SECONDS = int(os.getenv("CACHE_MIN_REFRESH_SECONDS", "30"))
# Heavy endpoints (funnel stages, branch aggregates: 40-50 s scans) refresh at
# most this often, in the background — users are served the cached copy meanwhile.
CACHE_HEAVY_TTL = int(os.getenv("CACHE_HEAVY_TTL", "120"))
# Expiry for cache entries nobody reads, so Redis doesn't keep them forever.
CACHE_SAFETY_TTL = int(os.getenv("CACHE_SAFETY_TTL", "3600"))

# ── LeadOps PostgreSQL (WhatsApp campaign stats, read-only) ───────────────────
# Optional: only the Campaign page needs it. When unset, /api/campaign returns
# 503 and the rest of the dashboard is unaffected. See app/core/leadops.py.
LEADOPS_HOST = os.getenv("LEADOPS_HOST", "")
LEADOPS_PORT = int(os.getenv("LEADOPS_PORT") or "5432")
LEADOPS_USER = os.getenv("LEADOPS_USER", "")
LEADOPS_PASSWORD = os.getenv("LEADOPS_PASSWORD", "")
LEADOPS_DATABASE = os.getenv("LEADOPS_DATABASE", "")

# ── WhatsApp campaign DB (portal's quickmoney_campaigns) ─────────────────────
# Read ONLY by the import worker (app/workers/campaigns_import.py), never on the
# request path. Optional: unset = the campaigns page shows its last import.
# ── RapidMoney operational database (read-only) ──────────────────────────────
# The lender's own tables. Separate server from the dashboard's qcm/analytics
# schemas, so it gets its own pool (app/core/rpm_db.py).
RPM_DB_HOST = os.getenv("RPM_DB_HOST", "")
RPM_DB_PORT = int(os.getenv("RPM_DB_PORT", "5432"))
RPM_DB_USER = os.getenv("RPM_DB_USER", "")
RPM_DB_PASSWORD = os.getenv("RPM_DB_PASSWORD", "")
RPM_DB_NAME = os.getenv("RPM_DB_NAME", "")
RPM_DB_CONNECT_TIMEOUT = int(os.getenv("RPM_DB_CONNECT_TIMEOUT", "15"))

CAMPAIGNS_DB_HOST = os.getenv("CAMPAIGNS_DB_HOST", "")
CAMPAIGNS_DB_PORT = int(os.getenv("CAMPAIGNS_DB_PORT") or "5432")
CAMPAIGNS_DB_USER = os.getenv("CAMPAIGNS_DB_USER", "")
CAMPAIGNS_DB_PASSWORD = os.getenv("CAMPAIGNS_DB_PASSWORD", "")
CAMPAIGNS_DB_NAME = os.getenv("CAMPAIGNS_DB_NAME", "quickmoney_campaigns")
# ── …or the portal's read-only campaigns API (takes precedence when both set) ─
# Base URL up to and including /api/partner/campaigns, plus the bearer token the
# portal owner issued. The API returns phone_hash already computed with the SAME
# CAMPAIGN_PHONE_PEPPER (the portal is given this backend's value); raw phones
# never leave the portal.
CAMPAIGNS_API_URL = os.getenv("CAMPAIGNS_API_URL", "").rstrip("/")
CAMPAIGNS_API_TOKEN = os.getenv("CAMPAIGNS_API_TOKEN", "")
CAMPAIGNS_API_TIMEOUT = int(os.getenv("CAMPAIGNS_API_TIMEOUT") or "300")       # read timeout per request, s
CAMPAIGNS_API_WINDOW_DAYS = int(os.getenv("CAMPAIGNS_API_WINDOW_DAYS") or "7")  # send days per funnel/events call
# Pepper of the phone hash joining journeys to campaign touches. Must be the
# same for the rollup worker and the campaign import (both read this env var).
CAMPAIGN_PHONE_PEPPER = os.getenv("CAMPAIGN_PHONE_PEPPER", "")

if not JWT_SECRET:
    # A per-process random key breaks auth in any real deployment: tokens are
    # invalidated on every restart and, with multiple workers, a token signed by
    # one worker is rejected by the next. That must fail loudly, not degrade
    # silently — so a missing secret stops the process, exactly like the DB vars.
    #
    # Local dev that genuinely wants an ephemeral key can opt in explicitly.
    if os.getenv("ALLOW_EPHEMERAL_JWT_SECRET") == "1":
        JWT_SECRET = secrets.token_urlsafe(48)
        logger.warning(
            "JWT_SECRET is not set — using a temporary per-process key "
            "(ALLOW_EPHEMERAL_JWT_SECRET=1). Logins will not survive a restart "
            "and will break across workers. Do not use this in production."
        )
    else:
        raise RuntimeError(
            "JWT_SECRET is not set. Generate one with "
            "`python -c \"import secrets; print(secrets.token_urlsafe(48))\"` "
            "and put it in backend/.env (it must be identical across all workers). "
            "For local dev only, set ALLOW_EPHEMERAL_JWT_SECRET=1 to allow a "
            "temporary per-process key."
        )
