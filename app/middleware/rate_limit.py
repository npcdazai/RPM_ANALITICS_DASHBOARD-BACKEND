"""Redis-backed per-minute rate limiter (POR Track 1 Phase C2 / FR-10).

One counter per (window, bucket) in Redis — the bucket is derived from the
request:

    `/api/auth/login`  → per client IP, `RATE_LIMIT_LOGIN_PER_IP_PER_MIN`
    `/api/events` SSE  → open-time only (not polled), per authenticated user
                         if a token is present, else per IP
    everything else    → per authenticated user if a token is present, else
                         per client IP, `RATE_LIMIT_PER_USER_PER_MIN`

Design notes:
  * Fails OPEN on any Redis error. A rate limiter that hard-fails when its
    backend is down is worse than no limiter — it would take the dashboard
    offline every time Redis hiccups.
  * Uses the existing Redis client from `app.core.cache` so there's one
    connection pool to monitor.
  * Window granularity is a UTC minute — INCR a key named after the current
    minute, let it expire after 90 s. Approximate but good enough for the
    "stop runaway clients" bar we care about.
  * `Retry-After` header on 429 = seconds until the next minute boundary.
"""
from __future__ import annotations

import logging
import time
from typing import Optional

from fastapi import Request
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

from app.core import cache as _cache_module  # access _client lazily (reconnects)
from app.core.config import (
    RATE_LIMIT_PER_USER_PER_MIN,
    RATE_LIMIT_LOGIN_PER_IP_PER_MIN,
)
from app.core.security import authenticate_token


logger = logging.getLogger("rpm.ratelimit")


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


def _bucket(request: Request) -> tuple[str, int]:
    """Return (bucket_key_suffix, limit) for this request.

    The caller suffixes a minute window on top; this function only picks
    *what* to count per minute.
    """
    path = request.url.path

    # The login route is IP-keyed because there is (by definition) no
    # authenticated user yet.
    if path == "/api/auth/login":
        return f"ip:{_client_ip(request)}:login", RATE_LIMIT_LOGIN_PER_IP_PER_MIN

    # SSE: count the open-time auth check only. Each opened stream = 1 hit.
    if path == "/api/events":
        token = request.query_params.get("access_token")
        principal = authenticate_token(token) if token else None
        key = f"user:{principal.username}" if principal else f"ip:{_client_ip(request)}"
        return f"{key}:sse", RATE_LIMIT_PER_USER_PER_MIN

    # Everything else — prefer user if we can extract one from a bearer token
    # without raising (the actual auth gate runs later in the router).
    bearer = request.headers.get("authorization", "")
    if bearer.lower().startswith("bearer "):
        principal = authenticate_token(bearer[7:].strip())
        if principal:
            return f"user:{principal.username}", RATE_LIMIT_PER_USER_PER_MIN

    return f"ip:{_client_ip(request)}", RATE_LIMIT_PER_USER_PER_MIN


class RateLimitMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        try:
            suffix, limit = _bucket(request)
        except Exception as exc:  # noqa: BLE001 — bucket shouldn't raise, but if it does, allow the request
            logger.warning("rate-limit bucket failed, allowing: %s", exc)
            return await call_next(request)

        minute, retry_after = _minute_window()
        key = f"qm:rl:{minute}:{suffix}"

        client = _cache_module._client
        if client is None:
            # Redis not connected (startup, or a reconnect in flight) — fail
            # open rather than hard-fail every request.
            return await call_next(request)

        try:
            count = client.incr(key)
            if count == 1:
                # First hit of the window — set TTL so Redis cleans up.
                client.expire(key, 90)
        except Exception as exc:  # noqa: BLE001 — Redis down → fail open
            logger.warning("rate-limit Redis unavailable, allowing: %s", exc)
            return await call_next(request)

        if count > limit:
            return JSONResponse(
                status_code=429,
                content={
                    "detail": f"Too many requests. Retry in {retry_after}s.",
                    "retry_after": retry_after,
                    "limit": limit,
                },
                headers={"Retry-After": str(retry_after)},
            )

        return await call_next(request)
