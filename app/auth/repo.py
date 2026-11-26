"""SQL for users, roles, permissions, modules, sessions and the activity log.

Model (migration 015):
    qcm.app_users      users (username = login name; email for mail flows)
    qcm.groups         roles
    qcm.user_roles     user <-> role (many-to-many)
    qcm.group_permissions  role <-> permission (many-to-many)
    qcm.permissions    catalogue: key (slug, PK) + numeric id
    qcm.user_modules   per-user module allocation
    qcm.tokens         active sessions (sha256 of the JWT)
    qcm.activity_logs  one row per successful /api/auth call

Reads use the read pool (`run_query`). Multi-row writes go through
`run_write_tx`, so they commit or roll back together. Nothing here ever
returns a password hash unless `with_password=True` is asked for
explicitly, and `public_user()` strips it either way.
"""
from __future__ import annotations

import datetime as dt
from typing import Iterable, Optional

from app.core.database import run_query, run_write, run_write_tx

ADMIN_ROLE = "Admin"

# ── Users ────────────────────────────────────────────────────────────────────

_USER_COLS = """
    u.id, u.username, u.email, u.name, u.role AS tier, u.password_set,
    (u.disabled_at IS NULL) AS active, u.disabled_at, u.created_at, u.updated_at,
    u.last_login_at, COALESCE(u.token_version, 1) AS token_version,
    COALESCE((SELECT json_agg(json_build_object('id', g.id, 'name', g.name) ORDER BY g.name)
              FROM qcm.user_roles ur JOIN qcm.groups g ON g.id = ur.role_id
              WHERE ur.user_id = u.id), '[]'::json) AS roles,
    COALESCE((SELECT array_agg(DISTINCT gp.permission_key)
              FROM qcm.user_roles ur JOIN qcm.group_permissions gp ON gp.group_id = ur.role_id
              WHERE ur.user_id = u.id), ARRAY[]::text[]) AS permissions,
    COALESCE((SELECT array_agg(m.module_key ORDER BY m.module_key)
              FROM qcm.user_modules m WHERE m.user_id = u.id), ARRAY[]::text[]) AS modules
"""


def _shape(row: dict) -> dict:
    row = dict(row)
    row["status"] = "Active" if row.pop("active") else "Inactive"
    row["permissions"] = sorted(row.get("permissions") or [])
    row["modules"] = list(row.get("modules") or [])
    row["roles"] = list(row.get("roles") or [])
    return row


def load_user(where: str, params: dict, *, with_password: bool = False) -> Optional[dict]:
    """User + roles[] + permissions[] (flat, deduped slugs) + modules[].

    `where` is a trusted SQL fragment over alias `u`, written in this module
    or its callers. It is never built from request input; values go in
    `params`."""
    pw = ", u.password_hash" if with_password else ""
    rows = run_query(f"SELECT {_USER_COLS}{pw} FROM qcm.app_users u WHERE {where} LIMIT 1", params)
    return _shape(rows[0]) if rows else None


def get_user(user_id: int) -> Optional[dict]:
    return load_user("u.id = %(id)s", {"id": user_id})


def find_login_user(identifier: str) -> Optional[dict]:
    """Login lookup by username OR email, case-insensitive. An exact username
    match wins over an email match."""
    rows = run_query(f"""
        SELECT {_USER_COLS}, u.password_hash
        FROM qcm.app_users u
        WHERE lower(u.username) = lower(%(x)s) OR lower(u.email) = lower(%(x)s)
        ORDER BY (lower(u.username) = lower(%(x)s)) DESC
        LIMIT 1""", {"x": identifier})
    return _shape(rows[0]) if rows else None


def find_by_email(email: str) -> Optional[dict]:
    return load_user("lower(u.email) = lower(%(e)s)", {"e": email})


def _iso(v):
    return v.isoformat() if isinstance(v, (dt.datetime, dt.date)) else v


def public_user(user: Optional[dict]) -> Optional[dict]:
    """Safe to return to a client: no password hash, no token_version."""
    if not user:
        return None
    out = {k: _iso(v) for k, v in user.items()
           if k not in ("password_hash", "token_version", "disabled_at")}
    return out


def email_taken(email: str, exclude_user_id: Optional[int] = None) -> bool:
    rows = run_query("""SELECT 1 FROM qcm.app_users
                        WHERE (lower(email) = lower(%(e)s) OR lower(username) = lower(%(e)s))
                          AND id IS DISTINCT FROM %(x)s LIMIT 1""",
                     {"e": email, "x": exclude_user_id})
    return bool(rows)


def username_taken(username: str) -> bool:
    return bool(run_query("SELECT 1 FROM qcm.app_users WHERE lower(username) = lower(%(u)s) LIMIT 1",
                          {"u": username}))


def _sync_group_id(cur, user_id: int) -> None:
    """Keep the legacy app_users.group_id = the user's first non-Admin role (or
    Admin when that is all they hold), so older builds and the rollback still
    see a group."""
    cur.execute("""
        UPDATE qcm.app_users u
        SET group_id = (SELECT ur.role_id FROM qcm.user_roles ur JOIN qcm.groups g ON g.id = ur.role_id
                        WHERE ur.user_id = u.id
                        ORDER BY (lower(g.name) = 'admin'), ur.role_id LIMIT 1),
            updated_at = NOW()
        WHERE u.id = %(id)s""", {"id": user_id})


def _replace_roles(cur, user_id: int, role_ids: Iterable[int], by: Optional[str]) -> None:
    cur.execute("DELETE FROM qcm.user_roles WHERE user_id = %(id)s", {"id": user_id})
    for rid in dict.fromkeys(role_ids):
        cur.execute("""INSERT INTO qcm.user_roles (user_id, role_id, assigned_by)
                       VALUES (%(u)s, %(r)s, %(by)s) ON CONFLICT DO NOTHING""",
                    {"u": user_id, "r": int(rid), "by": by})
    _sync_group_id(cur, user_id)


def _replace_modules(cur, user_id: int, modules: Iterable[str]) -> None:
    cur.execute("DELETE FROM qcm.user_modules WHERE user_id = %(id)s", {"id": user_id})
    for key in dict.fromkeys(modules):
        cur.execute("INSERT INTO qcm.user_modules (user_id, module_key) VALUES (%(u)s, %(k)s) "
                    "ON CONFLICT DO NOTHING", {"u": user_id, "k": key})


def create_user(*, username: str, email: Optional[str], name: Optional[str], tier: str,
                role_ids: Iterable[int], modules: Iterable[str], created_by: Optional[str],
                password_hash: Optional[str] = None) -> int:
    """Insert a user with roles and modules in one transaction. Without a
    password the account is invited: password_set = FALSE until the emailed
    set-password link is used."""
    def tx(cur):
        cur.execute("""
            INSERT INTO qcm.app_users (username, email, name, password_hash, password_set, role, created_by)
            VALUES (%(u)s, %(e)s, %(n)s, %(h)s, %(ps)s, %(t)s, %(by)s) RETURNING id""",
            {"u": username, "e": email, "n": name, "h": password_hash,
             "ps": password_hash is not None, "t": tier, "by": created_by})
        uid = cur.fetchone()[0]
        _replace_roles(cur, uid, role_ids, created_by)
        _replace_modules(cur, uid, modules)
        return uid
    return run_write_tx(tx)


def update_profile(user_id: int, *, name=..., email=...) -> int:
    sets, p = [], {"id": user_id}
    if name is not ...:
        sets.append("name = %(name)s")
        p["name"] = name
    if email is not ...:
        sets.append("email = %(email)s")
        p["email"] = email
    if not sets:
        return 0
    return run_write(f"UPDATE qcm.app_users SET {', '.join(sets)}, updated_at = NOW() WHERE id = %(id)s", p)


def set_active(user_id: int, active: bool) -> int:
    """Deactivating also ends every session and voids outstanding JWTs."""
    def tx(cur):
        if active:
            cur.execute("UPDATE qcm.app_users SET disabled_at = NULL, updated_at = NOW() WHERE id = %(id)s",
                        {"id": user_id})
            return cur.rowcount
        cur.execute("""UPDATE qcm.app_users SET disabled_at = COALESCE(disabled_at, NOW()),
                              token_version = COALESCE(token_version, 1) + 1, updated_at = NOW()
                       WHERE id = %(id)s""", {"id": user_id})
        n = cur.rowcount
        cur.execute("DELETE FROM qcm.tokens WHERE user_id = %(id)s", {"id": user_id})
        return n
    return run_write_tx(tx)


def set_password(user_id: int, password_hash: str) -> int:
    """New password + password_set; bumps token_version (voids set/reset
    links and old JWTs) and ends every session."""
    def tx(cur):
        cur.execute("""UPDATE qcm.app_users
                       SET password_hash = %(h)s, password_set = TRUE,
                           token_version = COALESCE(token_version, 1) + 1, updated_at = NOW()
                       WHERE id = %(id)s""", {"id": user_id, "h": password_hash})
        n = cur.rowcount
        cur.execute("DELETE FROM qcm.tokens WHERE user_id = %(id)s", {"id": user_id})
        return n
    return run_write_tx(tx)


def rehash_password(user_id: int, password_hash: str) -> int:
    """Silent PBKDF2 -> bcrypt upgrade at login. Sessions untouched."""
    return run_write("UPDATE qcm.app_users SET password_hash = %(h)s WHERE id = %(id)s",
                     {"id": user_id, "h": password_hash})


def force_logout(user_id: int) -> int:
    def tx(cur):
        cur.execute("""UPDATE qcm.app_users SET token_version = COALESCE(token_version, 1) + 1,
                              updated_at = NOW() WHERE id = %(id)s""", {"id": user_id})
        n = cur.rowcount
        cur.execute("DELETE FROM qcm.tokens WHERE user_id = %(id)s", {"id": user_id})
        return n
    return run_write_tx(tx)


def replace_user_roles(user_id: int, role_ids: Iterable[int], by: Optional[str]) -> None:
    run_write_tx(lambda cur: _replace_roles(cur, user_id, list(role_ids), by))


def replace_user_modules(user_id: int, modules: Iterable[str]) -> None:
    run_write_tx(lambda cur: _replace_modules(cur, user_id, list(modules)))


# Paged list for the admin users table (shared paging contract).
USERS_BASE_SQL = """
    SELECT u.id, u.id AS _id, u.username, u.email, u.name, u.role AS tier, u.password_set,
           CASE WHEN u.disabled_at IS NULL THEN 'Active' ELSE 'Inactive' END AS status,
           u.created_at, u.updated_at, u.last_login_at,
           COALESCE((SELECT json_agg(json_build_object('id', g.id, 'name', g.name) ORDER BY g.name)
                     FROM qcm.user_roles ur JOIN qcm.groups g ON g.id = ur.role_id
                     WHERE ur.user_id = u.id), '[]'::json) AS roles,
           COALESCE((SELECT string_agg(g.name, ', ' ORDER BY g.name)
                     FROM qcm.user_roles ur JOIN qcm.groups g ON g.id = ur.role_id
                     WHERE ur.user_id = u.id), '') AS roles_text,
           COALESCE((SELECT array_agg(m.module_key ORDER BY m.module_key)
                     FROM qcm.user_modules m WHERE m.user_id = u.id), ARRAY[]::text[]) AS modules,
           EXISTS (SELECT 1 FROM qcm.tokens t WHERE t.user_id = u.id AND t.expires_at > NOW()) AS online
    FROM qcm.app_users u
"""


def count_active_admins(exclude_user_id: Optional[int] = None) -> int:
    """Active users holding the Admin role, optionally excluding one."""
    rows = run_query("""
        SELECT COUNT(DISTINCT u.id)::int AS n
        FROM qcm.app_users u
        JOIN qcm.user_roles ur ON ur.user_id = u.id
        JOIN qcm.groups g ON g.id = ur.role_id AND lower(g.name) = lower(%(admin)s)
        WHERE u.disabled_at IS NULL AND u.id IS DISTINCT FROM %(x)s""",
        {"admin": ADMIN_ROLE, "x": exclude_user_id})
    return int(rows[0]["n"]) if rows else 0


def admin_role_id() -> Optional[int]:
    rows = run_query("SELECT id FROM qcm.groups WHERE lower(name) = lower(%(n)s) LIMIT 1",
                     {"n": ADMIN_ROLE})
    return rows[0]["id"] if rows else None


# ── Per-request auth state (auth_cache) ─────────────────────────────────────

_SQL_AUTH_STATE = """
    SELECT u.id AS user_id, u.username, u.email, u.name, u.password_set,
           (u.disabled_at IS NOT NULL) AS disabled,
           COALESCE(u.token_version, 1) AS token_version,
           COALESCE((SELECT array_agg(g.name ORDER BY g.name)
                     FROM qcm.user_roles ur JOIN qcm.groups g ON g.id = ur.role_id
                     WHERE ur.user_id = u.id), ARRAY[]::text[]) AS roles,
           COALESCE((SELECT array_agg(DISTINCT gp.permission_key)
                     FROM qcm.user_roles ur JOIN qcm.group_permissions gp ON gp.group_id = ur.role_id
                     WHERE ur.user_id = u.id), ARRAY[]::text[]) AS permissions,
           COALESCE((SELECT array_agg(m.module_key ORDER BY m.module_key)
                     FROM qcm.user_modules m WHERE m.user_id = u.id), ARRAY[]::text[]) AS modules,
           COALESCE((SELECT array_agg(t.token_hash || ':' || floor(extract(epoch FROM t.expires_at))::bigint)
                     FROM qcm.tokens t WHERE t.user_id = u.id AND t.expires_at > NOW()),
                    ARRAY[]::text[]) AS sessions
    FROM qcm.app_users u
    WHERE lower(u.username) = lower(%(username)s)
    LIMIT 1
"""


def fetch_auth_state(username: str) -> Optional[dict]:
    """None when the username has no row. Raises UndefinedTable on a
    pre-015 database (the cache falls back to the legacy query)."""
    rows = run_query(_SQL_AUTH_STATE, {"username": username})
    if not rows:
        return None
    r = rows[0]
    sessions = {}
    for item in r["sessions"] or []:
        h, _, exp = item.rpartition(":")
        sessions[h] = int(exp)
    return {
        "user_id": int(r["user_id"]),
        "email": r["email"],
        "name": r["name"],
        "password_set": bool(r["password_set"]),
        "disabled": bool(r["disabled"]),
        "token_version": int(r["token_version"]),
        "roles": list(r["roles"] or []),
        "group_name": ", ".join(r["roles"]) if r["roles"] else None,
        "permissions": sorted(r["permissions"] or []),
        "modules": list(r["modules"] or []),
        "sessions": sessions,
    }


# ── Sessions ─────────────────────────────────────────────────────────────────

def start_session(user_id: int, token_hash: str, expires_at: dt.datetime,
                  client_ip: Optional[str], user_agent: Optional[str]) -> None:
    """One session per user: replaces any earlier session, purges expired
    rows and stamps last_login_at, all in one transaction."""
    def tx(cur):
        cur.execute("DELETE FROM qcm.tokens WHERE user_id = %(u)s OR expires_at <= NOW()", {"u": user_id})
        cur.execute("""INSERT INTO qcm.tokens (user_id, token_hash, expires_at, client_ip, user_agent)
                       VALUES (%(u)s, %(h)s, %(e)s, %(ip)s, %(ua)s)""",
                    {"u": user_id, "h": token_hash, "e": expires_at, "ip": client_ip,
                     "ua": (user_agent or "")[:300] or None})
        cur.execute("UPDATE qcm.app_users SET last_login_at = NOW() WHERE id = %(u)s", {"u": user_id})
    run_write_tx(tx)


def end_session(token_hash: str) -> int:
    return run_write("DELETE FROM qcm.tokens WHERE token_hash = %(h)s", {"h": token_hash})


# ── Activity log ─────────────────────────────────────────────────────────────

def log_activity(user_id: Optional[int], username: Optional[str], method: str, path: str,
                 status_code: int) -> None:
    run_write("""INSERT INTO qcm.activity_logs (user_id, username, method, path, status_code)
                 VALUES (%(u)s, %(n)s, %(m)s, %(p)s, %(s)s)""",
              {"u": user_id, "n": username, "m": method, "p": path[:300], "s": status_code})


# ── Roles (qcm.groups) ───────────────────────────────────────────────────────

_ROLE_COLS = """
    g.id, g.name, g.description, g.is_system, g.created_at, g.updated_at,
    (SELECT COUNT(*)::int FROM qcm.user_roles ur WHERE ur.role_id = g.id) AS user_count,
    COALESCE((SELECT json_agg(json_build_object('id', p.id, 'slug', p.key, 'name', p.label,
                                                'category', p.category) ORDER BY p.category, p.sort_order, p.key)
              FROM qcm.group_permissions gp JOIN qcm.permissions p ON p.key = gp.permission_key
              WHERE gp.group_id = g.id), '[]'::json) AS permissions
"""


def _role_out(r: dict) -> dict:
    return {k: _iso(v) for k, v in r.items()}


def list_roles() -> list[dict]:
    return [_role_out(r) for r in run_query(
        f"SELECT {_ROLE_COLS} FROM qcm.groups g ORDER BY (lower(g.name) = 'admin') DESC, g.is_system DESC, g.name")]


def get_role(role_id: int) -> Optional[dict]:
    rows = run_query(f"SELECT {_ROLE_COLS} FROM qcm.groups g WHERE g.id = %(id)s", {"id": role_id})
    return _role_out(rows[0]) if rows else None


def role_name_taken(name: str, exclude_id: Optional[int] = None) -> bool:
    return bool(run_query("""SELECT 1 FROM qcm.groups WHERE lower(name) = lower(%(n)s)
                             AND id IS DISTINCT FROM %(x)s LIMIT 1""", {"n": name, "x": exclude_id}))


def existing_role_ids(ids: Iterable[int]) -> set[int]:
    ids = [int(i) for i in ids]
    if not ids:
        return set()
    return {r["id"] for r in run_query("SELECT id FROM qcm.groups WHERE id = ANY(%(ids)s)", {"ids": ids})}


def resolve_permissions(ids: Iterable) -> tuple[list[str], list]:
    """permissionIds -> slugs. Accepts numeric ids and slugs. Returns
    (slugs, unknown)."""
    nums, slugs, bad = [], [], []
    for i in ids or []:
        if isinstance(i, bool):
            bad.append(i)
        elif isinstance(i, int) or (isinstance(i, str) and i.isdigit()):
            nums.append(int(i))
        elif isinstance(i, str) and i.strip():
            slugs.append(i.strip())
        else:
            bad.append(i)
    rows = run_query("SELECT id, key FROM qcm.permissions WHERE id = ANY(%(n)s) OR key = ANY(%(s)s)",
                     {"n": nums, "s": slugs}) if (nums or slugs) else []
    by_id = {r["id"]: r["key"] for r in rows}
    by_key = {r["key"] for r in rows}
    found = [by_id[n] for n in nums if n in by_id] + [s for s in slugs if s in by_key]
    unknown = bad + [n for n in nums if n not in by_id] + [s for s in slugs if s not in by_key]
    return sorted(set(found)), unknown


def _set_role_permissions(cur, role_id: int, keys: Iterable[str], by: Optional[str]) -> None:
    cur.execute("DELETE FROM qcm.group_permissions WHERE group_id = %(id)s", {"id": role_id})
    for k in dict.fromkeys(keys):
        cur.execute("""INSERT INTO qcm.group_permissions (group_id, permission_key, granted_by)
                       VALUES (%(g)s, %(k)s, %(by)s) ON CONFLICT DO NOTHING""",
                    {"g": role_id, "k": k, "by": by})


def create_role(name: str, description: Optional[str], keys: Iterable[str], by: Optional[str]) -> int:
    def tx(cur):
        cur.execute("""INSERT INTO qcm.groups (name, description, is_system, created_by)
                       VALUES (%(n)s, %(d)s, FALSE, %(by)s) RETURNING id""",
                    {"n": name, "d": description, "by": by})
        rid = cur.fetchone()[0]
        _set_role_permissions(cur, rid, list(keys), by)
        return rid
    return run_write_tx(tx)


def update_role(role_id: int, *, name=..., description=..., keys=None, by: Optional[str] = None) -> None:
    def tx(cur):
        sets, p = [], {"id": role_id}
        if name is not ...:
            sets.append("name = %(n)s")
            p["n"] = name
        if description is not ...:
            sets.append("description = %(d)s")
            p["d"] = description
        if sets:
            cur.execute(f"UPDATE qcm.groups SET {', '.join(sets)}, updated_at = NOW() WHERE id = %(id)s", p)
        if keys is not None:
            _set_role_permissions(cur, role_id, list(keys), by)
            cur.execute("UPDATE qcm.groups SET updated_at = NOW() WHERE id = %(id)s", {"id": role_id})
    run_write_tx(tx)


def role_in_use(role_id: int) -> bool:
    return bool(run_query("SELECT 1 FROM qcm.user_roles WHERE role_id = %(id)s LIMIT 1", {"id": role_id})
                or run_query("SELECT 1 FROM qcm.app_users WHERE group_id = %(id)s LIMIT 1", {"id": role_id}))


def delete_role(role_id: int) -> int:
    return run_write("""DELETE FROM qcm.groups g WHERE g.id = %(id)s
                        AND NOT EXISTS (SELECT 1 FROM qcm.user_roles ur WHERE ur.role_id = g.id)
                        AND NOT EXISTS (SELECT 1 FROM qcm.app_users u WHERE u.group_id = g.id)""",
                     {"id": role_id})


def usernames_with_role(role_id: int) -> list[str]:
    return [r["username"] for r in run_query("""
        SELECT u.username FROM qcm.user_roles ur JOIN qcm.app_users u ON u.id = ur.user_id
        WHERE ur.role_id = %(id)s""", {"id": role_id})]


# ── Permissions ──────────────────────────────────────────────────────────────

_PERM_COLS = "p.id, p.key AS slug, p.label AS name, p.description, p.category, p.sort_order, p.created_at"


def list_permissions() -> list[dict]:
    return [_role_out(r) for r in run_query(
        f"SELECT {_PERM_COLS} FROM qcm.permissions p ORDER BY p.category, p.sort_order, p.key")]


def get_permission(perm_id: int) -> Optional[dict]:
    rows = run_query(f"SELECT {_PERM_COLS} FROM qcm.permissions p WHERE p.id = %(id)s", {"id": perm_id})
    return _role_out(rows[0]) if rows else None


def permission_slug_taken(slug: str) -> bool:
    return bool(run_query("SELECT 1 FROM qcm.permissions WHERE lower(key) = lower(%(s)s) LIMIT 1",
                          {"s": slug}))


def create_permission(slug: str, name: str, description: Optional[str], category: str,
                      by: Optional[str]) -> int:
    """New permission, granted to the Admin role at once (Admin holds every
    permission)."""
    def tx(cur):
        cur.execute("""INSERT INTO qcm.permissions (key, label, category, sort_order, description)
                       VALUES (%(k)s, %(l)s, %(c)s,
                               (SELECT COALESCE(MAX(sort_order), 0) + 1 FROM qcm.permissions), %(d)s)
                       RETURNING id""", {"k": slug, "l": name, "c": category, "d": description})
        pid = cur.fetchone()[0]
        cur.execute("""INSERT INTO qcm.group_permissions (group_id, permission_key, granted_by)
                       SELECT g.id, %(k)s, %(by)s FROM qcm.groups g WHERE lower(g.name) = lower(%(a)s)
                       ON CONFLICT DO NOTHING""", {"k": slug, "by": by, "a": ADMIN_ROLE})
        return pid
    return run_write_tx(tx)


def update_permission(perm_id: int, *, name=..., description=..., category=...) -> int:
    sets, p = [], {"id": perm_id}
    for col, val, key in (("label", name, "n"), ("description", description, "d"), ("category", category, "c")):
        if val is not ...:
            sets.append(f"{col} = %({key})s")
            p[key] = val
    if not sets:
        return 0
    return run_write(f"UPDATE qcm.permissions SET {', '.join(sets)} WHERE id = %(id)s", p)


def delete_permission(perm_id: int) -> int:
    return run_write("DELETE FROM qcm.permissions WHERE id = %(id)s", {"id": perm_id})
