import logging
from contextlib import asynccontextmanager
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from starlette.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from app.routers import overview, funnel, utm, dropoff, credit, bre, signups, kyc, fees, disbursements, repayments, rejections, campaign
from app.routers import admin_permissions, auth, events, executive_overview
from app.routers import (
    intel_book, intel_campaigns, intel_core, intel_exports, intel_funnel, intel_ops, intel_period,
    intel_tables,
)
from app.core import cache, database, metrics
from app.core.config import CORS_ORIGINS, CORS_METHODS, CORS_HEADERS, TRUSTED_HOSTS
from app.core.dependencies import require_permission, require_role
from app.core.roles import Role
from app.core.security import authenticate_token
from app.middleware.rate_limit import RateLimitMiddleware
from app.middleware.request_log import RequestLoggingMiddleware
from app.middleware.security_headers import SecurityHeadersMiddleware
from app.middleware.size_cap import RequestSizeCapMiddleware

# Every data router is mounted behind this: a logged-in user with at least
# the viewer role. Admin-only endpoints (none today) would use
# `[Depends(require_role(Role.ADMIN))]` at the route or a separate group.
_PROTECTED = [Depends(require_role(Role.VIEWER))]

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("rpm")


@asynccontextmanager
async def lifespan(app):
    # No SQLite init any more: the affiliate portal and the lender-report
    # uploads were the only writers to mis_data.db, and both were removed.
    # The service is now read-only against the Postgres replica.

    # Start the DB-watermark poller that drives cache invalidation. This
    # replaces the old HTTP cache-warmer threads — caching is now centralized in
    # app/core/cache.py (Redis, invalidated when the replica's data advances).
    cache.start_watermark_poller()
    logger.info("Cache watermark poller started (%s)", cache.stats())
    yield
    # Shutdown: stop the poller first so nothing opens a new connection while
    # the pool is closing, then hand every connection back. Without this a PM2
    # restart leaves the replica holding them until its own idle timeout.
    cache.stop_watermark_poller()
    database.close_pool()
    logger.info("Shutdown complete")


app = FastAPI(title="RapidMoney Analytics API", lifespan=lifespan)

# Middleware runs in LIFO order: the last `add_middleware` wraps the outside.
# Final request flow:
#   TrustedHost → RequestLog → RateLimit → SizeCap → CORS → SecurityHeaders → router
# Response flow is the reverse, so SecurityHeaders stamps headers on every
# response (including 413 from SizeCap, 429 from RateLimit, and 400 from
# TrustedHost), and RequestLog sees the final status/latency for every request.
# Innermost: compress JSON/CSV responses >= 1 kB (dashboard payloads are
# 3-16 kB and compress 3-4x, e.g. /intel/target 16.3 kB -> 4.4 kB). Starlette
# never compresses text/event-stream, so the SSE live-sync stream is untouched.
app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=5)
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_methods=CORS_METHODS,
    allow_headers=CORS_HEADERS,
    allow_credentials=False,  # bearer tokens, not cookies — see config.py
)
app.add_middleware(RequestSizeCapMiddleware)
# RateLimit before size-cap so a flood gets 429 fast without body inspection.
app.add_middleware(RateLimitMiddleware)
# Request log wraps everything above so the 413/429 responses are logged too.
app.add_middleware(RequestLoggingMiddleware)
# TrustedHost outermost so Host-header spoofing is rejected before anything else.
app.add_middleware(TrustedHostMiddleware, allowed_hosts=TRUSTED_HOSTS)

_LOOPBACK = {"127.0.0.1", "::1", "localhost"}


@app.get("/metrics", include_in_schema=False)
async def prometheus_metrics(request: Request):
    """Prometheus scrape endpoint (see app/core/metrics.py).

    Allowed without a token only for a direct loopback connection that did
    NOT come through a reverse proxy (a proxied request carries
    X-Forwarded-For and its socket peer is the proxy, i.e. also loopback).
    Everyone else needs a superadmin bearer token. Never exposes business
    data — only latency, pool, cache and rate-limit counters.
    """
    peer = request.client.host if request.client else ""
    direct_local = peer in _LOOPBACK and "x-forwarded-for" not in request.headers
    if not direct_local:
        auth = request.headers.get("authorization", "")
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else None
        principal = await run_in_threadpool(authenticate_token, token) if token else None
        if principal is None or principal.role < Role.SUPERADMIN:
            raise HTTPException(403, "metrics require superadmin or a direct local scrape")
    body, content_type = metrics.render()
    return Response(content=body, media_type=content_type)


app.include_router(auth.router, prefix="/api/auth", tags=["Auth"])
# SSE live-sync stream. Not behind _PROTECTED — EventSource can't send a bearer
# header, so it authenticates via ?access_token= and validates internally.
app.include_router(events.router, prefix="/api/events", tags=["Events"])
# Admin surface for the permission matrix. Every endpoint is gated by
# `require_role(Role.SUPERADMIN)` inside the router — no additional gate here.
app.include_router(admin_permissions.router, prefix="/api/admin", tags=["Admin"])

app.include_router(overview.router, prefix="/api/overview", tags=["Overview"], dependencies=_PROTECTED)
app.include_router(funnel.router, prefix="/api/funnel", tags=["Funnel"], dependencies=_PROTECTED)
app.include_router(utm.router, prefix="/api/utm", tags=["UTM"], dependencies=_PROTECTED)
app.include_router(dropoff.router, prefix="/api/dropoff", tags=["Dropoff"], dependencies=_PROTECTED)
app.include_router(credit.router, prefix="/api/credit", tags=["Credit"], dependencies=_PROTECTED)
app.include_router(bre.router, prefix="/api/bre", tags=["BRE"], dependencies=_PROTECTED)
app.include_router(signups.router, prefix="/api/signups", tags=["Signups"], dependencies=_PROTECTED)
app.include_router(kyc.router, prefix="/api/kyc", tags=["KYC"], dependencies=_PROTECTED)
app.include_router(fees.router, prefix="/api/fees", tags=["Fees"], dependencies=_PROTECTED)
app.include_router(disbursements.router, prefix="/api/disbursements", tags=["Disbursements"], dependencies=_PROTECTED)
app.include_router(rejections.router, prefix="/api/rejections", tags=["Rejections"], dependencies=_PROTECTED)
app.include_router(campaign.router, prefix="/api/campaign", tags=["Campaign"], dependencies=_PROTECTED)
app.include_router(repayments.router, prefix="/api/repayments", tags=["Repayments"], dependencies=_PROTECTED)
# Business → Executive Overview. First page of the "Business" section; ports
# the Manish `intel/metrics.page_overview` KPI shape onto the revamp's
# router/service/repository stack with the same Redis-watermark cache.
# Gated by BOTH the viewer-role floor and the fine-grained
# `dash.executive_overview` permission (migration 006). The permission gate
# is stricter than other dashboard routes on purpose — this page carries
# commercial figures (QM commission, partner share) that not every viewer
# should see.
app.include_router(
    executive_overview.router,
    prefix="/api/business/executive-overview",
    tags=["Business"],
    dependencies=[
        Depends(require_role(Role.VIEWER)),
        Depends(require_permission("dash.executive_overview")),
    ],
)
# Lending Intelligence pages ported from the Manish MIS portal
# (INTEL_PORT_PLAN.md). Viewer role at the mount; every route adds its own
# `dash.<page>` permission (migration 011) and writes add `dash.<x>.edit`.
# All of them read analytics.* (rollup worker) and return 503 until it is live.
for _intel_router in (intel_core, intel_funnel, intel_period, intel_book, intel_ops, intel_campaigns,
                      intel_exports, intel_tables):
    app.include_router(_intel_router.router, prefix="/api/intel", tags=["Intel"], dependencies=_PROTECTED)

# The Total Applications report (app/routers/report.py, app/services/application_export.py)
# was deleted on 2026-10-27 — eight columns had no Postgres source. See
# docs/architecture/missing-mongo-columns.md if anyone resumes the work.
