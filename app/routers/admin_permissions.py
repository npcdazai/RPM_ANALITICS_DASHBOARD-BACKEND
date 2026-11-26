"""Legacy admin surface: groups (= roles) x permission matrix, users, audit.

Since migration 015 each route is gated by a permission (roles.*, users.*,
permissions.view, audit.view), the same ones the /api/auth/admin, /role and
/permission routers use. The Permissions matrix and Audit Log pages still
read these endpoints. A user's "group" here is their first role; full
multi-role management lives in /api/auth/role/assign.

Every write produces an audit row (`admin.group.*`, `admin.user.*`).
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field

from app.core import auth_cache
from app.auth.middleware import require_auth
from app.core.dependencies import require_permission, require_role  # noqa: F401
from app.core.password_policy import describe_policy, validate_password
from app.core.roles import Role, UserPrincipal
from app.core.security import hash_password
from app.repositories import app_users as users_repo
from app.repositories import audit as audit_repo
from app.repositories import groups as groups_repo
from app.services import audit
from app.services import users as users_service


router = APIRouter()

def _perm(key: str) -> list:
    return [Depends(require_permission(key))]


# ── Response models ─────────────────────────────────────────────────────────

class GroupOut(BaseModel):
    id: int
    name: str
    description: Optional[str] = None
    is_system: bool
    user_count: int


class PermissionOut(BaseModel):
    key: str
    label: str
    category: str
    sort_order: int


class MatrixCell(BaseModel):
    group_id: int
    permission_key: str


class UserOut(BaseModel):
    id: int
    username: str
    role: str
    group_id: Optional[int] = None
    group_name: Optional[str] = None
    disabled: bool


# ── Request models ──────────────────────────────────────────────────────────

class GroupIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    description: Optional[str] = Field(None, max_length=1000)


class GroupPermissionsIn(BaseModel):
    """Full replacement of a group's permission set."""
    keys: list[str]


class UserGroupIn(BaseModel):
    group_id: Optional[int] = None  # null → unassign


class UserCreateIn(BaseModel):
    username: str = Field(..., min_length=1, max_length=120)
    password: str = Field(..., min_length=8, max_length=200)
    role: str = Field("viewer")
    group_id: Optional[int] = None


class UserRoleIn(BaseModel):
    role: str


class UserPasswordIn(BaseModel):
    password: str = Field(..., min_length=8, max_length=200)


class UserDisabledIn(BaseModel):
    disabled: bool


# ── Routes ──────────────────────────────────────────────────────────────────

@router.get("/groups", response_model=list[GroupOut], dependencies=_perm("roles.view"))
def list_groups():
    return [
        GroupOut(
            id=r["id"],
            name=r["name"],
            description=r.get("description"),
            is_system=r["is_system"],
            user_count=r["user_count"],
        )
        for r in groups_repo.list_groups()
    ]


@router.post("/groups", response_model=GroupOut, dependencies=_perm("roles.create"))
def create_group(
    body: GroupIn,
    request: Request,
    principal: UserPrincipal = Depends(require_auth),
):
    # Uniqueness is enforced by the DB (UNIQUE name); catch the integrity
    # error upstream if two superadmins race.
    if groups_repo.find_group_by_name(body.name):
        raise HTTPException(status.HTTP_409_CONFLICT, "group name already exists")
    groups_repo.create_group(body.name, body.description, principal.username)
    row = groups_repo.find_group_by_name(body.name)
    audit.write(
        "admin.group.created",
        "ok",
        request=request,
        actor=principal,
        metadata={"group_name": body.name, "group_id": row["id"] if row else None},
    )
    # Re-read the full row so the response shape matches list/get.
    return _lookup_as_out(row["id"])


@router.patch("/groups/{group_id}", response_model=GroupOut, dependencies=_perm("roles.update"))
def update_group(
    group_id: int,
    body: GroupIn,
    request: Request,
    principal: UserPrincipal = Depends(require_auth),
):
    row = groups_repo.fetch_group(group_id)
    if not row:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "group not found")
    if row["is_system"] and row["name"] != body.name:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "cannot rename a system group",
        )
    affected = groups_repo.update_group(group_id, body.name, body.description)
    if affected == 0 and not row["is_system"]:
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "update failed")
    auth_cache.invalidate_all()  # group name is part of every member's cached state
    audit.write(
        "admin.group.updated",
        "ok",
        request=request,
        actor=principal,
        metadata={"group_id": group_id, "group_name": body.name},
    )
    return _lookup_as_out(group_id)


@router.delete("/groups/{group_id}", status_code=204, dependencies=_perm("roles.delete"))
def delete_group(
    group_id: int,
    request: Request,
    principal: UserPrincipal = Depends(require_auth),
):
    row = groups_repo.fetch_group(group_id)
    if not row:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "group not found")
    if row["is_system"]:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "cannot delete a system group")
    affected = groups_repo.delete_group(group_id)
    if affected == 0:
        # Most likely "still has users assigned".
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "group still has users assigned; reassign them first",
        )
    auth_cache.invalidate_all()
    audit.write(
        "admin.group.deleted",
        "ok",
        request=request,
        actor=principal,
        metadata={"group_id": group_id, "group_name": row["name"]},
    )


@router.get("/permissions", response_model=list[PermissionOut], dependencies=_perm("permissions.view"))
def list_permissions():
    return [PermissionOut(**r) for r in groups_repo.list_permissions()]


@router.get("/matrix", response_model=list[MatrixCell], dependencies=_perm("roles.view"))
def list_matrix():
    """Dense matrix as a sparse edge list — frontend reshapes to cells.
    Returned in the shape `[{group_id, permission_key}, ...]`."""
    return [MatrixCell(**r) for r in groups_repo.list_matrix()]


@router.put("/groups/{group_id}/permissions", dependencies=_perm("roles.update"))
def set_group_permissions(
    group_id: int,
    body: GroupPermissionsIn,
    request: Request,
    principal: UserPrincipal = Depends(require_auth),
):
    row = groups_repo.fetch_group(group_id)
    if not row:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "group not found")
    # Validate every key actually exists in the catalog — a typo would
    # silently create an orphan row otherwise.
    known = {p["key"] for p in groups_repo.list_permissions()}
    unknown = [k for k in body.keys if k not in known]
    if unknown:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"unknown permission key(s): {', '.join(sorted(unknown))}",
        )
    if row["name"].lower() == "admin":
        raise HTTPException(status.HTTP_409_CONFLICT, "The Admin role always holds every permission")
    mine = set(auth_cache.get_auth_state(principal.username)["permissions"])
    before = {c["permission_key"] for c in groups_repo.list_matrix() if c["group_id"] == group_id}
    beyond = sorted((set(body.keys) - before) - mine)
    if beyond:
        raise HTTPException(status.HTTP_403_FORBIDDEN,
                            f"cannot grant permissions you do not hold: {', '.join(beyond[:5])}")
    groups_repo.set_group_permissions(group_id, body.keys, principal.username)
    auth_cache.invalidate_all()  # every member's permission set changed
    audit.write(
        "admin.group.permissions_updated",
        "ok",
        request=request,
        actor=principal,
        metadata={
            "group_id": group_id,
            "group_name": row["name"],
            "permission_count": len(body.keys),
            "keys": sorted(body.keys),
        },
    )
    return {"ok": True, "group_id": group_id, "count": len(body.keys)}


@router.post("/users", response_model=UserOut, dependencies=_perm("users.create"))
def create_user(
    body: UserCreateIn,
    request: Request,
    principal: UserPrincipal = Depends(require_auth),
):
    """Create a new DB user. Password is hashed server-side (PBKDF2 — the
    plaintext never persists). Username is case-insensitive unique."""
    role_norm = body.role.strip().lower()
    if role_norm not in ("viewer", "admin", "superadmin"):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "role must be one of: viewer, admin, superadmin",
        )

    if users_repo.username_exists(body.username):
        raise HTTPException(
            status.HTTP_409_CONFLICT, f"username {body.username!r} already exists"
        )

    validate_password(body.password, username=body.username)

    if body.group_id is not None:
        target = groups_repo.fetch_group(body.group_id)
        if not target:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "group not found")

    from app.auth import repo as auth_repo
    from app.auth.modules import DEFAULT_MODULES
    from app.routers.auth_admin import assert_can_grant
    if body.group_id is not None:
        assert_can_grant(principal, [body.group_id])
    if role_norm == "superadmin" and principal.role < Role.SUPERADMIN:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "only a superadmin can create a superadmin")
    auth_repo.create_user(
        username=body.username, email=None, name=None, tier=role_norm,
        role_ids=[body.group_id] if body.group_id is not None else [],
        modules=list(DEFAULT_MODULES), created_by=principal.username,
        password_hash=hash_password(body.password),
    )
    auth_cache.invalidate_user(body.username)
    audit.write(
        "admin.user.created",
        "ok",
        request=request,
        actor=principal,
        metadata={
            "username": body.username,
            "role": role_norm,
            "group_id": body.group_id,
        },
    )
    # Re-read to return the full shape.
    for r in groups_repo.list_users():
        if r["username"].lower() == body.username.lower():
            return UserOut(
                id=r["id"],
                username=r["username"],
                role=r["role"],
                group_id=r.get("group_id"),
                group_name=r.get("group_name"),
                disabled=r.get("disabled_at") is not None,
            )
    raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "post-create lookup failed")


@router.get("/users", response_model=list[UserOut], dependencies=_perm("users.view"))
def list_users():
    out = []
    for r in groups_repo.list_users():
        out.append(UserOut(
            id=r["id"],
            username=r["username"],
            role=r["role"],
            group_id=r.get("group_id"),
            group_name=r.get("group_name"),
            disabled=r.get("disabled_at") is not None,
        ))
    return out


@router.patch("/users/{user_id}/group", dependencies=_perm("users.update"))
def set_user_group(
    user_id: int,
    body: UserGroupIn,
    request: Request,
    principal: UserPrincipal = Depends(require_auth),
):
    # Validate target group exists if non-null.
    if body.group_id is not None:
        target = groups_repo.fetch_group(body.group_id)
        if not target:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "group not found")
    from app.routers.auth_admin import assert_can_grant
    if body.group_id is not None:
        assert_can_grant(principal, [body.group_id])
    affected = groups_repo.set_user_group(user_id, body.group_id)
    if affected == 0:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "user not found")
    target_user = users_repo.fetch_by_id(user_id)
    if target_user:
        auth_cache.invalidate_user(target_user["username"])
    else:
        auth_cache.invalidate_all()
    audit.write(
        "admin.user.group_changed",
        "ok",
        request=request,
        actor=principal,
        metadata={"user_id": user_id, "group_id": body.group_id},
    )
    return {"ok": True, "user_id": user_id, "group_id": body.group_id}


# Tier changes (viewer/admin/superadmin) stay superadmin-only: the tier still
# gates /metrics and is not covered by the escalation guard on roles.
@router.patch("/users/{user_id}/role",
              dependencies=_perm("users.update") + [Depends(require_role(Role.SUPERADMIN))])
def set_user_role(
    user_id: int,
    body: UserRoleIn,
    request: Request,
    principal: UserPrincipal = Depends(require_auth),
):
    return users_service.change_role(
        user_id=user_id, raw_role=body.role, actor=principal, request=request,
    )


@router.patch("/users/{user_id}/password", dependencies=_perm("users.update"))
def reset_user_password(
    user_id: int,
    body: UserPasswordIn,
    request: Request,
    principal: UserPrincipal = Depends(require_auth),
):
    return users_service.reset_password(
        user_id=user_id, new_password=body.password, actor=principal, request=request,
    )


@router.patch("/users/{user_id}/disabled", dependencies=_perm("users.update"))
def set_user_disabled(
    user_id: int,
    body: UserDisabledIn,
    request: Request,
    principal: UserPrincipal = Depends(require_auth),
):
    return users_service.set_disabled(
        user_id=user_id, disabled=body.disabled, actor=principal, request=request,
    )


@router.post("/users/{user_id}/force-logout", dependencies=_perm("users.update"))
def force_logout_user(
    user_id: int,
    request: Request,
    principal: UserPrincipal = Depends(require_auth),
):
    """Instantly revoke every outstanding JWT for `user_id`. The user stays
    enabled — they just have to sign in again."""
    return users_service.force_logout(
        user_id=user_id, actor=principal, request=request,
    )


# ── Audit log viewer ────────────────────────────────────────────────────────

class AuditRowOut(BaseModel):
    id: int
    ts: str
    actor_username: Optional[str] = None
    actor_role: Optional[str] = None
    action: str
    outcome: str
    client_ip: Optional[str] = None
    metadata: Optional[dict] = None


@router.get("/audit", response_model=list[AuditRowOut], dependencies=_perm("audit.view"))
def list_audit(
    limit: int = 100,
    offset: int = 0,
    action_prefix: Optional[str] = None,
    actor: Optional[str] = None,
    outcome: Optional[str] = None,
    since: Optional[str] = None,
    before_ts: Optional[str] = None,
    before_id: Optional[int] = None,
):
    """Most recent audit rows, newest first. Filterable by action prefix
    (e.g. `admin.user.`), actor username, outcome, and a `since` timestamp.

    Pagination: pass `before_ts` + `before_id` (the `ts` and `id` of the last
    row already shown) for keyset paging. `offset` still works for older
    clients; it is ignored when the keyset pair is present.
    """
    if (before_ts is None) != (before_id is None):
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            "before_ts and before_id must be given together")
    rows = audit_repo.list_recent(
        limit=limit,
        offset=offset,
        action_prefix=action_prefix,
        actor=actor,
        outcome=outcome,
        since=since,
        before_ts=before_ts,
        before_id=before_id,
    )
    out: list[AuditRowOut] = []
    for r in rows:
        md = r.get("metadata")
        # psycopg2 returns jsonb as a dict already; tolerate str just in case.
        if isinstance(md, str):
            try:
                import json as _json
                md = _json.loads(md)
            except Exception:
                md = None
        out.append(AuditRowOut(
            id=r["id"],
            ts=r["ts"].isoformat() if hasattr(r["ts"], "isoformat") else str(r["ts"]),
            actor_username=r.get("actor_username"),
            actor_role=r.get("actor_role"),
            action=r["action"],
            outcome=r["outcome"],
            client_ip=r.get("client_ip"),
            metadata=md,
        ))
    return out


# ── Password policy (public to any authenticated caller) ────────────────────

@router.get("/password-policy")
def get_password_policy():
    """Rules the UI mirrors for inline validation. The server is still the
    only side that decides — client validation is a convenience, not a gate."""
    return describe_policy()


# ── helpers ─────────────────────────────────────────────────────────────────

def _lookup_as_out(group_id: int) -> GroupOut:
    """Re-read + wrap. Used by create/update to return the fully-shaped row."""
    for r in groups_repo.list_groups():
        if r["id"] == group_id:
            return GroupOut(
                id=r["id"],
                name=r["name"],
                description=r.get("description"),
                is_system=r["is_system"],
                user_count=r["user_count"],
            )
    raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "post-write lookup failed")


# ── Paged lists (shared contract: app/services/_paging.py) ───────────────────
# The list endpoints above keep returning bare lists for existing callers;
# the admin pages read these paged variants.

from app.services import _paging as PG  # noqa: E402

_USERS_SPEC = PG.TableSpec(
    sortable={"username": "x.username", "role": "x.role", "group_name": "x.group_name",
              "disabled": "x.disabled", "created_at": "x.created_at", "last_login_at": "x.last_login_at"},
    default_sort="username", default_dir="asc", tiebreak="x._id",
    search=("x.username", "x.role", "x.group_name"))

_AUDIT_SPEC = PG.TableSpec(
    sortable={"ts": "x.ts", "action": "x.action", "actor_username": "x.actor_username",
              "outcome": "x.outcome", "client_ip": "x.client_ip"},
    default_sort="ts", default_dir="desc", tiebreak="x._id",          # list_recent: ts DESC, id DESC
    search=("x.action", "x.actor_username", "x.outcome", "x.client_ip", "x.metadata"))


@router.get("/users/page", dependencies=_perm("users.view"))
def page_users(request: Request):
    """Users, one page: page, page_size (10|25|50|100), sort, dir, q.
    → {rows:[{id, username, role, group_id, group_name, disabled, …}], total, page, …}"""
    out = groups_repo.page_users(_USERS_SPEC, PG.parse(request.query_params, _USERS_SPEC))
    out["rows"] = [{k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in r.items()}
                   for r in out["rows"]]
    return out


@router.get("/audit/page", dependencies=_perm("audit.view"))
def page_audit(request: Request, action_prefix: Optional[str] = None, actor: Optional[str] = None,
               outcome: Optional[str] = None, since: Optional[str] = None):
    """Audit log, one page, with a total. Filters as /audit; paging contract as
    the other tables (page, page_size, sort, dir, q)."""
    import json as _json
    out = audit_repo.page(_AUDIT_SPEC, PG.parse(request.query_params, _AUDIT_SPEC),
                          action_prefix=action_prefix or None, actor=actor or None,
                          outcome=outcome or None, since=since or None)
    rows = []
    for r in out["rows"]:
        md = r.get("metadata")
        if isinstance(md, str):
            try:
                md = _json.loads(md)
            except ValueError:
                md = None
        rows.append({"id": r["id"], "_id": r["_id"],
                     "ts": r["ts"].isoformat() if hasattr(r["ts"], "isoformat") else str(r["ts"]),
                     "actor_username": r.get("actor_username"), "actor_role": r.get("actor_role"),
                     "action": r["action"], "outcome": r["outcome"], "client_ip": r.get("client_ip"),
                     "metadata": md})
    out["rows"] = rows
    return out
