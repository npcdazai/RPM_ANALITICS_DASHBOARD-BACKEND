"""FastAPI dependencies for auth and authorization, plus the activity log.

    require_auth          Bearer token -> live session -> UserPrincipal on
                          request.state.user. 403 INVALID_OR_EXPIRED_TOKEN /
                          ACCOUNT_INACTIVE.
    check_permission(s)   403 UNAUTHORIZED unless the principal holds `s`
                          (effective permissions, so the page's module must
                          be allocated too).
    require_module(*k)    403 MODULE_NOT_ALLOCATED unless the principal
                          holds at least one of the module keys.
    ActivityLogRoute      route_class that writes one qcm.activity_logs row
                          per 2xx response, fire-and-forget.

All three dependencies are sync functions, so FastAPI runs them in its
threadpool (validation can touch Redis/Postgres).
"""
from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor

from fastapi import Depends, Request
from fastapi.routing import APIRoute
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.auth import errors
from app.core.roles import UserPrincipal
from app.core.security import validate_token
from app.services import audit

logger = logging.getLogger("rpm.auth.middleware")

_bearer = HTTPBearer(auto_error=False)

_MESSAGES = {
    errors.INVALID_OR_EXPIRED_TOKEN: "Invalid or expired token",
    errors.ACCOUNT_INACTIVE: "This account is inactive",
}


def require_auth(request: Request,
                 creds: HTTPAuthorizationCredentials | None = Depends(_bearer)) -> UserPrincipal:
    if creds is None:
        raise errors.forbidden("Not authenticated", errors.INVALID_OR_EXPIRED_TOKEN)
    principal, code = validate_token(creds.credentials)
    if principal is None:
        raise errors.forbidden(_MESSAGES.get(code, "Invalid or expired token"),
                               code or errors.INVALID_OR_EXPIRED_TOKEN)
    request.state.user = principal
    request.state.token = creds.credentials
    return principal


def check_permission(slug: str):
    """Dependency factory: the caller must hold permission `slug`."""
    def _dep(request: Request, principal: UserPrincipal = Depends(require_auth)) -> UserPrincipal:
        if not principal.has_permission(slug):
            audit.write("rbac.permission_denied", "denied", request=request, actor=principal,
                        metadata={"path": request.url.path, "method": request.method,
                                  "required_permission": slug, "user_group": principal.group_name})
            raise errors.forbidden(f"missing_permission: requires {slug!r}", errors.UNAUTHORIZED)
        return principal
    return _dep


def check_any_permission(*slugs: str):
    """Dependency factory: the caller must hold at least one of `slugs` (an
    endpoint shared by two pages)."""
    def _dep(request: Request, principal: UserPrincipal = Depends(require_auth)) -> UserPrincipal:
        if not any(principal.has_permission(s) for s in slugs):
            audit.write("rbac.permission_denied", "denied", request=request, actor=principal,
                        metadata={"path": request.url.path, "method": request.method,
                                  "required_any": list(slugs), "user_group": principal.group_name})
            raise errors.forbidden(f"missing_permission: requires one of {list(slugs)}", errors.UNAUTHORIZED)
        return principal
    return _dep


def require_module(*keys: str):
    """Dependency factory: the caller must hold at least one of `keys`."""
    def _dep(request: Request, principal: UserPrincipal = Depends(require_auth)) -> UserPrincipal:
        if not any(principal.has_module(k) for k in keys):
            audit.write("rbac.module_denied", "denied", request=request, actor=principal,
                        metadata={"path": request.url.path, "required_modules": list(keys)})
            raise errors.forbidden(f"module not allocated: requires one of {list(keys)}",
                                   errors.MODULE_NOT_ALLOCATED)
        return principal
    return _dep


# ── Activity log ─────────────────────────────────────────────────────────────

_log_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="activity-log")


def _write_activity(user_id, username, method, path, status_code) -> None:
    try:
        from app.auth import repo as auth_repo
        auth_repo.log_activity(user_id, username, method, path, status_code)
    except Exception as e:  # noqa: BLE001 - never surfaces to the request
        logger.warning("activity log write failed: %s", e)


class ActivityLogRoute(APIRoute):
    """Logs every 2xx response of the routes it is attached to. The principal
    comes from request.state.user (set by require_auth, or by the login
    handler once the password checked out)."""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def logged(request: Request):
            response = await handler(request)
            if 200 <= response.status_code < 300:
                user = getattr(request.state, "user", None)
                _log_pool.submit(_write_activity, getattr(user, "user_id", None),
                                 getattr(user, "username", None), request.method,
                                 request.url.path, response.status_code)
            return response

        return logged
