"""Security response headers (POR Track 1 Phase C1 / FR-12).

Adds the standard five hardening headers to every response. CSP is
deliberately NOT set here — the SPA sets its own via index.html meta. Setting
it twice fights the frontend's policy and silently breaks whichever the
browser applies first.

HSTS is only emitted when the request arrived over HTTPS (either directly or
via nginx with `X-Forwarded-Proto: https`). Sending HSTS over plain HTTP is
ignored by browsers anyway, but omitting it when the upstream is HTTP keeps
local dev clean.
"""
from __future__ import annotations

from fastapi import Request
from starlette.middleware.base import BaseHTTPMiddleware


_STATIC_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}
_HSTS_HEADER = "max-age=63072000; includeSubDomains"


def _is_https(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    fwd = request.headers.get("x-forwarded-proto", "").lower()
    # "https,http" style chains: first hop wins.
    return fwd.split(",", 1)[0].strip() == "https"


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        for k, v in _STATIC_HEADERS.items():
            response.headers.setdefault(k, v)
        if _is_https(request):
            response.headers.setdefault("Strict-Transport-Security", _HSTS_HEADER)
        return response
