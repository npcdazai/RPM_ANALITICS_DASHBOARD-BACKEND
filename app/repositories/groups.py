"""Groups + permission matrix — SQL only.

Lives in the same `qcm` schema as `app_users`. See
docs/architecture/brd.md §15 for the model.

Reads go through the standard read pool. Writes (admin edits to the matrix)
go through `run_write` from app/core/database.py.

Graceful degradation: if the tables are missing (pre-migration-003), all
reads return the empty-state answer — no groups, no permissions, no
assignments. The result is that every user sees an empty sidebar until the
migration runs. Safe-fail, not silent-fail: the `_warn_table_missing_once`
helper logs a loud one-shot warning the first time it hits the gap.
"""
from __future__ import annotations

import logging
from typing import Optional

import psycopg2

from app.core.database import run_query, run_write


logger = logging.getLogger("rpm.auth.groups")


# ── Reads ────────────────────────────────────────────────────────────────────

_SQL_LIST_GROUPS = """
    SELECT g.id, g.name, g.description, g.is_system, g.created_at,
           (SELECT COUNT(*) FROM qcm.user_roles ur WHERE ur.role_id = g.id) AS user_count
    FROM qcm.groups g
    ORDER BY g.is_system DESC, g.name
"""

_SQL_LIST_PERMISSIONS = """
    SELECT key, label, category, sort_order
    FROM qcm.permissions
    ORDER BY category, sort_order, key
"""

_SQL_MATRIX = """
    SELECT group_id, permission_key
    FROM qcm.group_permissions
"""

_SQL_GROUP_PERMS_FOR_USER = """
    SELECT gp.permission_key
    FROM qcm.app_users u
    JOIN qcm.group_permissions gp ON gp.group_id = u.group_id
    WHERE lower(u.username) = lower(%(username)s)
"""

_SQL_GROUP_FOR_USER = """
    SELECT g.id, g.name
    FROM qcm.app_users u
    LEFT JOIN qcm.groups g ON g.id = u.group_id
    WHERE lower(u.username) = lower(%(username)s)
"""

_SQL_FIND_GROUP_BY_NAME = """
    SELECT id, name, is_system
    FROM qcm.groups
    WHERE name = %(name)s
    LIMIT 1
"""

_SQL_FETCH_GROUP = """
    SELECT id, name, description, is_system, created_at
    FROM qcm.groups
    WHERE id = %(id)s
"""

_SQL_LIST_USERS = """
    SELECT u.id, u.username, u.role, u.group_id, g.name AS group_name,
           u.disabled_at, u.created_at, u.last_login_at
    FROM qcm.app_users u
    LEFT JOIN qcm.groups g ON g.id = u.group_id
    ORDER BY u.username
"""


_SQL_USERS_BASE = """
    SELECT u.id, u.id AS _id, u.username, u.role, u.group_id, g.name AS group_name,
           (u.disabled_at IS NOT NULL) AS disabled, u.created_at, u.last_login_at
    FROM qcm.app_users u
    LEFT JOIN qcm.groups g ON g.id = u.group_id
"""


def page_users(spec, req) -> dict:
    """One page of users on the shared paging contract (app/services/_paging.py)."""
    from app.services import _paging as PG
    return PG.paged_query(_SQL_USERS_BASE, {}, spec, req)


def fetch_permissions_for_username(username: str) -> set[str]:
    """Return the set of permission keys the user's group grants. Empty set
    on any of: user missing, user with no group, group with no permissions,
    tables missing."""
    if not username:
        return set()
    try:
        rows = run_query(_SQL_GROUP_PERMS_FOR_USER, {"username": username})
    except psycopg2.errors.UndefinedTable:
        _warn_table_missing_once()
        return set()
    except psycopg2.Error as exc:
        logger.warning("permission lookup failed for %r: %s", username, exc)
        return set()
    return {r["permission_key"] for r in rows}


def fetch_group_for_username(username: str) -> Optional[dict]:
    """Return {id, name} of the user's group, or None if unassigned/missing."""
    if not username:
        return None
    try:
        rows = run_query(_SQL_GROUP_FOR_USER, {"username": username})
    except psycopg2.errors.UndefinedTable:
        _warn_table_missing_once()
        return None
    except psycopg2.Error:
        return None
    if not rows or rows[0].get("id") is None:
        return None
    return {"id": rows[0]["id"], "name": rows[0]["name"]}


def list_groups() -> list[dict]:
    try:
        return run_query(_SQL_LIST_GROUPS)
    except psycopg2.errors.UndefinedTable:
        _warn_table_missing_once()
        return []


def list_permissions() -> list[dict]:
    try:
        return run_query(_SQL_LIST_PERMISSIONS)
    except psycopg2.errors.UndefinedTable:
        _warn_table_missing_once()
        return []


def list_matrix() -> list[dict]:
    """Return every (group_id, permission_key) grant — the dense matrix as
    a sparse edge list. Frontend reshapes."""
    try:
        return run_query(_SQL_MATRIX)
    except psycopg2.errors.UndefinedTable:
        _warn_table_missing_once()
        return []


def list_users() -> list[dict]:
    try:
        return run_query(_SQL_LIST_USERS)
    except psycopg2.errors.UndefinedTable:
        _warn_table_missing_once()
        return []


def fetch_group(group_id: int) -> Optional[dict]:
    try:
        rows = run_query(_SQL_FETCH_GROUP, {"id": group_id})
    except psycopg2.errors.UndefinedTable:
        return None
    return rows[0] if rows else None


def find_group_by_name(name: str) -> Optional[dict]:
    try:
        rows = run_query(_SQL_FIND_GROUP_BY_NAME, {"name": name})
    except psycopg2.errors.UndefinedTable:
        return None
    return rows[0] if rows else None


# ── Writes (admin UI) ────────────────────────────────────────────────────────

_SQL_INSERT_GROUP = """
    INSERT INTO qcm.groups (name, description, is_system, created_by)
    VALUES (%(name)s, %(description)s, FALSE, %(created_by)s)
"""

_SQL_UPDATE_GROUP = """
    UPDATE qcm.groups
    SET name = %(name)s, description = %(description)s, updated_at = NOW()
    WHERE id = %(id)s AND is_system = FALSE
"""

_SQL_DELETE_GROUP = """
    DELETE FROM qcm.groups
    WHERE id = %(id)s AND is_system = FALSE
      AND NOT EXISTS (SELECT 1 FROM qcm.app_users WHERE group_id = %(id)s)
      AND NOT EXISTS (SELECT 1 FROM qcm.user_roles WHERE role_id = %(id)s)
"""

_SQL_CLEAR_GROUP_PERMS = """
    DELETE FROM qcm.group_permissions WHERE group_id = %(id)s
"""

_SQL_INSERT_GROUP_PERM = """
    INSERT INTO qcm.group_permissions (group_id, permission_key, granted_by)
    VALUES (%(group_id)s, %(permission_key)s, %(granted_by)s)
    ON CONFLICT (group_id, permission_key) DO NOTHING
"""

_SQL_UPDATE_USER_GROUP = """
    UPDATE qcm.app_users
    SET group_id = %(group_id)s, updated_at = NOW()
    WHERE id = %(user_id)s
"""


def create_group(name: str, description: Optional[str], created_by: str) -> None:
    run_write(_SQL_INSERT_GROUP, {
        "name": name, "description": description, "created_by": created_by,
    })


def update_group(group_id: int, name: str, description: Optional[str]) -> int:
    """Returns rowcount — 0 if the group is a system group or doesn't exist."""
    return run_write(_SQL_UPDATE_GROUP, {
        "id": group_id, "name": name, "description": description,
    })


def delete_group(group_id: int) -> int:
    """Returns rowcount — 0 if the group is system / missing / still has users."""
    return run_write(_SQL_DELETE_GROUP, {"id": group_id})


def set_group_permissions(group_id: int, keys: list[str], granted_by: str) -> None:
    """Replace the group's entire permission set with `keys`, in one transaction."""
    from app.core.database import run_write_tx

    def tx(cur):
        cur.execute(_SQL_CLEAR_GROUP_PERMS, {"id": group_id})
        for key in dict.fromkeys(keys):
            cur.execute(_SQL_INSERT_GROUP_PERM, {"group_id": group_id, "permission_key": key,
                                                 "granted_by": granted_by})
    run_write_tx(tx)


def set_user_group(user_id: int, group_id: Optional[int]) -> int:
    """Legacy single-group assignment: replaces the user's non-Admin roles
    with `group_id` (or none). An Admin role the user holds is kept; the
    multi-role API is /api/auth/role/assign. Returns 0 for an unknown user."""
    from app.auth import repo as auth_repo
    rows = run_query("SELECT ur.role_id, g.name FROM qcm.user_roles ur JOIN qcm.groups g ON g.id = ur.role_id "
                     "WHERE ur.user_id = %(u)s", {"u": user_id})
    if not run_query("SELECT 1 FROM qcm.app_users WHERE id = %(u)s", {"u": user_id}):
        return 0
    keep = [r["role_id"] for r in rows if r["name"].lower() == auth_repo.ADMIN_ROLE.lower()]
    auth_repo.replace_user_roles(user_id, ([group_id] if group_id else []) + keep, "legacy-admin")
    return 1


# ── one-shot boot warning ────────────────────────────────────────────────────
_warned_missing = False


def _warn_table_missing_once() -> None:
    global _warned_missing
    if _warned_missing:
        return
    _warned_missing = True
    logger.warning(
        "qcm.groups / qcm.permissions / qcm.group_permissions are missing — "
        "every authenticated user will see an empty sidebar until migration "
        "003 (003_create_groups_and_permissions.sql) is applied. Admin role "
        "tier is unaffected."
    )
