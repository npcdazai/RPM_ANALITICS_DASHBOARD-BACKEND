"""Short-lived cache of per-user authorization state.

Why
    Every API request validates its JWT, and validation needs four facts about
    the user from qcm.*: disabled?, current token_version, group name, and the
    group's permission keys. Before this module that cost four DB round trips
    per validation — and validation ran twice per request (rate-limit
    middleware + require_auth), i.e. ~8 DB calls per request even when the
    data itself came from cache.

What is cached (and what is not)
    Key   qm:auth:v1:{sha256(lower(username))[:32]}   (no raw username in Redis)
    Value {"x": exists, "d": disabled, "tv": token_version, "g": group name,
           "p": [permission keys], "e": epoch}
    Never cached: passwords, password hashes, JWTs, or any secret.

Freshness / revocation
    * TTL is AUTH_CACHE_TTL_SECONDS (default 30 s).
    * Every admin mutation that changes these facts deletes the user's entry
      immediately (disable/enable, password reset, force-logout, role change,
      group change). Changes that affect many users (a group's permission set,
      group rename/delete) bump a global epoch, which invalidates every entry
      at once.
    * Worst case — a concurrent request re-reads the row just before the admin
      write commits, or the Redis DELETE itself fails — a revoked user keeps
      working for at most AUTH_CACHE_TTL_SECONDS. A change made directly in SQL
      (bypassing the admin API) is also picked up within that window.
    * A disabled user is cached as disabled (fail closed).

Redis unavailable
    Falls through to the database on every call (the pre-cache behavior). No
    request fails because Redis is down.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os

import psycopg2
import redis

from app.core import cache as _cache  # shared Redis client (reconnects on its own)
from app.core import metrics

logger = logging.getLogger("rpm.auth.cache")

AUTH_CACHE_TTL_SECONDS = int(os.getenv("AUTH_CACHE_TTL_SECONDS", "30"))

_PREFIX = "qm:auth:v1"
_K_EPOCH = "qm:auth:epoch"

# Answer for a username that is not in qcm.app_users (the env-fallback user).
_ABSENT = {"exists": False, "disabled": False, "token_version": None,
           "group_name": None, "permissions": []}


def _key(username: str) -> str:
    digest = hashlib.sha256((username or "").strip().lower().encode("utf-8")).hexdigest()
    return f"{_PREFIX}:{digest[:32]}"


def _redis():
    return _cache._client if _cache._redis_ok else None


# ── DB load ──────────────────────────────────────────────────────────────────

def _load_from_db(username: str) -> dict:
    """One round trip in the normal case. Falls back to the legacy per-table
    lookups when the qcm tables are missing (pre-migration installs), which
    keeps their exact degradation behavior."""
    # Imported lazily: the repositories import app.core.database, which must
    # stay importable without this module.
    from app.repositories import app_users as users_repo
    from app.repositories import groups as groups_repo

    try:
        row = users_repo.fetch_auth_state(username)
    except psycopg2.errors.UndefinedTable:
        tv = users_repo.fetch_token_version(username)
        group = groups_repo.fetch_group_for_username(username)
        return {
            "exists": tv is not None,
            "disabled": users_repo.is_disabled(username),
            "token_version": tv,
            "group_name": group["name"] if group else None,
            "permissions": sorted(groups_repo.fetch_permissions_for_username(username)),
        }
    if row is None:
        return dict(_ABSENT)
    return {"exists": True, **row}


# ── Public API ───────────────────────────────────────────────────────────────

def get_auth_state(username: str, *, use_cache: bool = True) -> dict:
    """Return the user's authorization state:
        {exists, disabled, token_version, group_name, permissions}
    """
    if not username:
        return dict(_ABSENT)

    client = _redis() if use_cache else None
    if client is None:
        metrics.AUTH_CACHE.labels("bypass").inc()
        return _load_from_db(username)

    key = _key(username)
    epoch = "0"
    try:
        pipe = client.pipeline(transaction=False)
        pipe.get(key)
        pipe.get(_K_EPOCH)
        raw, epoch_raw = pipe.execute()
        epoch = epoch_raw or "0"
        if raw:
            cached = json.loads(raw)
            if cached.get("e") == epoch:
                metrics.AUTH_CACHE.labels("hit").inc()
                return {
                    "exists": bool(cached["x"]),
                    "disabled": bool(cached["d"]),
                    "token_version": cached["tv"],
                    "group_name": cached["g"],
                    "permissions": list(cached["p"]),
                }
    except (redis.RedisError, ValueError, KeyError, TypeError) as e:
        metrics.AUTH_CACHE.labels("error").inc()
        logger.warning("auth cache read failed (%s) — using database", e)
        return _load_from_db(username)

    metrics.AUTH_CACHE.labels("miss").inc()
    state = _load_from_db(username)
    try:
        client.set(key, json.dumps({
            "x": state["exists"], "d": state["disabled"], "tv": state["token_version"],
            "g": state["group_name"], "p": state["permissions"], "e": epoch,
        }, separators=(",", ":")), ex=AUTH_CACHE_TTL_SECONDS)
    except redis.RedisError as e:
        logger.warning("auth cache write failed (%s)", e)
    return state


def invalidate_user(username: str | None) -> None:
    """Drop one user's cached state. Call after any change to that user's
    disabled flag, token_version, role or group."""
    if not username:
        return
    client = _cache._client
    if client is None:
        return
    try:
        client.delete(_key(username))
    except redis.RedisError as e:
        logger.warning("auth cache invalidation failed for one user (%s); "
                       "entry expires within %ss", e, AUTH_CACHE_TTL_SECONDS)


def invalidate_all() -> None:
    """Invalidate every cached entry (bumps the epoch). Call after a change
    that affects many users: a group's permission set, group rename/delete."""
    client = _cache._client
    if client is None:
        return
    try:
        client.incr(_K_EPOCH)
    except redis.RedisError as e:
        logger.warning("auth cache epoch bump failed (%s); entries expire within %ss",
                       e, AUTH_CACHE_TTL_SECONDS)
