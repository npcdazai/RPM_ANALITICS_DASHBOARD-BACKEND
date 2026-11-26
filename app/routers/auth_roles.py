"""/api/auth/role: roles (qcm.groups) and their permission sets.

    GET    /              roles.view    roles with permissions attached
    GET    /{id}          roles.view
    POST   /create        roles.create  {name, description, permissionIds[]}
    PUT    /update/{id}   roles.update  permissions replaced in one transaction
    DELETE /delete/{id}   roles.delete  409 ROLE_IN_USE while any user holds it
    POST   /assign        users.update  {userId, roleIds[]} replaces the user's roles

permissionIds accepts numeric permission ids or slugs. The Admin role always
holds every permission (the seed re-grants it), so its permission set and
name are read-only here. Other system roles can be re-permissioned but not
renamed or deleted.
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from app.auth import errors
from app.auth import repo as auth_repo
from app.auth.middleware import ActivityLogRoute, check_permission
from app.core import auth_cache
from app.core.roles import UserPrincipal
from app.routers.auth_admin import assert_admin_survives, assert_can_grant
from app.services import audit

router = APIRouter(route_class=ActivityLogRoute)


def _role_or_404(role_id: int) -> dict:
    role = auth_repo.get_role(role_id)
    if not role:
        raise errors.not_found("Role not found", "ROLE_NOT_FOUND")
    return role


def _is_admin(role: dict) -> bool:
    return (role.get("name") or "").lower() == auth_repo.ADMIN_ROLE.lower()


def _resolve(principal: UserPrincipal, ids: list) -> list[str]:
    slugs, unknown = auth_repo.resolve_permissions(ids)
    if unknown:
        raise errors.unprocessable(f"Unknown permission ids: {unknown[:10]}", "UNKNOWN_PERMISSIONS")
    mine = set(auth_cache.get_auth_state(principal.username)["permissions"])
    extra = sorted(set(slugs) - mine)
    if extra:
        raise errors.forbidden(f"You cannot grant permissions you do not hold: {extra[:5]}",
                               errors.UNAUTHORIZED)
    return slugs


@router.get("/")
def list_roles(_: UserPrincipal = Depends(check_permission("roles.view"))):
    return {"roles": auth_repo.list_roles()}


@router.get("/{role_id}")
def get_role(role_id: int, _: UserPrincipal = Depends(check_permission("roles.view"))):
    return {"role": _role_or_404(role_id)}


class RoleCreateIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    description: Optional[str] = Field(None, max_length=1000)
    permissionIds: list = Field(default_factory=list)


@router.post("/create", status_code=201)
def create_role(body: RoleCreateIn, request: Request,
                principal: UserPrincipal = Depends(check_permission("roles.create"))):
    name = body.name.strip()
    if not name:
        raise errors.unprocessable("Role name is required", "INVALID_NAME")
    if auth_repo.role_name_taken(name):
        raise errors.conflict(f"A role named {name!r} already exists", "ROLE_NAME_TAKEN")
    slugs = _resolve(principal, body.permissionIds)
    rid = auth_repo.create_role(name, (body.description or "").strip() or None, slugs, principal.username)
    audit.write("admin.role.created", "ok", request=request, actor=principal,
                metadata={"role_id": rid, "name": name, "permissions": slugs})
    return {"role": auth_repo.get_role(rid)}


class RoleUpdateIn(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=120)
    description: Optional[str] = Field(None, max_length=1000)
    permissionIds: Optional[list] = None


@router.put("/update/{role_id}")
def update_role(role_id: int, body: RoleUpdateIn, request: Request,
                principal: UserPrincipal = Depends(check_permission("roles.update"))):
    role = _role_or_404(role_id)
    kwargs = {}
    if body.name is not None and body.name.strip() != role["name"]:
        if role["is_system"]:
            raise errors.conflict("System roles cannot be renamed", "ROLE_IS_SYSTEM")
        if auth_repo.role_name_taken(body.name.strip(), exclude_id=role_id):
            raise errors.conflict(f"A role named {body.name.strip()!r} already exists", "ROLE_NAME_TAKEN")
        kwargs["name"] = body.name.strip()
    if body.description is not None:
        kwargs["description"] = body.description.strip() or None
    slugs = None
    if body.permissionIds is not None:
        if _is_admin(role):
            raise errors.conflict("The Admin role always holds every permission", "ROLE_IS_SYSTEM")
        slugs = _resolve(principal, body.permissionIds)
    auth_repo.update_role(role_id, keys=slugs, by=principal.username, **kwargs)
    auth_cache.invalidate_all()          # every holder's permission set may change
    audit.write("admin.role.updated", "ok", request=request, actor=principal,
                metadata={"role_id": role_id, "fields": sorted(kwargs),
                          "permissions": slugs if slugs is not None else "unchanged"})
    return {"role": auth_repo.get_role(role_id)}


@router.delete("/delete/{role_id}")
def delete_role(role_id: int, request: Request,
                principal: UserPrincipal = Depends(check_permission("roles.delete"))):
    role = _role_or_404(role_id)
    if role["is_system"]:
        raise errors.conflict("System roles cannot be deleted", "ROLE_IS_SYSTEM")
    if auth_repo.role_in_use(role_id) or not auth_repo.delete_role(role_id):
        raise errors.conflict("This role is assigned to users; unassign it first", "ROLE_IN_USE")
    auth_cache.invalidate_all()
    audit.write("admin.role.deleted", "ok", request=request, actor=principal,
                metadata={"role_id": role_id, "name": role["name"]})
    return {"ok": True}


class AssignIn(BaseModel):
    userId: int
    roleIds: list[int] = Field(default_factory=list)


@router.post("/assign")
def assign_roles(body: AssignIn, request: Request,
                 principal: UserPrincipal = Depends(check_permission("users.update"))):
    user = auth_repo.load_user("u.id = %(id)s", {"id": body.userId})
    if not user:
        raise errors.not_found("User not found", "USER_NOT_FOUND")
    current = {r["id"] for r in user["roles"]}
    added = sorted(set(body.roleIds) - current)
    assert_can_grant(principal, added)   # only newly granted roles need the check
    admin_id = auth_repo.admin_role_id()
    assert_admin_survives(user, removing_admin_role=admin_id in current and admin_id not in body.roleIds)
    auth_repo.replace_user_roles(body.userId, body.roleIds, principal.username)
    auth_cache.invalidate_user(user["username"])
    audit.write("admin.user.roles_changed", "ok", request=request, actor=principal,
                metadata={"user_id": body.userId, "old": sorted(current), "new": sorted(set(body.roleIds))})
    return {"user": auth_repo.public_user(auth_repo.get_user(body.userId))}
