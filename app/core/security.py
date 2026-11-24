"""Password hashing, user authentication, and JWT issuing/verification.

Passwords are PBKDF2-HMAC-SHA256 (stdlib — no extra dependency). The stored
format is:  pbkdf2_sha256$<iterations>$<salt_hex>$<hash_hex>

Authentication path (POR Track 1 Phase A1):
  1. Look up the username in `qcm.app_users` via the repo. If the
     row exists and the password hash matches, return a `UserPrincipal`
     carrying the DB role.
  2. If the table does not exist yet (pre-migration) OR the username is not
     in the table, fall back to the env-configured single credential
     (`AUTH_USERNAME` + `AUTH_PASSWORD_HASH` / `AUTH_PASSWORD`). That env
     user is assigned the `superadmin` role at runtime so the dashboard
     keeps functioning until the migration runs and the first row lands.

Both paths produce a `UserPrincipal(username, role)` which is what everything
downstream — JWT issue, `require_auth`, `require_role` — operates on.
"""
import hashlib
import hmac
import secrets
import datetime

import jwt

from app.core.config import (
    AUTH_USERNAME,
    AUTH_PASSWORD,
    AUTH_PASSWORD_HASH,
    JWT_SECRET,
    JWT_ALGORITHM,
    JWT_EXPIRE_HOURS,
)
from app.core import auth_cache
from app.core.roles import Role, UserPrincipal
from app.repositories import app_users as users_repo

_ITERATIONS = 240_000


# ── Password hashing ──────────────────────────────────────────────────────────

def hash_password(password: str, *, iterations: int = _ITERATIONS) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    return f"pbkdf2_sha256${iterations}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    """Constant-time verification. Returns False on any malformed hash."""
    try:
        algo, iters, salt_hex, hash_hex = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac(
            "sha256", password.encode(), bytes.fromhex(salt_hex), int(iters)
        )
        return hmac.compare_digest(dk.hex(), hash_hex)
    except (ValueError, AttributeError):
        return False


# ── Env-based credential (fallback) ───────────────────────────────────────────
# Resolved once at import. AUTH_PASSWORD_HASH wins; otherwise the plaintext
# AUTH_PASSWORD is hashed here so a bare password never sits in memory.

_ENV_PASSWORD_HASH = AUTH_PASSWORD_HASH or (
    hash_password(AUTH_PASSWORD) if AUTH_PASSWORD else ""
)

AUTH_CONFIGURED = bool(AUTH_USERNAME and _ENV_PASSWORD_HASH)


def _principal_with_group(username: str, role: Role) -> UserPrincipal:
    """Load the group assignment + its permission set, build the principal.

    Isolated so the env fallback and the DB path share one code path for
    attaching Track 3 state. On missing tables (pre-migration-003) the
    permissions set is empty and `group_name` is None — the user is
    authenticated but sees an empty sidebar until the migration runs.

    Login reads fresh from the database (no cache), which also replaces any
    cached entry on the next token validation.
    """
    auth_cache.invalidate_user(username)
    state = auth_cache.get_auth_state(username, use_cache=False)
    return UserPrincipal(
        username=username,
        role=role,
        permissions=frozenset(state["permissions"]),
        group_name=state["group_name"],
    )


def _authenticate_env(username: str, password: str) -> UserPrincipal | None:
    """Try the env-configured single credential. Returns a `superadmin`
    principal on match, else None."""
    if not AUTH_CONFIGURED:
        return None
    # Compare both fields even on username mismatch, so response time does not
    # reveal whether the username was correct.
    user_ok = hmac.compare_digest(username or "", AUTH_USERNAME)
    pass_ok = verify_password(password or "", _ENV_PASSWORD_HASH)
    if user_ok and pass_ok:
        return _principal_with_group(AUTH_USERNAME, Role.SUPERADMIN)
    return None


def _authenticate_db(username: str, password: str) -> UserPrincipal | None:
    """Try the `qcm.app_users` table. Returns the row's role on
    match, else None. Returns None silently if the table is missing (the
    repo logs that case once per boot)."""
    row = users_repo.fetch_by_username(username)
    if not row:
        return None
    stored_hash = row.get("password_hash") or ""
    if not verify_password(password or "", stored_hash):
        return None
    return _principal_with_group(row["username"], Role.parse(row.get("role")))


def authenticate(username: str, password: str) -> UserPrincipal | None:
    """Verify a login attempt. DB first, env fallback.

    Returns a `UserPrincipal` on success, `None` on failure. Callers should
    not distinguish between "wrong password" and "no such user" — the same
    None lands either way.
    """
    principal = _authenticate_db(username, password)
    if principal is not None:
        return principal
    return _authenticate_env(username, password)


# ── JWT ───────────────────────────────────────────────────────────────────────

def create_access_token(principal: UserPrincipal) -> tuple[str, int]:
    """Issue a JWT for a validated principal. Returns `(token, expires_in_s)`.

    Carries `sub` (username) and `role` (lowercase label). Role rotation
    propagates within one `JWT_EXPIRE_HOURS` window — keep that short
    (default 1h, POR Track 1 Phase A1 decision 4).
    """
    expires_in = JWT_EXPIRE_HOURS * 3600
    now = datetime.datetime.now(datetime.timezone.utc)
    payload = {
        "sub": principal.username,
        "role": principal.role.label,
        "iat": now,
        "exp": now + datetime.timedelta(seconds=expires_in),
    }
    # Stamp token with the user's current token_version so a force-logout
    # (bump_token_version) revokes every outstanding JWT. Env-fallback user
    # has no row → no claim written → no revocation check at validate time.
    tv = users_repo.fetch_token_version(principal.username)
    if tv is not None:
        payload["tv"] = tv
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM), expires_in


def _decode_access_token(token: str) -> dict | None:
    """Return the raw JWT payload, or None if the token is invalid/expired.

    Private: callers go through :func:`authenticate_token` so there is a
    single place to add rules (claim checks, revocation, role lookups, …)
    later.
    """
    try:
        return jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
    except jwt.PyJWTError:
        return None


def authenticate_token(token: str | None) -> UserPrincipal | None:
    """Validate a token and return the `UserPrincipal`, or None.

    Single call site for token validation. Both the bearer-header path
    (`require_auth` in app/routers/auth.py) and the SSE query-token path
    (`stream` in app/routers/events.py) go through here so a future change
    — new claim, revocation list, re-check role against DB — lands in
    exactly one place.

    The role comes from the JWT (so role changes propagate within one
    `JWT_EXPIRE_HOURS` window). Permissions are re-read from the DB on
    every validated token so that a superadmin's matrix edit takes effect
    immediately — users don't need to re-login to see a new page appear
    in their sidebar.

    A user disabled by a superadmin is rejected on their next request. The
    disabled flag, token_version, group and permissions come from
    `auth_cache.get_auth_state` — one DB round trip on a miss, none on a hit.
    The admin endpoints invalidate the cached entry when they change any of
    those facts, so revocation is immediate in the normal case and bounded by
    AUTH_CACHE_TTL_SECONDS (default 30 s) in the worst case (see
    app/core/auth_cache.py). Env-fallback users (not in qcm.app_users) are
    never seen as disabled.

    Blocking: this function does network I/O. Call it from a threadpool
    (sync FastAPI dependencies already run there), never directly on the
    event loop.
    """
    if not token:
        return None
    payload = _decode_access_token(token)
    if not payload:
        return None
    sub = payload.get("sub")
    if not sub:
        return None
    state = auth_cache.get_auth_state(sub)
    if state["disabled"]:
        return None
    # Force-logout check: if the JWT carries a `tv` claim, it must match
    # the user's current token_version. A superadmin bumping the version
    # (force_logout) revokes every outstanding JWT.
    token_tv = payload.get("tv")
    current_tv = state["token_version"]
    if token_tv is not None and current_tv is not None and int(token_tv) != int(current_tv):
        return None
    role = Role.parse(payload.get("role"))
    return UserPrincipal(
        username=sub,
        role=role,
        permissions=frozenset(state["permissions"]),
        group_name=state["group_name"],
    )


def token_subject(token: str | None) -> str | None:
    """`sub` of a token whose signature and expiry are valid, else None.

    Pure CPU (HMAC verify) — no database, no Redis — so it is safe to call on
    the event loop. Used by the rate limiter to key requests per user. It does
    NOT check revocation; the route's own auth dependency does that. A revoked
    user's requests are still counted against their own bucket and then
    rejected with 401 by `require_auth`.
    """
    if not token:
        return None
    payload = _decode_access_token(token)
    if not payload:
        return None
    sub = payload.get("sub")
    return sub if isinstance(sub, str) and sub else None
