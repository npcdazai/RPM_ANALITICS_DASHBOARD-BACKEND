"""User-management domain service (Track 3).

Owns the business rules for the three per-user admin operations:
    - change_role
    - reset_password
    - set_disabled

The router is thin: it validates HTTP shape and delegates here. This module
owns:
    - input normalization (role case, value whitelist)
    - existence checks
    - the "last superadmin" guards (self-demote + self/other-disable)
    - the audit trail

Audit events follow the single-event-with-metadata convention used by the
rest of the admin surface — e.g. `admin.user.disabled` with
`metadata.disabled = true/false`, not two different event names.
"""
from __future__ import annotations

from typing import Optional

from fastapi import HTTPException, Request, status

from app.core import auth_cache
from app.core.password_policy import validate_password
from app.core.roles import UserPrincipal
from app.core.security import hash_password
from app.repositories import app_users as users_repo
from app.services import audit


_VALID_ROLES = ("viewer", "admin", "superadmin")


def _normalize_role(raw: str) -> str:
    role = (raw or "").strip().lower()
    if role not in _VALID_ROLES:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"role must be one of: {', '.join(_VALID_ROLES)}",
        )
    return role


def _require_user(user_id: int) -> dict:
    target = users_repo.fetch_by_id(user_id)
    if not target:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "user not found")
    return target


def _guard_last_superadmin(user_id: int, message: str) -> None:
    """Refuse the operation if the target is the only active superadmin."""
    remaining = users_repo.count_other_active_superadmins(user_id)
    if remaining == 0:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, message)


# ── Public API ──────────────────────────────────────────────────────────────

def change_role(
    *,
    user_id: int,
    raw_role: str,
    actor: UserPrincipal,
    request: Request,
) -> dict:
    role = _normalize_role(raw_role)
    target = _require_user(user_id)

    # Self-demote guard: a superadmin may not strip their own tier if they
    # are the only active superadmin — that would lock the system.
    actor_id = users_repo.find_id_by_username(actor.username)
    if actor_id == target["id"] and role != "superadmin":
        _guard_last_superadmin(target["id"], "refusing to demote the only superadmin")

    # The repo re-checks under a row lock in the same transaction as the
    # write (0 rows = a concurrent change made this the last superadmin).
    if not users_repo.update_role(user_id, role) and role != "superadmin":
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "refusing to demote the only superadmin")
    auth_cache.invalidate_user(target["username"])
    audit.write(
        "admin.user.role_changed",
        "ok",
        request=request,
        actor=actor,
        metadata={
            "user_id": user_id,
            "username": target["username"],
            "old_role": target["role"],
            "new_role": role,
        },
    )
    return {"ok": True, "user_id": user_id, "role": role}


def reset_password(
    *,
    user_id: int,
    new_password: str,
    actor: UserPrincipal,
    request: Request,
) -> dict:
    target = _require_user(user_id)
    validate_password(new_password, username=target["username"])
    users_repo.update_password(user_id, hash_password(new_password))
    # A password reset also invalidates every outstanding JWT for this
    # user — a stolen session should not survive its own credentials being
    # rotated.
    users_repo.bump_token_version(user_id)
    auth_cache.invalidate_user(target["username"])
    audit.write(
        "admin.user.password_reset",
        "ok",
        request=request,
        actor=actor,
        metadata={"user_id": user_id, "username": target["username"]},
    )
    return {"ok": True, "user_id": user_id}


def force_logout(
    *,
    user_id: int,
    actor: UserPrincipal,
    request: Request,
) -> dict:
    """Bump token_version so every outstanding JWT for this user becomes
    invalid on its next request. Does not touch the password."""
    target = _require_user(user_id)
    users_repo.bump_token_version(user_id)
    auth_cache.invalidate_user(target["username"])
    audit.write(
        "admin.user.force_logout",
        "ok",
        request=request,
        actor=actor,
        metadata={"user_id": user_id, "username": target["username"]},
    )
    return {"ok": True, "user_id": user_id}


def set_disabled(
    *,
    user_id: int,
    disabled: bool,
    actor: UserPrincipal,
    request: Request,
) -> dict:
    target = _require_user(user_id)

    # Never disable the only active superadmin — including yourself.
    if disabled and target["role"] == "superadmin":
        _guard_last_superadmin(user_id, "refusing to disable the only superadmin")

    # Atomic re-check under a row lock (see app_users._guarded_update).
    if not users_repo.set_disabled(user_id, disabled) and disabled:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "refusing to disable the only superadmin")
    auth_cache.invalidate_user(target["username"])
    audit.write(
        "admin.user.disabled",
        "ok",
        request=request,
        actor=actor,
        metadata={
            "user_id": user_id,
            "username": target["username"],
            "disabled": disabled,
        },
    )
    return {"ok": True, "user_id": user_id, "disabled": disabled}
