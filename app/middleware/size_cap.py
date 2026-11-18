"""Request body size cap (POR Track 1 Phase C1 / FR-11).

Rejects POST / PUT / PATCH bodies that declare a Content-Length larger than
`MAX_REQUEST_BODY_BYTES` *before* the handler runs. Requests without a
Content-Length header (chunked transfer, streaming) are passed through —
the dashboard's handlers do not consume unbounded streams.
"""
from __future__ import annotations

from fastapi import Request
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

from app.core.config import MAX_REQUEST_BODY_BYTES


_BODY_METHODS = {"POST", "PUT", "PATCH"}


class RequestSizeCapMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        if request.method in _BODY_METHODS:
            raw = request.headers.get("content-length")
            if raw:
                try:
                    declared = int(raw)
                except ValueError:
                    declared = 0
                if declared > MAX_REQUEST_BODY_BYTES:
                    return JSONResponse(
                        status_code=413,
                        content={
                            "detail": (
                                f"Request body too large: "
                                f"{declared} > {MAX_REQUEST_BODY_BYTES} bytes"
                            ),
                        },
                    )
        return await call_next(request)
