"""Structured request logging (POR Track 1 Phase B1 / FR-4).

One JSON line per completed HTTP request on stdout. No request body, no
response body, no raw query string — only what operations and perf debugging
actually need. PII is already excluded by selection, not redaction — the
fields we capture never contain PII.

Fields:
    ts            ISO-8601 UTC
    request_id    uuid4, generated per request; honored from the inbound
                  X-Request-Id if present and a valid uuid (nginx can
                  originate it); always echoed as a response header.
    method, path  HTTP method and URL path (no query string)
    status        HTTP status code
    latency_ms    integer milliseconds
    user          username or null (from `request.state.user`)
    role          "viewer" | "admin" | "superadmin" or null
    cache_hit     bool or null (populated by the cache layer; omitted today)
    client_ip     first hop in X-Forwarded-For, or the socket IP
    ua            short family tag — "chrome", "firefox", "android-webview",
                  etc. — NOT the full User-Agent string
"""
from __future__ import annotations

import json
import logging
import time
import uuid
from typing import Any

from fastapi import Request
from starlette.middleware.base import BaseHTTPMiddleware

from app.core import metrics


logger = logging.getLogger("rpm.request")


class _UvicornAccessLogPathFilter(logging.Filter):
    """Remove query strings from Uvicorn's default access log request line.

    The structured request logger already records only the URL path. Uvicorn's
    built-in access logger includes the query string, which can contain the
    short-lived token used by the EventSource endpoint.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str):
            record.args = (*args[:2], args[2].split("?", 1)[0], *args[3:])
        return True


logging.getLogger("uvicorn.access").addFilter(_UvicornAccessLogPathFilter())


def _route_template(request: Request) -> str:
    """Route template (e.g. `/api/admin/users/{user_id}/role`), never the raw
    path, so the latency metric's label set stays bounded."""
    route = request.scope.get("route")
    path = getattr(route, "path", None)
    return path or "unmatched"


def _request_id(request: Request) -> str:
    raw = request.headers.get("x-request-id")
    if raw:
        try:
            return str(uuid.UUID(raw))
        except ValueError:
            pass
    return str(uuid.uuid4())


def _client_ip(request: Request) -> str | None:
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        return fwd.split(",", 1)[0].strip() or None
    client = request.client
    return client.host if client else None


_UA_FAMILIES = (
    ("edg/", "edge"),
    ("chrome/", "chrome"),
    ("firefox/", "firefox"),
    ("safari/", "safari"),
    ("python-requests", "python-requests"),
    ("curl/", "curl"),
    ("httpie/", "httpie"),
    ("postman", "postman"),
)


def _ua_family(request: Request) -> str | None:
    ua = (request.headers.get("user-agent") or "").lower()
    if not ua:
        return None
    for needle, label in _UA_FAMILIES:
        if needle in ua:
            return label
    return "other"


class RequestLoggingMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        started = time.perf_counter()
        rid = _request_id(request)
        # Expose for downstream handlers (so an audit row can reference the
        # same id as the log line).
        request.state.request_id = rid

        try:
            response = await call_next(request)
        except Exception:
            # Let the exception propagate; FastAPI's handler will turn it
            # into a 500. But log the request with status=500 and a note so
            # perf dashboards see it. Then re-raise.
            latency_ms = int((time.perf_counter() - started) * 1000)
            self._emit(request, rid, 500, latency_ms, error=True)
            raise

        response.headers.setdefault("X-Request-Id", rid)
        latency_ms = int((time.perf_counter() - started) * 1000)
        self._emit(request, rid, response.status_code, latency_ms, error=False)
        return response

    def _emit(
        self,
        request: Request,
        rid: str,
        status: int,
        latency_ms: int,
        *,
        error: bool,
    ) -> None:
        route = _route_template(request)
        try:
            metrics.HTTP_LATENCY.labels(
                request.method, route, f"{status // 100}xx",
            ).observe(latency_ms / 1000.0)
        except Exception:  # noqa: BLE001 — metrics must never break logging
            pass
        user = getattr(request.state, "user", None)  # UserPrincipal | None
        record: dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "request_id": rid,
            "method": request.method,
            "path": request.url.path,
            "route": route,
            "status": status,
            "latency_ms": latency_ms,
            "user": getattr(user, "username", None),
            "role": getattr(user, "role_label", None) if user else None,
            "client_ip": _client_ip(request),
            "ua": _ua_family(request),
        }
        if error:
            record["error"] = True
        logger.info(json.dumps(record, separators=(",", ":"), ensure_ascii=False))
