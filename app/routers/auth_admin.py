"""/api/auth/admin: user administration, gated per route by permission.

    POST /create-user                  users.create   invite + email a set-password link
    GET  /users                        users.view     search + pagination
    GET  /users/{id}                   users.view
    PUT  /users/{id}                   users.update   name / email / status
    POST /users/{id}/force-logout      users.update
    POST /users/{id}/reset-password    users.update   email a reset link
    GET  /modules                      users.view     module catalogue
    PUT  /users/{id}/modules           users.update   replace the user's modules

Escalation guard: an admin can only hand out roles whose permissions they
hold themselves (also enforced by /role/assign).
"""
from __future__ import annotations

import re
from typing import Optional

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from app.auth import errors, flows
from app.auth import repo as auth_repo
from app.auth.middleware import ActivityLogRoute, check_permission
from app.auth.modules import DEFAULT_MODULES, MODULES, sanitize_modules, unknown_modules
from app.core import auth_cache
from app.core.roles import UserPrincipal
from app.services import _paging as PG
from app.services import audit

router = APIRouter(route_class=ActivityLogRoute)

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def normalize_email(raw: str) -> str:
    email = (raw or "").strip().lower()
    if not _EMAIL_RE.match(email) or len(email) > 320:
        raise errors.unprocessable("A valid email address is required", "INVALID_EMAIL")
    return email


def _user_or_404(user_id: int) -> dict:
    user = auth_repo.load_user("u.id = %(id)s", {"id": user_id})
    if not user:
        raise errors.not_found("User not found", "USER_NOT_FOUND")
    return user


def assert_can_grant(principal: UserPrincipal, role_ids: list[int]) -> None:
    """422 for unknown role ids; 403 UNAUTHORIZED when a role carries a
    permission the caller does not hold (no privilege escalation)."""
    ids = [int(i) for i in role_ids]
    known = auth_repo.existing_role_ids(ids)
    missing = sorted(set(ids) - known)
    if missing:
        raise errors.unprocessable(f"Unknown role ids: {missing}", "UNKNOWN_ROLES")
    mine = set(auth_cache.get_auth_state(principal.username)["permissions"])
    for rid in known:
        role = auth_repo.get_role(rid)
        extra = sorted({p["slug"] for p in role["permissions"]} - mine)
        if extra:
            raise errors.forbidden(f"You cannot grant role {role['name']!r}: it includes permissions "
                                   f"you do not hold ({', '.join(extra[:5])}{'…' if len(extra) > 5 else ''})",
                                   errors.UNAUTHORIZED)


def assert_admin_survives(user: dict, *, removing_admin_role: bool = False, deactivating: bool = False) -> None:
    """Refuse a change that would leave no active user holding the Admin role."""
    holds_admin = any((r.get("name") or "").lower() == auth_repo.ADMIN_ROLE.lower() for r in user["roles"])
    if holds_admin and user["status"] == "Active" and (removing_admin_role or deactivating):
        if auth_repo.count_active_admins(exclude_user_id=user["id"]) == 0:
            raise errors.conflict("This is the last active Admin; assign Admin to someone else first",
                                  "LAST_ADMIN")


# ── Create ───────────────────────────────────────────────────────────────────

class CreateUserIn(BaseModel):
    email: str = Field(..., max_length=320)
    name: Optional[str] = Field(None, max_length=200)
    username: Optional[str] = Field(None, max_length=120)
    roleIds: list[int] = Field(default_factory=list)
    modules: Optional[list[str]] = None


@router.post("/create-user", status_code=201)
def create_user(body: CreateUserIn, request: Request,
                principal: UserPrincipal = Depends(check_permission("users.create"))):
    email = normalize_email(body.email)
    username = (body.username or email).strip().lower()
    if not username or len(username) > 120:
        raise errors.unprocessable("Invalid username", "INVALID_USERNAME")
    if auth_repo.email_taken(email) or auth_repo.username_taken(username):
        raise errors.conflict("A user with that email or username already exists", "EMAIL_TAKEN")
    if body.modules is not None and unknown_modules(body.modules):
        raise errors.unprocessable(f"Unknown modules: {unknown_modules(body.modules)}", "UNKNOWN_MODULES")
    assert_can_grant(principal, body.roleIds)
    modules = sanitize_modules(body.modules) if body.modules is not None else list(DEFAULT_MODULES)
    uid = auth_repo.create_user(username=username, email=email, name=(body.name or "").strip() or None,
                                tier="viewer", role_ids=body.roleIds, modules=modules,
                                created_by=principal.username)
    user = auth_repo.load_user("u.id = %(id)s", {"id": uid})
    link, sent = flows.issue_set_password(user)
    audit.write("admin.user.created", "ok", request=request, actor=principal,
                metadata={"user_id": uid, "username": username, "role_ids": body.roleIds,
                          "modules": modules, "email_sent": sent})
    out = {"user": auth_repo.public_user(user), "email_sent": sent}
    if not sent:
        out["set_password_link"] = link     # dev fallback: hand the link to the admin
    return out


# ── Read ─────────────────────────────────────────────────────────────────────

_USERS_SPEC = PG.TableSpec(
    sortable={"username": "x.username", "email": "x.email", "name": "x.name", "status": "x.status",
              "roles": "x.roles_text", "created_at": "x.created_at", "last_login_at": "x.last_login_at"},
    default_sort="username", default_dir="asc", tiebreak="x._id",
    search=("x.username", "x.email", "x.name", "x.roles_text", "x.status"))


@router.get("/users")
def list_users(request: Request, _: UserPrincipal = Depends(check_permission("users.view"))):
    """page, page_size (10|25|50|100), sort, dir, q (alias: search)."""
    params = dict(request.query_params)
    if "search" in params and "q" not in params:
        params["q"] = params.pop("search")
    out = PG.paged_query(auth_repo.USERS_BASE_SQL, {}, _USERS_SPEC, PG.parse(params, _USERS_SPEC))
    out["rows"] = [{k: auth_repo._iso(v) for k, v in r.items()} for r in out["rows"]]
    return out


@router.get("/users/{user_id}")
def get_user(user_id: int, _: UserPrincipal = Depends(check_permission("users.view"))):
    return {"user": auth_repo.public_user(_user_or_404(user_id))}


# ── Update ───────────────────────────────────────────────────────────────────

class UpdateUserIn(BaseModel):
    name: Optional[str] = Field(None, max_length=200)
    email: Optional[str] = Field(None, max_length=320)
    status: Optional[str] = None          # "Active" | "Inactive"


@router.put("/users/{user_id}")
def update_user(user_id: int, body: UpdateUserIn, request: Request,
                principal: UserPrincipal = Depends(check_permission("users.update"))):
    user = _user_or_404(user_id)
    changes = {}
    if body.name is not None:
        changes["name"] = body.name.strip() or None
    if body.email is not None:
        email = normalize_email(body.email)
        if auth_repo.email_taken(email, user_id):
            raise errors.conflict("That email is already in use", "EMAIL_TAKEN")
        changes["email"] = email
    if changes:
        auth_repo.update_profile(user_id, **changes)
    if body.status is not None:
        if body.status not in ("Active", "Inactive"):
            raise errors.unprocessable("status must be 'Active' or 'Inactive'", "INVALID_STATUS")
        if body.status == "Inactive":
            if user_id == principal.user_id:
                raise errors.conflict("You cannot deactivate your own account", "CANNOT_DEACTIVATE_SELF")
            assert_admin_survives(user, deactivating=True)
        if body.status != user["status"]:
            auth_repo.set_active(user_id, body.status == "Active")
    auth_cache.invalidate_user(user["username"])
    audit.write("admin.user.updated", "ok", request=request, actor=principal,
                metadata={"user_id": user_id, "fields": sorted(changes), "status": body.status})
    return {"user": auth_repo.public_user(_user_or_404(user_id))}


@router.post("/users/{user_id}/force-logout")
def force_logout(user_id: int, request: Request,
                 principal: UserPrincipal = Depends(check_permission("users.update"))):
    user = _user_or_404(user_id)
    auth_repo.force_logout(user_id)
    auth_cache.invalidate_user(user["username"])
    audit.write("admin.user.force_logout", "ok", request=request, actor=principal,
                metadata={"user_id": user_id, "username": user["username"]})
    return {"ok": True}


@router.post("/users/{user_id}/reset-password")
def admin_reset_password(user_id: int, request: Request,
                         principal: UserPrincipal = Depends(check_permission("users.update"))):
    """Email a one-time reset link. The current password keeps working until
    the link is used. Without SMTP (or with no email on file) the link is
    returned to the admin."""
    user = _user_or_404(user_id)
    link, sent = flows.issue_reset_password(user)
    audit.write("admin.user.password_reset_link", "ok", request=request, actor=principal,
                metadata={"user_id": user_id, "email_sent": sent})
    out = {"ok": True, "email_sent": sent}
    if not sent:
        out["reset_link"] = link
    return out


# ── Modules ──────────────────────────────────────────────────────────────────

@router.get("/modules")
def list_modules(_: UserPrincipal = Depends(check_permission("users.view"))):
    return {"modules": MODULES, "default": list(DEFAULT_MODULES)}


class ModulesIn(BaseModel):
    modules: list[str]


@router.put("/users/{user_id}/modules")
def set_modules(user_id: int, body: ModulesIn, request: Request,
                principal: UserPrincipal = Depends(check_permission("users.update"))):
    bad = unknown_modules(body.modules)
    if bad:
        raise errors.unprocessable(f"Unknown modules: {bad}", "UNKNOWN_MODULES")
    user = _user_or_404(user_id)
    modules = sanitize_modules(body.modules)
    auth_repo.replace_user_modules(user_id, modules)
    auth_cache.invalidate_user(user["username"])
    audit.write("admin.user.modules_changed", "ok", request=request, actor=principal,
                metadata={"user_id": user_id, "old": user["modules"], "new": modules})
    return {"user": auth_repo.public_user(_user_or_404(user_id))}
