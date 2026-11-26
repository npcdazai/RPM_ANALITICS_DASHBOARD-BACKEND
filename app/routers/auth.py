"""/api/auth: login, account flows and the current user.

Public:        POST /login, /set-password, /forgot-password, /reset-password
Authenticated: GET /me, POST /logout, PUT /update (users.update)

Every route writes an activity_logs row on a 2xx response (ActivityLogRoute).
`require_auth` is re-exported here for the routers that import it from this
module.
"""
from __future__ import annotations

import logging
from typing import Optional

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from app.auth import errors, flows, tokens
from app.auth import repo as auth_repo
from app.auth.middleware import ActivityLogRoute, check_permission, require_auth  # noqa: F401
from app.core import auth_cache
from app.core.config import JWT_EXPIRE_HOURS
from app.core.roles import UserPrincipal
from app.core.security import AUTH_CONFIGURED, authenticate_login, create_access_token, end_session
from app.services import audit

logger = logging.getLogger("rpm.auth")
router = APIRouter(route_class=ActivityLogRoute)

if not AUTH_CONFIGURED:
    logger.info("AUTH_USERNAME / AUTH_PASSWORD not set: logins use qcm.app_users only.")


def _client_ip(request: Request) -> Optional[str]:
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        return fwd.split(",", 1)[0].strip() or None
    return request.client.host if request.client else None


def session_payload(principal: UserPrincipal) -> dict:
    """{user, roles, permissions, modules} plus the flat legacy fields
    (username, role, group) older frontend builds read."""
    user = auth_repo.public_user(auth_repo.get_user(principal.user_id)) if principal.user_id else None
    if user is None:
        user = {"id": None, "username": principal.username, "email": principal.email,
                "name": principal.name, "status": "Active", "roles": [], "modules": None}
    else:
        user = {k: v for k, v in user.items() if k != "permissions"}
    return {
        "user": user,
        "username": principal.username,
        "role": principal.role_label,
        "group": principal.group_name,
        "roles": user.get("roles") or [{"id": None, "name": r} for r in principal.roles],
        "permissions": sorted(principal.permissions),
        "modules": sorted(principal.modules) if principal.modules is not None else None,
    }


# ── Public ───────────────────────────────────────────────────────────────────

class LoginRequest(BaseModel):
    email: Optional[str] = Field(None, max_length=320)
    username: Optional[str] = Field(None, max_length=320)
    password: str = Field(..., max_length=200)


@router.post("/login")
def login(body: LoginRequest, request: Request):
    identifier = (body.email or body.username or "").strip()
    principal, code = authenticate_login(identifier, body.password)
    if principal is None:
        audit.write("auth.login_failure", "failure", request=request, actor_username=identifier[:120],
                    metadata={"code": code})
        if code == errors.ACCOUNT_INACTIVE:
            raise errors.forbidden("This account is inactive", errors.ACCOUNT_INACTIVE)
        raise errors.AuthError(401, "Invalid email/username or password", errors.INVALID_CREDENTIALS)
    token, expires_in = create_access_token(principal, client_ip=_client_ip(request),
                                            user_agent=request.headers.get("user-agent"))
    request.state.user = principal
    audit.write("auth.login_success", "ok", request=request, actor=principal)
    return {"access_token": token, "token_type": "bearer", "expires_in": expires_in,
            **session_payload(principal)}


class PasswordWithToken(BaseModel):
    token: str = Field(..., min_length=10, max_length=4000)
    password: str = Field(..., max_length=200)


@router.post("/set-password")
def set_password(body: PasswordWithToken, request: Request):
    user = flows.redeem(body.token, tokens.SET_PASSWORD, body.password)
    audit.write("auth.password_set", "ok", request=request, actor_username=user["username"])
    return {"ok": True, "detail": "Password set. You can sign in now."}


@router.post("/reset-password")
def reset_password(body: PasswordWithToken, request: Request):
    user = flows.redeem(body.token, tokens.RESET_PASSWORD, body.password)
    audit.write("auth.password_reset", "ok", request=request, actor_username=user["username"])
    return {"ok": True, "detail": "Password changed. You can sign in now."}


class ForgotRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=320)


_FORGOT_REPLY = {"ok": True, "detail": "If an active account uses that email, a reset link has been sent."}


@router.post("/forgot-password")
def forgot_password(body: ForgotRequest, request: Request):
    """Same reply whether or not the account exists (no account probing).
    Without SMTP the link only goes to the server log, never to the caller."""
    user = auth_repo.find_by_email(body.email.strip())
    if user and user["status"] == "Active" and user.get("email"):
        full = auth_repo.load_user("u.id = %(id)s", {"id": user["id"]})
        flows.issue_reset_password(full)
        audit.write("auth.password_reset_requested", "ok", request=request, actor_username=user["username"])
    return _FORGOT_REPLY


# ── Authenticated ────────────────────────────────────────────────────────────

@router.get("/me")
def me(principal: UserPrincipal = Depends(require_auth)):
    """User, roles, permissions and modules, read fresh per call, so an
    admin's change applies without a re-login."""
    return {**session_payload(principal), "expires_hours": JWT_EXPIRE_HOURS}


@router.post("/logout")
def logout(request: Request, principal: UserPrincipal = Depends(require_auth)):
    end_session(request.state.token, principal.username)
    audit.write("auth.logout", "ok", request=request, actor=principal)
    return {"ok": True}


class UpdateSelf(BaseModel):
    name: Optional[str] = Field(None, max_length=200)
    email: Optional[str] = Field(None, max_length=320)
    current_password: Optional[str] = Field(None, max_length=200)
    new_password: Optional[str] = Field(None, max_length=200)


@router.put("/update")
def update_self(body: UpdateSelf, request: Request,
                principal: UserPrincipal = Depends(check_permission("users.update"))):
    """Update the caller's own profile; a password change needs the current one."""
    if principal.user_id is None:
        raise errors.unprocessable("The environment admin has no editable profile", "NO_PROFILE")
    from app.auth.password import hash_password, verify_password
    from app.routers.auth_admin import normalize_email
    changes = {}
    if body.name is not None:
        changes["name"] = body.name.strip() or None
    if body.email is not None:
        email = normalize_email(body.email)
        if auth_repo.email_taken(email, principal.user_id):
            raise errors.conflict("That email is already in use", "EMAIL_TAKEN")
        changes["email"] = email
    if changes:
        auth_repo.update_profile(principal.user_id, **changes)
    if body.new_password:
        row = auth_repo.load_user("u.id = %(id)s", {"id": principal.user_id}, with_password=True)
        if not verify_password(body.current_password or "", row.get("password_hash")):
            raise errors.forbidden("Current password is incorrect", errors.INVALID_CREDENTIALS)
        flows.check_password(body.new_password, principal.username)
        auth_repo.set_password(principal.user_id, hash_password(body.new_password))
    auth_cache.invalidate_user(principal.username)
    audit.write("auth.profile_updated", "ok", request=request, actor=principal,
                metadata={"fields": sorted(changes) + (["password"] if body.new_password else [])})
    out = {"ok": True, "user": auth_repo.public_user(auth_repo.get_user(principal.user_id))}
    if body.new_password:
        out["detail"] = "Password changed: sign in again."
    return out
