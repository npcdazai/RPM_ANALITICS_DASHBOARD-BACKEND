"""app_users — SQL only.

Reads the dashboard's own `qcm.app_users` table (migration 001). Lives in
the same QuickMoney Postgres database as the operational data, under its
own `qcm` schema so the dashboard's writable state is grouped under one
namespace that's easy to grant / revoke / back up separately from
QuickMoney's own tables.

Falls back gracefully when the table does not exist yet — the migration is
hand-run by the DBA on first deploy (see migrations/README.md). Until then,
`fetch_by_username` returns `None` and the caller uses env-based auth.
"""
from __future__ import annotations

import logging
from typing import Optional

import psycopg2

from app.core.database import run_query, run_write, run_write_tx


logger = logging.getLogger("rpm.auth.users")


_SQL_FETCH_BY_USERNAME = """
    SELECT id, username, password_hash, role, disabled_at, last_login_at,
           COALESCE(token_version, 1) AS token_version
    FROM qcm.app_users
    WHERE lower(username) = lower(%(username)s)
    LIMIT 1
"""


def fetch_by_username(username: str) -> Optional[dict]:
    """Return the user row, or None if the user does not exist OR the table
    is not present yet (pre-migration).

    The table-missing case is logged once per boot and then swallowed —
    callers interpret None as "fall through to the env fallback".
    """
    if not username:
        return None
    try:
        rows = run_query(_SQL_FETCH_BY_USERNAME, {"username": username})
    except psycopg2.errors.UndefinedTable:
        _warn_table_missing_once()
        return None
    except psycopg2.Error as exc:
        # Any other DB error is noteworthy — log and treat as "no user found"
        # rather than failing the login outright; the env fallback can still
        # succeed.
        logger.warning("app_users lookup failed: %s", exc)
        return None

    if not rows:
        return None
    row = rows[0]
    if row.get("disabled_at") is not None:
        return None   # account locked
    return row


# ── Writes (admin UI) ────────────────────────────────────────────────────────

_SQL_INSERT_USER = """
    INSERT INTO qcm.app_users
        (username, password_hash, role, group_id, created_by)
    VALUES
        (%(username)s, %(password_hash)s, %(role)s, %(group_id)s, %(created_by)s)
    RETURNING id
"""


def username_exists(username: str) -> bool:
    try:
        rows = run_query(
            "SELECT 1 FROM qcm.app_users WHERE lower(username) = lower(%(u)s) LIMIT 1",
            {"u": username},
        )
        return bool(rows)
    except psycopg2.errors.UndefinedTable:
        return False


def create_user(
    *,
    username: str,
    password_hash: str,
    role: str,
    group_id: Optional[int],
    created_by: str,
) -> None:
    run_write(_SQL_INSERT_USER, {
        "username": username,
        "password_hash": password_hash,
        "role": role,
        "group_id": group_id,
        "created_by": created_by,
    })


# ── Per-user PATCH operations (superadmin only) ──────────────────────────────

_SQL_FETCH_BY_ID = """
    SELECT id, username, role, group_id, disabled_at
    FROM qcm.app_users
    WHERE id = %(id)s
    LIMIT 1
"""

_SQL_UPDATE_ROLE = """
    UPDATE qcm.app_users
    SET role = %(role)s, updated_at = NOW()
    WHERE id = %(id)s
"""

_SQL_UPDATE_PASSWORD = """
    UPDATE qcm.app_users
    SET password_hash = %(hash)s, updated_at = NOW()
    WHERE id = %(id)s
"""

_SQL_UPDATE_DISABLED = """
    UPDATE qcm.app_users
    SET disabled_at = %(when)s, updated_at = NOW()
    WHERE id = %(id)s
"""


def fetch_by_id(user_id: int) -> Optional[dict]:
    try:
        rows = run_query(_SQL_FETCH_BY_ID, {"id": user_id})
    except psycopg2.errors.UndefinedTable:
        return None
    return rows[0] if rows else None


# ── Last-superadmin invariant ───────────────────────────────────────────────
# A demote or disable must never leave zero active superadmins. The service
# pre-checks with count_other_active_superadmins() for a clear 400, but that
# read and the write are separate statements, so two concurrent requests
# (A disables B while B disables A) could both pass it. The guarded writes
# below close that race: in ONE transaction they lock every active superadmin
# row (ORDER BY id, so concurrent guards queue instead of deadlocking), then
# run the UPDATE only if another active superadmin still exists. Under READ
# COMMITTED the UPDATE's EXISTS takes a fresh snapshot after the lock is held,
# so it sees the other request's committed change. Returns 0 rows when the
# guard refuses.

_SQL_LOCK_ACTIVE_SUPERADMINS = """
    SELECT id FROM qcm.app_users
    WHERE role = 'superadmin' AND disabled_at IS NULL
    ORDER BY id
    FOR UPDATE
"""

# True when the row being updated is not an active superadmin, or another
# active superadmin exists.
_KEEPS_A_SUPERADMIN = """
    (role <> 'superadmin' OR disabled_at IS NOT NULL
     OR EXISTS (SELECT 1 FROM qcm.app_users o
                WHERE o.role = 'superadmin' AND o.disabled_at IS NULL AND o.id <> %(id)s))
"""


def _guarded_update(set_sql: str, params: dict) -> int:
    def tx(cur):
        cur.execute(_SQL_LOCK_ACTIVE_SUPERADMINS)
        cur.execute(f"UPDATE qcm.app_users SET {set_sql} WHERE id = %(id)s AND {_KEEPS_A_SUPERADMIN}",
                    params)
        return cur.rowcount
    return run_write_tx(tx)


def update_role(user_id: int, role: str) -> int:
    """Returns 0 (and changes nothing) when demoting `user_id` would leave no
    active superadmin."""
    if role == "superadmin":
        return run_write(_SQL_UPDATE_ROLE, {"id": user_id, "role": role})
    return _guarded_update("role = %(role)s, updated_at = NOW()", {"id": user_id, "role": role})


def update_password(user_id: int, password_hash: str) -> int:
    return run_write(_SQL_UPDATE_PASSWORD, {"id": user_id, "hash": password_hash})


def set_disabled(user_id: int, disabled: bool) -> int:
    """`disabled=True` stamps disabled_at=NOW(); False clears it. The repo
    layer keeps the NOW() in SQL so the timestamp matches the server clock.
    Returns 0 (and changes nothing) when disabling `user_id` would leave no
    active superadmin."""
    if disabled:
        return _guarded_update("disabled_at = NOW(), updated_at = NOW()", {"id": user_id})
    return run_write("UPDATE qcm.app_users SET disabled_at = NULL, updated_at = NOW() WHERE id = %(id)s",
                     {"id": user_id})


_SQL_OTHER_ACTIVE_SUPERADMIN_EXISTS = """
    SELECT EXISTS (
        SELECT 1 FROM qcm.app_users
        WHERE role = 'superadmin'
          AND disabled_at IS NULL
          AND id <> %(exclude_id)s
    ) AS n
"""


def count_other_active_superadmins(exclude_user_id: int) -> int:
    """1 if any other active superadmin exists (excluding `exclude_user_id`),
    else 0. An EXISTS check, not a full count: callers only test for zero.
    This is the service's fast pre-check; the guarded writes above enforce
    the invariant atomically."""
    try:
        rows = run_query(_SQL_OTHER_ACTIVE_SUPERADMIN_EXISTS, {"exclude_id": exclude_user_id})
    except psycopg2.errors.UndefinedTable:
        return 0
    return 1 if rows and rows[0]["n"] else 0


_SQL_FETCH_BY_USERNAME_ID = """
    SELECT id
    FROM qcm.app_users
    WHERE lower(username) = lower(%(username)s)
    LIMIT 1
"""


def find_id_by_username(username: str) -> Optional[int]:
    """Reverse lookup used to detect self-mutation (self-demote guard)."""
    if not username:
        return None
    try:
        rows = run_query(_SQL_FETCH_BY_USERNAME_ID, {"username": username})
    except psycopg2.errors.UndefinedTable:
        return None
    return rows[0]["id"] if rows else None


_SQL_CHECK_DISABLED = """
    SELECT disabled_at IS NOT NULL AS is_disabled
    FROM qcm.app_users
    WHERE lower(username) = lower(%(username)s)
    LIMIT 1
"""


_SQL_FETCH_TOKEN_VERSION = """
    SELECT COALESCE(token_version, 1) AS tv
    FROM qcm.app_users
    WHERE lower(username) = lower(%(username)s)
    LIMIT 1
"""

_SQL_BUMP_TOKEN_VERSION = """
    UPDATE qcm.app_users
    SET token_version = COALESCE(token_version, 1) + 1,
        updated_at = NOW()
    WHERE id = %(id)s
"""


def fetch_token_version(username: str) -> Optional[int]:
    """Current token-version stamp for a DB user. None for env-fallback
    users (not in the table at all) — the token validator treats that as
    "no revocation check applies"."""
    if not username:
        return None
    try:
        rows = run_query(_SQL_FETCH_TOKEN_VERSION, {"username": username})
    except psycopg2.errors.UndefinedTable:
        return None
    return int(rows[0]["tv"]) if rows else None


def bump_token_version(user_id: int) -> int:
    """Invalidate every outstanding JWT for this user. One row touched."""
    return run_write(_SQL_BUMP_TOKEN_VERSION, {"id": user_id})


def is_disabled(username: str) -> bool:
    """True only when the user EXISTS in qcm.app_users AND has disabled_at
    set. Returns False for users not in the table at all (the env-fallback
    user), so this check is safe to call from the token validator without
    locking the env user out.
    """
    if not username:
        return False
    try:
        rows = run_query(_SQL_CHECK_DISABLED, {"username": username})
    except psycopg2.errors.UndefinedTable:
        return False
    return bool(rows and rows[0]["is_disabled"])


# ── Per-request auth state (one round trip) ──────────────────────────────────
# Replaces four separate lookups on the token-validation path:
#   is_disabled + fetch_token_version (this module) and
#   fetch_permissions_for_username + fetch_group_for_username (groups repo).
# Same predicates (case-insensitive username, LEFT JOINs so a user with no
# group still resolves), same answers. Never returns password_hash.
_SQL_AUTH_STATE = """
    SELECT (u.disabled_at IS NOT NULL)          AS disabled,
           COALESCE(u.token_version, 1)         AS token_version,
           g.name                               AS group_name,
           COALESCE(
               array_agg(gp.permission_key ORDER BY gp.permission_key)
                   FILTER (WHERE gp.permission_key IS NOT NULL),
               ARRAY[]::text[]
           )                                    AS permissions
    FROM qcm.app_users u
    LEFT JOIN qcm.groups g             ON g.id = u.group_id
    LEFT JOIN qcm.group_permissions gp ON gp.group_id = u.group_id
    WHERE lower(u.username) = lower(%(username)s)
    GROUP BY u.id, u.disabled_at, u.token_version, g.name
    LIMIT 1
"""


def fetch_auth_state(username: str) -> Optional[dict]:
    """Return {disabled, token_version, group_name, permissions} for a DB user,
    or None when the username is not in qcm.app_users (env-fallback user).

    Raises psycopg2.errors.UndefinedTable when the qcm tables are missing so
    the caller can fall back to the legacy per-table lookups, which each have
    their own pre-migration behavior."""
    if not username:
        return None
    rows = run_query(_SQL_AUTH_STATE, {"username": username})
    if not rows:
        return None
    r = rows[0]
    return {
        "disabled": bool(r["disabled"]),
        "token_version": int(r["token_version"]),
        "group_name": r["group_name"],
        "permissions": list(r["permissions"] or []),
    }


# ── one-shot boot warning ────────────────────────────────────────────────────
_warned_missing = False


def _warn_table_missing_once() -> None:
    global _warned_missing
    if _warned_missing:
        return
    _warned_missing = True
    logger.warning(
        "qcm.app_users does not exist — running on env-based auth fallback. "
        "Run migrations/001_create_app_users.sql on the QuickMoney Postgres "
        "when ready, then seed the env user as a superadmin."
    )
