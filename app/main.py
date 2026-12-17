import logging
import threading
from contextlib import asynccontextmanager
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from starlette.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from app.routers import overview, funnel, utm, dropoff, credit, bre, signups, kyc, fees, disbursements, repayments, rejections, campaign
from app.routers import kpis
from app.routers import collections_mis
from app.routers import rpm
from app.routers import admin_permissions, auth, auth_admin, auth_permissions, auth_roles, events, executive_overview
from app.routers import (
    intel_book, intel_campaigns, intel_core, intel_exports, intel_funnel, intel_ops, intel_period,
    intel_tables,
)
from app.auth import errors as auth_errors
from app.core import cache
from app.core import rpm_db, database, metrics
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

# Re-warm well inside an hour so the first visitor after IST midnight finds
# the cache already built rather than paying the 40 s cold cost.
_WARM_EVERY_SECONDS = 15 * 60
_shutdown = threading.Event()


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

    # Open the RapidMoney pool now rather than on the first request. That
    # connection crosses the internet to Mumbai, and establishing it cost the
    # first caller ~7 s while the query itself runs in under a second. Done in
    # a thread so a slow or unreachable lender DB delays nothing: the pool is
    # lazy by design and the next request simply creates it as before.
    def _warm_rpm_pool():
        try:
            rpm_db.rpm_one("SELECT 1 AS ok")
            logger.info("RapidMoney pool warmed")
        except Exception as exc:  # noqa: BLE001 - never block startup on it
            logger.warning("RapidMoney pool not warmed (%s); first request will open it", exc)

    threading.Thread(target=_warm_rpm_pool, name="rpm-pool-warm", daemon=True).start()

    # Build the heavy period reports into the cache before anyone asks for
    # them. Cold they cost 28-42 s apiece -- the monthly one carries twelve
    # months of history, so it scans ~13 months across seven large tables --
    # and warm they answer in ~15 ms. The work cannot be made small, so the
    # only choice is who waits for it, and it should not be a person watching
    # a spinner with no idea the page takes forty seconds.
    #
    # Re-run on a loop rather than once: the cache key carries today's IST
    # date, so every entry expires at midnight and the first visitor of the
    # day would otherwise pay full price.
    def _warm_period_reports():
        from app.routers.rpm import warm_period_reports
        while not _shutdown.wait(_WARM_EVERY_SECONDS):
            try:
                logger.info("period reports warmed: %s", warm_period_reports())
            except Exception as exc:  # noqa: BLE001 - a warm miss is not fatal
                logger.warning("period report warm failed (%s)", exc)

    def _warm_period_reports_now():
        try:
            from app.routers.rpm import warm_period_reports
            logger.info("period reports warmed at startup: %s", warm_period_reports())
        except Exception as exc:  # noqa: BLE001
            logger.warning("period reports not warmed at startup (%s)", exc)

    threading.Thread(target=_warm_period_reports_now, name="rpm-period-warm", daemon=True).start()
    threading.Thread(target=_warm_period_reports, name="rpm-period-rewarm", daemon=True).start()
    yield
    _shutdown.set()
    # Shutdown: stop the poller first so nothing opens a new connection while
    # the pool is closing, then hand every connection back. Without this a PM2
    # restart leaves the replica holding them until its own idle timeout.
    cache.stop_watermark_poller()
    database.close_pool()
    rpm_db.close_pool()
    logger.info("Shutdown complete")


app = FastAPI(title="RapidMoney Analytics API", lifespan=lifespan)
# Auth/RBAC errors render as {"detail": ..., "code": ...} (app/auth/errors.py).
auth_errors.install(app)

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
# RBAC administration. Each route checks its own permission (users.*, roles.*,
# permissions.*); every 2xx is written to qcm.activity_logs.
app.include_router(auth_admin.router, prefix="/api/auth/admin", tags=["Auth admin"])
app.include_router(auth_roles.router, prefix="/api/auth/role", tags=["Auth roles"])
app.include_router(auth_permissions.router, prefix="/api/auth/permission", tags=["Auth permissions"])
# SSE live-sync stream. Not behind _PROTECTED — EventSource can't send a bearer
# header, so it authenticates via ?access_token= and validates internally.
app.include_router(events.router, prefix="/api/events", tags=["Events"])
# Admin surface for the permission matrix. Every endpoint is gated by
# `require_role(Role.SUPERADMIN)` inside the router — no additional gate here.
app.include_router(admin_permissions.router, prefix="/api/admin", tags=["Admin"])

# Classic dashboard routers: logged-in viewer AND the page permission. The
# permission is module-filtered (app/auth/modules.py), so the page's module
# must be allocated too. These pages were only role-gated before migration 015.
def _page(key: str):
    return [Depends(require_role(Role.VIEWER)), Depends(require_permission(key))]


for _router, _prefix, _tag, _perm in (
    (funnel.router, "/api/funnel", "Funnel", "dash.funnel"),
    (utm.router, "/api/utm", "UTM", "dash.utm"),
    (dropoff.router, "/api/dropoff", "Dropoff", "dash.dropoff"),
    (credit.router, "/api/credit", "Credit", "dash.credit"),
    (bre.router, "/api/bre", "BRE", "dash.bre"),
    (signups.router, "/api/signups", "Signups", "dash.signups"),
    (kyc.router, "/api/kyc", "KYC", "dash.kyc"),
    (fees.router, "/api/fees", "Fees", "dash.fees"),
    (disbursements.router, "/api/disbursements", "Disbursements", "dash.disbursements"),
    (rejections.router, "/api/rejections", "Rejections", "dash.rejections"),
    (campaign.router, "/api/campaign", "Campaign", "dash.campaign"),
    (repayments.router, "/api/repayments", "Repayments", "dash.repayments"),
    (kpis.router, "/api/kpis", "KPIs", "dash.overview"),   # Overview cards -> KPI detail -> drill-down
    # Collections MIS (port of the MIS portal's /quickmoney/collections, QuickMoney only). The NPA ledger
    # write adds dash.collections_mis.edit inside the router.
    (collections_mis.router, "/api/collections-mis", "Collections MIS", "dash.collections_mis"),
    # RapidMoney analytics, read from the lender's own database (app/core/rpm_db.py).
    (rpm.router, "/api/rpm", "RapidMoney", "dash.overview"),
):
    app.include_router(_router, prefix=_prefix, tags=[_tag], dependencies=_page(_perm))
# Overview checks per route: /hourly-fees is shared with the Fees page.
app.include_router(overview.router, prefix="/api/overview", tags=["Overview"], dependencies=_PROTECTED)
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
