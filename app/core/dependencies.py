"""FastAPI dependencies for auth + role gating (POR Track 1 Phase A1).

Single source of truth for `require_role` and the shared bearer extractor.
Routers import `require_role(Role.X)` and pass it to their mount in
`app/main.py` or to specific route decorators that need a stricter gate.

`require_auth` lives in `app/routers/auth.py` and remains the "just make
sure they're logged in" dependency for routers that don't care about role —
today that is `/api/auth/me` only. Every data router gates by role.
"""
from __future__ import annotations

from fastapi import Depends, HTTPException, Request, status

from app.core.roles import Role, UserPrincipal
from app.routers.auth import require_auth
from app.services import audit


def require_permission(key: str):
    """Factory: return a FastAPI dependency that asserts the caller's group
    grants `key`. 403 on missing permission, 401 from `require_auth` on
    missing/invalid token.

    Pair this with `require_role` only when both axes genuinely matter —
    the role tier governs admin surfaces (edit the matrix, manage users);
    this permission check governs dashboard-page access. Most data routes
    need `require_permission` and NOT `require_role`.

    Writes an `rbac.permission_denied` audit row so forensic queries can
    answer "who tried to open X and lacked permission".
    """
    def _dep(
        request: Request,
        principal: UserPrincipal = Depends(require_auth),
    ) -> UserPrincipal:
        if not principal.has_permission(key):
            audit.write(
                "rbac.permission_denied",
                "denied",
                request=request,
                actor=principal,
                metadata={
                    "path": request.url.path,
                    "method": request.method,
                    "required_permission": key,
                    "user_group": principal.group_name,
                },
            )
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                f"missing_permission: requires {key!r}",
            )
        return principal
    return _dep


def require_role(minimum: Role):
    """Factory: return a FastAPI dependency that asserts the caller's role
    meets `minimum`. 403 on insufficient role, 401 from `require_auth` on
    missing/invalid token.

    Usage:
        @router.get("/users/export",
                    dependencies=[Depends(require_role(Role.ADMIN))])
        def export_users(...): ...

        # Or at the router mount in main.py:
        app.include_router(
            branch.router, prefix="/api/branch",
            dependencies=[Depends(require_role(Role.VIEWER))],
        )

    Returns the `UserPrincipal` so handlers that both gate by role AND want
    the username can accept it as a Depends() parameter.

    Writes an `rbac.access_denied` audit row on 403 so forensic queries can
    answer "who tried to do X and was denied".
    """
    def _dep(
        request: Request,
        principal: UserPrincipal = Depends(require_auth),
    ) -> UserPrincipal:
        if principal.role < minimum:
            audit.write(
                "rbac.access_denied",
                "denied",
                request=request,
                actor=principal,
                metadata={
                    "path": request.url.path,
                    "method": request.method,
                    "required_role": minimum.label,
                },
            )
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                f"insufficient_role: requires {minimum.label} or higher",
            )
        return principal
    return _dep
