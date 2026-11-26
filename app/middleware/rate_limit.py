"""Redis-backed per-minute rate limiter (POR Track 1 Phase C2 / FR-10).

One counter per (window, bucket) in Redis — the bucket is derived from the
request:

    `/api/auth/login`  → per client IP, `RATE_LIMIT_LOGIN_PER_IP_PER_MIN`
    `/api/events` SSE  → open-time only (not polled), per user if the query
                         token verifies, else per IP
    everything else    → per user if the bearer token verifies, else per
                         client IP, `RATE_LIMIT_PER_USER_PER_MIN`

Design notes:
  * The user is identified from the JWT's verified `sub` claim only
    (signature + expiry, `security.token_subject`) — NO database lookup. The
    previous version resolved the full principal here (4 DB queries) and then
    `require_auth` resolved it again (4 more), and the first four ran on the
    asyncio event loop. Revocation is still enforced: the route's auth
    dependency rejects revoked users; their requests are simply counted in
    their own bucket first.
  * Atomic counting: INCR and the first-hit EXPIRE run in one Lua script, so a
    crash between the two can never leave a counter without a TTL.
  * Redis I/O runs in the threadpool, never on the event loop.
  * Fails OPEN on any Redis error (unchanged). A limiter that hard-fails when
    its backend is down would take the dashboard offline every time Redis
    hiccups. Fail-open decisions are counted in `qm_rate_limit_total`.
  * Bucket keys hash the username so Redis never stores it in clear text.
  * Window granularity is a UTC minute; keys expire after 90 s.
  * `Retry-After` header on 429 = seconds until the next minute boundary.
"""
from __future__ import annotations

import hashlib
import logging
import time

from fastapi import Request
from starlette.concurrency import run_in_threadpool
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

from app.core import cache as _cache_module  # access _client lazily (reconnects)
from app.core import metrics
from app.core.config import (
    RATE_LIMIT_PER_USER_PER_MIN,
    RATE_LIMIT_LOGIN_PER_IP_PER_MIN,
)
from app.core.security import token_subject


logger = logging.getLogger("rpm.ratelimit")

# INCR, and set the TTL on the first hit of the window — atomically.
_INCR_EXPIRE_LUA = """
local n = redis.call('INCR', KEYS[1])
if n == 1 then redis.call('EXPIRE', KEYS[1], ARGV[1]) end
return n
"""
_WINDOW_TTL_SECONDS = 90


def _minute_window() -> tuple[int, int]:
    """Return (current_minute_epoch, seconds_until_next_minute)."""
    now = int(time.time())
    minute = now // 60
    retry_after = 60 - (now % 60)
    return minute, retry_after


def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        head = fwd.split(",", 1)[0].strip()
        if head:
            return head
    client = request.client
    return client.host if client else "unknown"


_PUBLIC_AUTH_PATHS = frozenset({
    "/api/auth/login", "/api/auth/set-password", "/api/auth/forgot-password", "/api/auth/reset-password",
})


def _user_bucket(sub: str) -> str:
    return "user:" + hashlib.sha256(sub.encode("utf-8")).hexdigest()[:24]


def _bucket(request: Request) -> tuple[str, int]:
    """Return (bucket_key_suffix, limit) for this request. CPU only."""
    path = request.url.path

    # The login route is IP-keyed because there is (by definition) no
    # authenticated user yet.
    # The set/reset/forgot-password routes are public too, and share the
    # login bucket, so they cannot be used to brute-force tokens or spam mail.
    if path in _PUBLIC_AUTH_PATHS:
        return f"ip:{_client_ip(request)}:login", RATE_LIMIT_LOGIN_PER_IP_PER_MIN

    # SSE: count the open-time request only. Each opened stream = 1 hit.
    if path == "/api/events":
        sub = token_subject(request.query_params.get("access_token"))
        key = _user_bucket(sub) if sub else f"ip:{_client_ip(request)}"
        return f"{key}:sse", RATE_LIMIT_PER_USER_PER_MIN

    bearer = request.headers.get("authorization", "")
    if bearer.lower().startswith("bearer "):
        sub = token_subject(bearer[7:].strip())
        if sub:
            return _user_bucket(sub), RATE_LIMIT_PER_USER_PER_MIN

    return f"ip:{_client_ip(request)}", RATE_LIMIT_PER_USER_PER_MIN


def _count(client, key: str) -> int:
    """Blocking Redis call — run in the threadpool."""
    return int(client.eval(_INCR_EXPIRE_LUA, 1, key, _WINDOW_TTL_SECONDS))


class RateLimitMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        try:
            suffix, limit = _bucket(request)
        except Exception as exc:  # noqa: BLE001 — bucket shouldn't raise, but if it does, allow the request
            logger.warning("rate-limit bucket failed, allowing: %s", exc)
            metrics.RATE_LIMIT.labels("fail_open").inc()
            return await call_next(request)

        minute, retry_after = _minute_window()
        key = f"qm:rl:{minute}:{suffix}"

        client = _cache_module._client
        if client is None:
            # Redis not connected (startup, or a reconnect in flight) — fail
            # open rather than hard-fail every request.
            metrics.RATE_LIMIT.labels("fail_open").inc()
            return await call_next(request)

        try:
            count = await run_in_threadpool(_count, client, key)
        except Exception as exc:  # noqa: BLE001 — Redis down → fail open
            logger.warning("rate-limit Redis unavailable, allowing: %s", exc)
            metrics.RATE_LIMIT.labels("fail_open").inc()
            return await call_next(request)

        if count > limit:
            metrics.RATE_LIMIT.labels("limited").inc()
            return JSONResponse(
                status_code=429,
                content={
                    "detail": f"Too many requests. Retry in {retry_after}s.",
                    "retry_after": retry_after,
                    "limit": limit,
                },
                headers={"Retry-After": str(retry_after)},
            )

        metrics.RATE_LIMIT.labels("allowed").inc()
        return await call_next(request)
