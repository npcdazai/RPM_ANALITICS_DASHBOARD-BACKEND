"""Authentication — login and token verification.

This router is public; every other router is mounted behind `require_role`
(POR Track 1 Phase A1). `require_auth` here is the "just logged in"
dependency used by `/me` and consumed by `require_role` upstream.
"""

import logging

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel

from app.core.config import JWT_EXPIRE_HOURS
from app.core.roles import UserPrincipal
from app.core.security import (
    AUTH_CONFIGURED,
    authenticate,
    authenticate_token,
    create_access_token,
)
from app.services import audit

logger = logging.getLogger("rpm.auth")
router = APIRouter()

# auto_error=False so a missing header produces our 401 (with WWW-Authenticate)
# rather than FastAPI's bare 403.
_bearer = HTTPBearer(auto_error=False)

if not AUTH_CONFIGURED:
    logger.error(
        "AUTH_USERNAME / AUTH_PASSWORD are not set in backend/.env — "
        "env-based auth fallback is disabled. Logins only succeed against "
        "qcm.app_users (migrations/001_create_app_users.sql)."
    )


class LoginRequest(BaseModel):
    username: str
    password: str


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int
    username: str
    role: str                 # "viewer" | "admin" | "superadmin"
    group: str | None = None  # "Finance", "Operations", … or None if unassigned
    permissions: list[str] = []  # dashboard-page keys; empty = no sidebar items


def require_auth(
    request: Request,
    creds: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> UserPrincipal:
    """Dependency guarding every data router. Returns the `UserPrincipal`
    so downstream `require_role` can compare against the minimum.

    The actual token validation lives in `authenticate_token`
    (app/core/security.py), which is the single call site for every
    auth path — bearer here and the SSE query-token path in events.py.

    Stashes the principal on `request.state.user` so the request-logging
    middleware can tag each log line with the caller after the response
    has been built.
    """
    if creds is None:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )
    principal = authenticate_token(creds.credentials)
    if principal is None:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "Invalid or expired token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    request.state.user = principal
    return principal


@router.post("/login", response_model=TokenResponse)
def login(body: LoginRequest, request: Request):
    # Attempt either path first — the env fallback itself handles the "not
    # configured" case internally. If BOTH DB and env are unusable, the
    # authenticate() call returns None and we 401, which is the right answer.
    principal = authenticate(body.username, body.password)
    if principal is None:
        logger.warning("Failed login attempt for username=%r", body.username)
        audit.write(
            "auth.login_failure",
            "failure",
            request=request,
            actor_username=body.username,
        )
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED, "Invalid username or password"
        )
    token, expires_in = create_access_token(principal)
    audit.write(
        "auth.login_success",
        "ok",
        request=request,
        actor=principal,
    )
    return TokenResponse(
        access_token=token,
        expires_in=expires_in,
        username=principal.username,
        role=principal.role_label,
        group=principal.group_name,
        permissions=sorted(principal.permissions),
    )


@router.get("/me")
def me(principal: UserPrincipal = Depends(require_auth)):
    """Used by the frontend on boot to confirm a stored token is still valid,
    and to learn the role + group + permissions. Permissions are re-read
    from the DB per call so a matrix edit takes effect without re-login."""
    return {
        "username": principal.username,
        "role": principal.role_label,
        "group": principal.group_name,
        "permissions": sorted(principal.permissions),
        "expires_hours": JWT_EXPIRE_HOURS,
    }
