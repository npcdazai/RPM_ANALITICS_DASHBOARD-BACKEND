"""/api/auth/permission: the permission catalogue.

    GET    /        permissions.view
    GET    /{id}    permissions.view
    POST   /        permissions.manage   {slug, name, description?, category?}
    PUT    /{id}    permissions.manage   name / description / category (slug is immutable)
    DELETE /{id}    permissions.manage   custom permissions only

Permissions in the code catalogue (app/auth/seed.py PERMISSIONS) are what
routes check, so they cannot be deleted here (409 PERMISSION_IN_CATALOGUE)
and the seed would re-create them anyway. A new permission is granted to the
Admin role at once.
"""
from __future__ import annotations

import re
from typing import Optional

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from app.auth import errors
from app.auth import repo as auth_repo
from app.auth.middleware import ActivityLogRoute, check_permission
from app.auth.seed import PERMISSION_SLUGS
from app.core import auth_cache
from app.core.roles import UserPrincipal
from app.services import audit

router = APIRouter(route_class=ActivityLogRoute)

_SLUG_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z0-9_]+)+$")


def _perm_or_404(perm_id: int) -> dict:
    p = auth_repo.get_permission(perm_id)
    if not p:
        raise errors.not_found("Permission not found", "PERMISSION_NOT_FOUND")
    return {**p, "in_catalogue": p["slug"] in PERMISSION_SLUGS}


@router.get("/")
def list_permissions(_: UserPrincipal = Depends(check_permission("permissions.view"))):
    return {"permissions": [{**p, "in_catalogue": p["slug"] in PERMISSION_SLUGS}
                            for p in auth_repo.list_permissions()]}


@router.get("/{perm_id}")
def get_permission(perm_id: int, _: UserPrincipal = Depends(check_permission("permissions.view"))):
    return {"permission": _perm_or_404(perm_id)}


class PermissionIn(BaseModel):
    slug: str = Field(..., min_length=3, max_length=120)
    name: str = Field(..., min_length=1, max_length=200)
    description: Optional[str] = Field(None, max_length=1000)
    category: Optional[str] = Field(None, max_length=120)


@router.post("/", status_code=201)
def create_permission(body: PermissionIn, request: Request,
                      principal: UserPrincipal = Depends(check_permission("permissions.manage"))):
    slug = body.slug.strip().lower()
    if not _SLUG_RE.match(slug):
        raise errors.unprocessable("slug must look like 'resource.action' (lowercase, dots)", "INVALID_SLUG")
    if auth_repo.permission_slug_taken(slug):
        raise errors.conflict(f"Permission {slug!r} already exists", "PERMISSION_SLUG_TAKEN")
    pid = auth_repo.create_permission(slug, body.name.strip(), (body.description or "").strip() or None,
                                      (body.category or "Custom").strip() or "Custom", principal.username)
    auth_cache.invalidate_all()
    audit.write("admin.permission.created", "ok", request=request, actor=principal, metadata={"slug": slug})
    return {"permission": _perm_or_404(pid)}


class PermissionUpdateIn(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=200)
    description: Optional[str] = Field(None, max_length=1000)
    category: Optional[str] = Field(None, min_length=1, max_length=120)


@router.put("/{perm_id}")
def update_permission(perm_id: int, body: PermissionUpdateIn, request: Request,
                      principal: UserPrincipal = Depends(check_permission("permissions.manage"))):
    _perm_or_404(perm_id)
    kwargs = {k: (v.strip() if isinstance(v, str) else v) for k, v in
              (("name", body.name), ("description", body.description), ("category", body.category))
              if v is not None}
    auth_repo.update_permission(perm_id, **kwargs)
    audit.write("admin.permission.updated", "ok", request=request, actor=principal,
                metadata={"permission_id": perm_id, "fields": sorted(kwargs)})
    return {"permission": _perm_or_404(perm_id)}


@router.delete("/{perm_id}")
def delete_permission(perm_id: int, request: Request,
                      principal: UserPrincipal = Depends(check_permission("permissions.manage"))):
    p = _perm_or_404(perm_id)
    if p["in_catalogue"]:
        raise errors.conflict("Built-in permissions are checked by the code and cannot be deleted",
                              "PERMISSION_IN_CATALOGUE")
    auth_repo.delete_permission(perm_id)      # role grants cascade
    auth_cache.invalidate_all()
    audit.write("admin.permission.deleted", "ok", request=request, actor=principal,
                metadata={"slug": p["slug"]})
    return {"ok": True}
