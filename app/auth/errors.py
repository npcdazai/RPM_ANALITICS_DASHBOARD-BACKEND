"""One error shape for the auth/RBAC surface: `{"detail": str, "code": str}`.

403 for auth failures, 409 for conflicts, 422 for validation errors.
`install(app)` registers the handler. It is an HTTPException subclass, so
without the handler it still degrades to FastAPI's `{"detail": ...}`.
"""
from __future__ import annotations

from fastapi import HTTPException
from fastapi.responses import JSONResponse

# Stable machine-readable codes the frontend switches on.
INVALID_OR_EXPIRED_TOKEN = "INVALID_OR_EXPIRED_TOKEN"
ACCOUNT_INACTIVE = "ACCOUNT_INACTIVE"
UNAUTHORIZED = "UNAUTHORIZED"
MODULE_NOT_ALLOCATED = "MODULE_NOT_ALLOCATED"
INVALID_CREDENTIALS = "INVALID_CREDENTIALS"


class AuthError(HTTPException):
    def __init__(self, status_code: int, detail: str, code: str | None = None,
                 headers: dict | None = None):
        super().__init__(status_code=status_code, detail=detail, headers=headers)
        self.code = code


async def _handle(request, exc: AuthError):
    body = {"detail": exc.detail}
    if exc.code:
        body["code"] = exc.code
    return JSONResponse(body, status_code=exc.status_code, headers=exc.headers)


def install(app) -> None:
    app.add_exception_handler(AuthError, _handle)


def forbidden(detail: str, code: str) -> AuthError:
    return AuthError(403, detail, code)


def conflict(detail: str, code: str) -> AuthError:
    return AuthError(409, detail, code)


def unprocessable(detail: str, code: str = "VALIDATION_ERROR") -> AuthError:
    return AuthError(422, detail, code)


def not_found(detail: str, code: str = "NOT_FOUND") -> AuthError:
    return AuthError(404, detail, code)
