"""User authentication, session tokens and token validation.

Passwords: bcrypt (app/auth/password.py). Legacy PBKDF2 hashes still verify
and are upgraded to bcrypt on the next successful login.

Login (`authenticate_login`):
  1. Look the identifier up in qcm.app_users by username OR email. The row
     must have a password set; an invited user who has not used the
     set-password link cannot log in yet.
  2. If no row matches, fall back to the env-configured single credential
     (AUTH_USERNAME + AUTH_PASSWORD_HASH / AUTH_PASSWORD), which is a
     superadmin with no modules gate. This keeps a fresh install usable
     before the first user exists.

Sessions (`create_access_token`): a `type=session` JWT whose sha256 is stored
in qcm.tokens, one per user (a new login ends the previous session).
Logout and force-logout delete the row, so the token dies immediately.

Validation (`validate_token`): signature + expiry + type=session, then
against the cached auth state: the user exists, is Active, token_version
matches, and the session row is present and unexpired.
"""
from __future__ import annotations

import hmac
import logging

import psycopg2

from app.auth import password as pw
from app.auth import tokens
from app.auth.errors import ACCOUNT_INACTIVE, INVALID_CREDENTIALS, INVALID_OR_EXPIRED_TOKEN
from app.auth.modules import effective_permissions
from app.core import auth_cache
from app.core.config import AUTH_PASSWORD, AUTH_PASSWORD_HASH, AUTH_USERNAME, JWT_EXPIRE_HOURS
from app.core.roles import Role, UserPrincipal

logger = logging.getLogger("rpm.auth")

# Re-exported for existing callers (set_password.py, admin endpoints, services).
hash_password = pw.hash_password
verify_password = pw.verify_password

# ── Env-based credential (fallback) ───────────────────────────────────────────
_ENV_PASSWORD_HASH = AUTH_PASSWORD_HASH or (pw.hash_password(AUTH_PASSWORD) if AUTH_PASSWORD else "")
AUTH_CONFIGURED = bool(AUTH_USERNAME and _ENV_PASSWORD_HASH)


def build_principal(username: str, role: Role, state: dict) -> UserPrincipal:
    """Principal from the cached auth state; permissions are module-filtered."""
    modules = state.get("modules")
    mods = frozenset(modules) if modules is not None else None
    return UserPrincipal(
        username=username,
        role=role,
        permissions=effective_permissions(state.get("permissions") or [], mods),
        group_name=state.get("group_name"),
        user_id=state.get("user_id"),
        email=state.get("email"),
        name=state.get("name"),
        roles=tuple(state.get("roles") or ()),
        modules=mods,
    )


def _fresh_principal(username: str, role: Role) -> UserPrincipal:
    auth_cache.invalidate_user(username)
    return build_principal(username, role, auth_cache.get_auth_state(username, use_cache=False))


def _authenticate_env(username: str, password: str) -> UserPrincipal | None:
    if not AUTH_CONFIGURED:
        return None
    # Both compared on every attempt so timing does not reveal the username.
    user_ok = hmac.compare_digest(username or "", AUTH_USERNAME)
    pass_ok = pw.verify_password(password or "", _ENV_PASSWORD_HASH)
    if user_ok and pass_ok:
        return _fresh_principal(AUTH_USERNAME, Role.SUPERADMIN)
    return None


def _find_db_user(identifier: str) -> dict | None:
    from app.auth import repo as auth_repo
    try:
        return auth_repo.find_login_user(identifier)
    except (psycopg2.errors.UndefinedTable, psycopg2.errors.UndefinedColumn):
        # Pre-migration-015 database: username-only lookup, every row has a password.
        from app.repositories import app_users as users_repo
        row = users_repo.fetch_by_username(identifier)
        if not row:
            return None
        return {**row, "password_set": True, "status": "Active", "tier": row.get("role")}
    except psycopg2.Error as exc:
        logger.warning("user lookup failed: %s", exc)
        return None


def authenticate_login(identifier: str, password: str) -> tuple[UserPrincipal | None, str | None]:
    """(principal, None) on success, else (None, code). The inactive code is
    only revealed after the password checked out, so it cannot be used to
    probe which accounts exist."""
    identifier = (identifier or "").strip()
    row = _find_db_user(identifier) if identifier else None
    if row is not None:
        stored = row.get("password_hash")
        if not row.get("password_set", True) or not pw.verify_password(password or "", stored):
            return None, INVALID_CREDENTIALS
        if row.get("status") == "Inactive":
            return None, ACCOUNT_INACTIVE
        if pw.needs_rehash(stored, password) and row.get("id") is not None:
            try:
                from app.auth import repo as auth_repo
                auth_repo.rehash_password(row["id"], pw.hash_password(password))
            except psycopg2.Error as exc:     # an upgrade failure must not block the login
                logger.warning("password re-hash skipped: %s", exc)
        return _fresh_principal(row["username"], Role.parse(row.get("tier") or row.get("role"))), None
    principal = _authenticate_env(identifier, password)
    return (principal, None) if principal else (None, INVALID_CREDENTIALS)


def authenticate(username: str, password: str) -> UserPrincipal | None:
    """Backward-compatible wrapper: principal or None."""
    return authenticate_login(username, password)[0]


# ── Session tokens ───────────────────────────────────────────────────────────

def create_access_token(principal: UserPrincipal, *, client_ip: str | None = None,
                        user_agent: str | None = None) -> tuple[str, int]:
    """Issue a session JWT and record it in qcm.tokens, replacing the user's
    previous session. Returns (token, expires_in_seconds)."""
    expires_in = JWT_EXPIRE_HOURS * 3600
    state = auth_cache.get_auth_state(principal.username, use_cache=False)
    payload = {"sub": principal.username, "role": principal.role.label}
    if state.get("user_id") is not None:
        payload["uid"] = state["user_id"]
    if state.get("token_version") is not None:
        payload["tv"] = state["token_version"]
    token = tokens.sign_token(payload, expires_in, tokens.SESSION)
    if state.get("user_id") is not None and state.get("sessions") is not None:
        from app.auth import repo as auth_repo
        auth_repo.start_session(state["user_id"], tokens.token_hash(token),
                                tokens.expiry_date(expires_in), client_ip, user_agent)
    auth_cache.invalidate_user(principal.username)
    return token, expires_in


def end_session(token: str, username: str | None) -> None:
    from app.auth import repo as auth_repo
    try:
        auth_repo.end_session(tokens.token_hash(token))
    except (psycopg2.errors.UndefinedTable, psycopg2.errors.UndefinedColumn):
        pass
    auth_cache.invalidate_user(username)


def validate_token(token: str | None) -> tuple[UserPrincipal | None, str | None]:
    """(principal, None) for a live session, else (None, error code).

    Blocking (DB/Redis on a cache miss): call from a threadpool."""
    import time

    claims = tokens.verify_token(token, tokens.SESSION)
    if not claims or not claims.get("sub"):
        return None, INVALID_OR_EXPIRED_TOKEN
    sub = claims["sub"]
    state = auth_cache.get_auth_state(sub)
    if state["exists"]:
        if state["disabled"]:
            return None, ACCOUNT_INACTIVE
        tv = claims.get("tv")
        if tv is not None and state["token_version"] is not None and int(tv) != int(state["token_version"]):
            return None, INVALID_OR_EXPIRED_TOKEN
        sessions = state.get("sessions")
        if sessions is not None:
            exp = sessions.get(tokens.token_hash(token))
            if exp is None or int(exp) <= time.time():
                return None, INVALID_OR_EXPIRED_TOKEN
    elif not (AUTH_CONFIGURED and hmac.compare_digest(sub, AUTH_USERNAME)):
        # The row is gone (user deleted) and it is not the env user.
        return None, INVALID_OR_EXPIRED_TOKEN
    return build_principal(sub, Role.parse(claims.get("role")), state), None


def authenticate_token(token: str | None) -> UserPrincipal | None:
    """Principal or None. Used by the SSE stream and /metrics."""
    return validate_token(token)[0]


def token_subject(token: str | None) -> str | None:
    """`sub` of a correctly signed, unexpired token, else None. CPU only (no
    DB, no Redis); the rate limiter keys requests per user with it. It does
    NOT check revocation; the route's auth dependency does."""
    claims = tokens.verify_token(token, None)
    sub = claims.get("sub") if claims else None
    return sub if isinstance(sub, str) and sub else None
