"""Centralized Redis cache — near-real-time freshness with flat DB load.

This is the single caching mechanism for the API. It replaced the per-endpoint
TTL caches (database.py, overview.py) and the background HTTP cache-warmer threads.

Freshness signal
    The DB's WAL position (pg_current_wal_lsn, or pg_last_wal_replay_lsn on a read
    replica) moves on every committed write. A poller reads it every
    CACHE_WATERMARK_POLL_SECONDS — one cheap function call, no table scan. (The
    sync_* bookkeeping tables are NOT used: they were observed frozen while the
    data kept changing.)

Why the signal is not used directly
    A busy DB moves the WAL on every poll. Invalidating on each move would recompute
    every endpoint every few seconds and make every open dashboard refetch in
    lock-step. Three controls keep the DB load flat instead:

    1. Debounced, cluster-wide generation. A WAL move only marks the cache "dirty".
       The shared generation (a counter in Redis) advances at most once every
       CACHE_MIN_REFRESH_SECONDS, guarded by a Redis lock, so every worker and
       instance agrees on one generation and one refresh cadence.

    2. Cluster-wide singleflight. When an entry is stale, exactly one worker
       recomputes it (Redis SET NX lock); every other request, in any worker,
       waits for that result instead of running the same query.
       => at most one DB computation per endpoint per window, however many users
          or workers there are.

    3. Stale-while-revalidate for heavy endpoints (heavy=True: 40-50 s scans).
       They are served from cache immediately while ONE background refresh runs,
       and only refresh when the data changed AND the entry is older than
       CACHE_HEAVY_TTL. No user waits on a heavy scan after the first load.

Storage
    One stable key per endpoint, overwritten in place:
        qm:v:{key} = {"g": generation, "t": computed_at, "d": data}
    so Redis holds one entry per endpoint rather than one per generation. Entries
    nobody reads expire after CACHE_SAFETY_TTL.

If Redis is unreachable everything degrades to computing live — no crash — and the
poller keeps trying to reconnect, so caching resumes once Redis is back.
"""

import datetime
import json
import logging
import threading
import time
import uuid
from decimal import Decimal

import redis

from app.core.config import (
    REDIS_URL,
    CACHE_WATERMARK_POLL_SECONDS,
    CACHE_MIN_REFRESH_SECONDS,
    CACHE_HEAVY_TTL,
    CACHE_SAFETY_TTL,
)

logger = logging.getLogger("rpm.cache")

_PREFIX = "qm"
_K_SIGNAL = f"{_PREFIX}:meta:signal"   # last WAL position seen by any worker
_K_DIRTY = f"{_PREFIX}:meta:dirty"     # data changed since the last generation bump
_K_GEN = f"{_PREFIX}:meta:gen"         # shared generation counter
_K_BUMP = f"{_PREFIX}:meta:bumplock"   # held for CACHE_MIN_REFRESH_SECONDS after a bump

# Lock lifetimes, longer than the work they guard. Heavy work is bounded by the
# DB statement_timeout (180 s).
_LIVE_LOCK_TTL = 60
_HEAVY_LOCK_TTL = 240
_WAIT_POLL_SECONDS = 0.1

# ── Redis connection (graceful: missing Redis => serve live) ─────────────────
_client: "redis.Redis | None" = None
_redis_ok = False


def _connect(quiet: bool = False) -> None:
    global _client, _redis_ok
    try:
        client = redis.Redis.from_url(
            REDIS_URL, socket_connect_timeout=2, socket_timeout=2,
            decode_responses=True,
        )
        client.ping()
        _client, _redis_ok = client, True
        logger.info("Cache: connected to Redis at %s", REDIS_URL)
    except Exception as e:  # noqa: BLE001 — any failure means "no Redis"
        _client, _redis_ok = None, False
        if not quiet:
            logger.warning("Cache: Redis unavailable (%s) — serving live without cache", e)


_connect()


# ── Freshness signal + debounced shared generation ───────────────────────────
_gen = "0"
_gen_lock = threading.Lock()
_poller_stop = threading.Event()

# Used only when Redis is down: then nothing is cached and this just paces the
# SSE "data changed" events.
_local = {"signal": None, "dirty": False, "gen": 0, "bumped_at": 0.0}

_WATERMARK_SQL = """
    SELECT CASE
             WHEN pg_is_in_recovery() THEN pg_last_wal_replay_lsn()::text
             ELSE pg_current_wal_lsn()::text
           END AS wm
"""


def _read_watermark() -> str:
    # Lazy import so this module and database.py don't import each other at load.
    from app.core.database import run_query
    rows = run_query(_WATERMARK_SQL)
    wm = rows[0]["wm"] if rows else None
    return str(wm) if wm is not None else "0"


def _advance_generation(signal: str) -> str:
    """Record the latest DB signal and return the debounced shared generation."""
    if _redis_ok:
        try:
            if _client.get(_K_SIGNAL) != signal:
                _client.set(_K_SIGNAL, signal)
                _client.set(_K_DIRTY, "1")
            if _client.exists(_K_DIRTY) and _client.set(
                _K_BUMP, "1", nx=True, ex=CACHE_MIN_REFRESH_SECONDS
            ):
                # Clear "dirty" BEFORE bumping: a change seen after this point sets
                # it again and is picked up in the next window, so none is lost.
                _client.delete(_K_DIRTY)
                _client.incr(_K_GEN)
            return _client.get(_K_GEN) or "0"
        except redis.RedisError as e:
            logger.warning("Cache: generation update failed (%s)", e)

    now = time.time()
    if signal != _local["signal"]:
        _local["signal"] = signal
        _local["dirty"] = True
    if _local["dirty"] and now - _local["bumped_at"] >= CACHE_MIN_REFRESH_SECONDS:
        _local["dirty"] = False
        _local["gen"] += 1
        _local["bumped_at"] = now
    return f"local-{_local['gen']}"


def _refresh_generation() -> None:
    global _gen
    try:
        signal = _read_watermark()
    except Exception as e:  # noqa: BLE001 — a DB blip must not kill the poller
        logger.debug("Cache: watermark read failed (%s)", e)
        return
    new_gen = _advance_generation(signal)
    with _gen_lock:
        if new_gen != _gen:
            logger.debug("Cache: generation %s -> %s", _gen, new_gen)
            _gen = new_gen


def current_generation() -> str:
    with _gen_lock:
        return _gen


def _poller() -> None:
    while not _poller_stop.is_set():
        if not _redis_ok:
            _connect(quiet=True)  # Redis came up after the app did — start caching
        _refresh_generation()
        _poller_stop.wait(CACHE_WATERMARK_POLL_SECONDS)


def start_watermark_poller() -> threading.Thread:
    """Prime the generation once, then poll it in a daemon thread."""
    _refresh_generation()
    t = threading.Thread(target=_poller, daemon=True, name="cache-watermark-poller")
    t.start()
    return t


def stop_watermark_poller() -> None:
    _poller_stop.set()


# ── Serialization (results hold date/Decimal from psycopg2) ──────────────────
def _json_default(o):
    if isinstance(o, (datetime.date, datetime.datetime)):
        return o.isoformat()
    if isinstance(o, Decimal):
        return float(o)
    raise TypeError(f"Not JSON serializable: {type(o)}")


# ── Entries ──────────────────────────────────────────────────────────────────
def _gen_num(g) -> int:
    try:
        return int(g)
    except (TypeError, ValueError):
        return -1


def _is_fresh(entry: dict, heavy: bool) -> bool:
    if _gen_num(entry.get("g")) >= _gen_num(current_generation()):
        return True  # computed at (or after) the current generation
    # The data changed since. A heavy entry still counts as fresh until it is
    # CACHE_HEAVY_TTL old, so its 40-50 s scan runs at most that often.
    return heavy and time.time() - entry.get("t", 0) < CACHE_HEAVY_TTL


def _read(value_key: str):
    raw = _client.get(value_key)
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None  # unreadable entry — treat as missing


def _compute_and_store(value_key: str, fn):
    # Tag with the generation the data was read under: if the generation moves
    # mid-compute, this entry is correctly seen as stale afterwards.
    gen_at_start = current_generation()
    data = fn()
    payload = json.dumps({"g": gen_at_start, "t": time.time(), "d": data}, default=_json_default)
    try:
        _client.set(value_key, payload, ex=CACHE_SAFETY_TTL)
    except redis.RedisError as e:
        logger.warning("Cache SET failed (%s)", e)
    return json.loads(payload)["d"]  # same shape as a cache hit (dates as ISO strings)


# ── Cluster-wide locks ───────────────────────────────────────────────────────
_RELEASE_LOCK_LUA = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('del', KEYS[1]) else return 0 end"
)


def _acquire(lock_key: str, ttl: int):
    token = uuid.uuid4().hex
    return token if _client.set(lock_key, token, nx=True, ex=ttl) else None


def _release(lock_key: str, token: str) -> None:
    try:
        _client.eval(_RELEASE_LOCK_LUA, 1, lock_key, token)  # only our own lock
    except redis.RedisError:
        pass  # it expires on its own


def _compute_singleflight(value_key: str, lock_key: str, fn, heavy: bool):
    """One computer per key across every worker; everyone else waits for it."""
    ttl = _HEAVY_LOCK_TTL if heavy else _LIVE_LOCK_TTL
    deadline = time.time() + ttl
    while True:
        token = _acquire(lock_key, ttl)
        if token:
            try:
                return _compute_and_store(value_key, fn)
            finally:
                _release(lock_key, token)
        time.sleep(_WAIT_POLL_SECONDS)
        entry = _read(value_key)
        if entry and _is_fresh(entry, heavy):
            return entry["d"]
        if time.time() >= deadline:
            # The holder is stuck past its lock lifetime — don't fail the request.
            return _compute_and_store(value_key, fn)


_bg_lock = threading.Lock()
_bg_inflight: set[str] = set()


def _refresh_in_background(value_key: str, lock_key: str, fn) -> None:
    with _bg_lock:
        if value_key in _bg_inflight:
            return
        _bg_inflight.add(value_key)

    def run():
        try:
            token = _acquire(lock_key, _HEAVY_LOCK_TTL)
            if not token:
                return  # another worker is already refreshing it
            try:
                _compute_and_store(value_key, fn)
            finally:
                _release(lock_key, token)
        except Exception as e:  # noqa: BLE001 — never crash the worker
            logger.warning("Cache: background refresh of %s failed (%s)", value_key, e)
        finally:
            with _bg_lock:
                _bg_inflight.discard(value_key)

    threading.Thread(target=run, daemon=True, name="cache-refresh").start()


# ── Public API ───────────────────────────────────────────────────────────────
def cached(key: str, fn, *, heavy: bool = False):
    """Return the cached value for ``key``, computing it with ``fn`` when stale.

    Normal endpoints: refreshed at most once per CACHE_MIN_REFRESH_SECONDS, and
    only when the DB changed; the first request after that computes it while
    concurrent requests (any worker) wait for the same result.

    ``heavy=True``: served from cache immediately; refreshed in the background at
    most once per CACHE_HEAVY_TTL, and only when the DB changed.
    """
    if not _redis_ok:
        return fn()
    value_key = f"{_PREFIX}:v:{key}"
    lock_key = f"{_PREFIX}:lock:{key}"
    try:
        entry = _read(value_key)
        if entry and _is_fresh(entry, heavy):
            return entry["d"]
        if entry and heavy:
            _refresh_in_background(value_key, lock_key, fn)
            return entry["d"]
        return _compute_singleflight(value_key, lock_key, fn, heavy)
    except redis.RedisError as e:
        logger.warning("Cache unavailable (%s) — serving live", e)
        return fn()


def cached_endpoint(key: str, fn, *, heavy: bool = False):
    """Alias of :func:`cached` kept so routers import a name that matches
    their role — an endpoint-level cache wrapper. Freshness comes from the
    DB change signal (see module docstring).

    When to pass ``heavy=True``
        An endpoint whose fetch regularly takes **more than ~5 seconds**
        (two production examples would be funnel cohort/activity scans and
        the branch grid aggregates before that feature was removed).
        ``heavy`` switches it to stale-while-revalidate:

          * the first request pays the full cost;
          * every later request is served from cache immediately, even
            when it is stale, while **one** background refresh runs;
          * refreshes themselves only run when the DB has advanced AND the
            entry is older than ``CACHE_HEAVY_TTL`` — so a quiet DB does
            not cause unnecessary work either.

        Trade-off: a user may see data up to ``CACHE_HEAVY_TTL`` old on a
        heavy endpoint. Only flip the flag when that is cheaper than the
        p95 request time without it. Currently used on /funnel/stages.
    """
    return cached(key, fn, heavy=heavy)


def stats() -> dict:
    return {
        "redis_ok": _redis_ok,
        "generation": current_generation(),
        "min_refresh_seconds": CACHE_MIN_REFRESH_SECONDS,
    }
