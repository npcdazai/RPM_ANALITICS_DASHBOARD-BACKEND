"""
PostgreSQL connection pools for the dashboard.

Two separate pools against the same database:

  * **Read pool** (`run_query`, `stream_query`) — large, read-only enforced
    at the session level with `default_transaction_read_only=on`. Services
    an operational SELECT; every analytics tab goes through here.

  * **Write pool** (`run_write`) — small, no read-only flag. Writes to the
    `qcm` schema only (audit rows, future user-management mutations). Lives
    on its own so a write never contends with a read and a misbehaving read
    query can't starve audit.

Caching lives in app/core/cache.py (a single Redis-backed cache invalidated
by the DB sync watermark). `run_query` always hits the database; endpoints
import `cached_endpoint` from `app.core.cache` directly.
"""

import logging
import threading
import uuid
import time
import psycopg2
import psycopg2.extras
import psycopg2.pool
from app.core import metrics
from app.core.config import (
    DB_HOST, DB_PORT, DB_USER, DB_PASSWORD, DB_NAME, DB_MAX_CONNECTIONS,
)

logger = logging.getLogger("rpm.db")


def _report_pool(name: str, pool) -> None:
    """Publish in-use / max for a psycopg2 pool. Reads the pool's own
    bookkeeping (no I/O); never raises."""
    try:
        metrics.set_pool(name, len(getattr(pool, "_used", {})), int(pool.maxconn))
    except Exception:  # noqa: BLE001 — metrics must never break a query
        pass

# statement_timeout is the important one: without it a slow Branch query holds
# its connection indefinitely (observed: 42 minutes), and an abandoned HTTP
# request does not cancel the SQL. Bounding it guarantees connections come back.
_STATEMENT_TIMEOUT_MS = 180_000

# Per-worker ceiling. The replica allows 100 connections and other consumers
# already hold ~50, so the whole dashboard must live inside roughly 50. This is
# PER UVICORN WORKER: with N workers the real footprint is N * DB_MAX_CONNECTIONS,
# which is how the budget was overcommitted before (24 x workers). Keep the
# product of workers and this value under ~40.
_MAXCONN = DB_MAX_CONNECTIONS

# minconn=0: the pool opens connections on demand instead of eagerly at startup.
# An eager pool turns an unreachable or saturated Postgres into a boot failure,
# and under PM2's restart policy that becomes a crash loop that keeps hammering
# the database at exactly the moment it is struggling.
_MINCONN = 0

_pool = None
_pool_lock = threading.Lock()


def _get_pool():
    """Create the pool on first use, never at import.

    Importing this module must not touch the network: the routers import it,
    so an import-time pool makes every process start depend on the replica
    being healthy.
    """
    global _pool
    if _pool is not None:
        return _pool
    with _pool_lock:
        if _pool is None:
            _pool = psycopg2.pool.ThreadedConnectionPool(
                minconn=_MINCONN,
                maxconn=_MAXCONN,
                host=DB_HOST,
                port=DB_PORT,
                user=DB_USER,
                password=DB_PASSWORD,
                dbname=DB_NAME,
                connect_timeout=30,
                options=(
                    "-c default_transaction_read_only=on"
                    " -c timezone=Asia/Kolkata"
                    f" -c statement_timeout={_STATEMENT_TIMEOUT_MS}"
                ),
            )
            logger.info("Postgres pool created (minconn=%s maxconn=%s)", _MINCONN, _MAXCONN)
    return _pool


def close_pool() -> None:
    """Close every pooled connection. Called from the lifespan shutdown hook so
    a PM2 restart hands the connections back instead of leaving the replica to
    time them out. Closes both the read and the write pool."""
    global _pool, _write_pool
    with _pool_lock:
        if _pool is not None:
            try:
                _pool.closeall()
                logger.info("Postgres read pool closed")
            except Exception as exc:  # noqa: BLE001 — shutdown must not raise
                logger.warning("Error closing Postgres read pool: %s", exc)
            _pool = None
    with _write_pool_lock:
        if _write_pool is not None:
            try:
                _write_pool.closeall()
                logger.info("Postgres write pool closed")
            except Exception as exc:  # noqa: BLE001
                logger.warning("Error closing Postgres write pool: %s", exc)
            _write_pool = None


# ── Write pool (small, no read-only flag) ────────────────────────────────────
# Used by the audit writer and any future `qcm.*` INSERT/UPDATE. Separate
# from the read pool so a slow read query cannot starve audit writes, and so
# the read pool can keep its `default_transaction_read_only=on` guarantee.
_WRITE_MAXCONN = 4
_WRITE_MINCONN = 0
_WRITE_STATEMENT_TIMEOUT_MS = 10_000   # writes should be milliseconds
_write_pool = None
_write_pool_lock = threading.Lock()


def _get_write_pool():
    """Create the write pool on first use. Same host/user/db as the read pool
    today — if a dedicated `qcm_writer` role is added later, this is the one
    place to point at different credentials."""
    global _write_pool
    if _write_pool is not None:
        return _write_pool
    with _write_pool_lock:
        if _write_pool is None:
            _write_pool = psycopg2.pool.ThreadedConnectionPool(
                minconn=_WRITE_MINCONN,
                maxconn=_WRITE_MAXCONN,
                host=DB_HOST,
                port=DB_PORT,
                user=DB_USER,
                password=DB_PASSWORD,
                dbname=DB_NAME,
                connect_timeout=15,
                options=(
                    " -c timezone=Asia/Kolkata"
                    f" -c statement_timeout={_WRITE_STATEMENT_TIMEOUT_MS}"
                ),
            )
            logger.info(
                "Postgres write pool created (minconn=%s maxconn=%s)",
                _WRITE_MINCONN, _WRITE_MAXCONN,
            )
    return _write_pool


def _acquire_write():
    pool = _get_write_pool()
    deadline = time.monotonic() + _ACQUIRE_TIMEOUT
    while True:
        try:
            return pool.getconn()
        except psycopg2.pool.PoolError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(_ACQUIRE_POLL)


def run_write(sql: str, params=None) -> int:
    """Execute a write (INSERT/UPDATE/DELETE) against the write pool. Returns
    the affected row count.

    Writes are restricted to the `qcm` schema by convention — not enforced
    at the database level in Phase B2 because the pool still connects as the
    full-privilege user. A dedicated `qcm_writer` role is the follow-up.
    """
    verb = sql.lstrip().split(None, 1)[0].upper() if sql.strip() else ""
    if verb not in ("INSERT", "UPDATE", "DELETE"):
        raise ValueError("run_write accepts INSERT/UPDATE/DELETE only.")

    pool = _get_write_pool()
    conn = _acquire_write()
    _report_pool("write", pool)
    broken = False
    caller = metrics.caller_name()
    started = time.perf_counter()
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            affected = cur.rowcount
        conn.commit()
        metrics.observe_query("write", sql, time.perf_counter() - started, affected, caller)
        return affected
    except (psycopg2.OperationalError, psycopg2.InterfaceError):
        broken = True
        try:
            conn.rollback()
        except psycopg2.Error:
            pass
        raise
    except psycopg2.Error:
        try:
            conn.rollback()
        except psycopg2.Error:
            broken = True
        raise
    finally:
        pool.putconn(conn, close=broken)
        _report_pool("write", pool)


# How long to wait for a free connection before giving up. psycopg2's pool
# raises the moment every connection is checked out, which turns a busy moment
# into a 500; waiting degrades to a slower response instead.
_ACQUIRE_TIMEOUT = 30.0
_ACQUIRE_POLL = 0.05


def _acquire():
    """Get a pooled connection, waiting briefly if they are all in use."""
    pool = _get_pool()
    deadline = time.monotonic() + _ACQUIRE_TIMEOUT
    while True:
        try:
            return pool.getconn()
        except psycopg2.pool.PoolError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(_ACQUIRE_POLL)


def run_query(sql: str, params=None, use_cache: bool = True) -> list[dict]:
    """Execute a read-only SELECT and return a list of dicts.

    Always hits the database — result caching now happens at the endpoint layer
    (app/core/cache.py). `use_cache` is accepted for backward compatibility with
    existing call sites but is ignored.
    """
    if not sql.strip().upper().startswith(("SELECT", "WITH")):
        raise ValueError("Only SELECT queries are allowed.")

    pool = _get_pool()
    conn = _acquire()
    _report_pool("read", pool)
    broken = False
    caller = metrics.caller_name()
    started = time.perf_counter()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()
        metrics.observe_query("read", sql, time.perf_counter() - started, len(rows), caller)
        return [dict(r) for r in rows]
    except (psycopg2.OperationalError, psycopg2.InterfaceError):
        # The server went away (restart, failover, idle kill). Reusing this
        # connection would turn one blip into a stream of 500s, because the
        # pool would hand the same dead socket to every later request.
        broken = True
        raise
    finally:
        if not broken:
            # Return the connection idle, not mid-transaction: psycopg2 opens one
            # implicitly on execute, and a connection parked "idle in transaction"
            # holds replica resources until statement_timeout.
            try:
                conn.rollback()
            except psycopg2.Error:
                broken = True
        pool.putconn(conn, close=broken)
        _report_pool("read", pool)


def stream_query(sql: str, params=None, itersize: int = 2000):
    """Yield rows from a server-side cursor, never materialising the full set.

    run_query() fetchall()s into a list, which is fine for dashboard-sized
    results and impossible for an export of millions of rows. A named cursor
    keeps the result set on the server and pulls it down in `itersize` chunks,
    so memory stays flat and the first rows arrive without waiting for the last.
    """
    if not sql.strip().upper().startswith(("SELECT", "WITH")):
        raise ValueError("Only SELECT queries are allowed.")

    pool = _get_pool()
    conn = _acquire()
    _report_pool("read", pool)
    broken = False
    caller = metrics.caller_name()
    started = time.perf_counter()
    n = 0
    try:
        # A named cursor is implicitly WITH HOLD-less: it lives inside this
        # transaction, so the connection must not be returned until it is done.
        with conn.cursor(name=f"export_{uuid.uuid4().hex}",
                         cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.itersize = itersize
            cur.execute(sql, params)
            for row in cur:
                n += 1
                yield dict(row)
        metrics.observe_query("read", sql, time.perf_counter() - started, n, caller)
    except (psycopg2.OperationalError, psycopg2.InterfaceError):
        broken = True
        raise
    finally:
        # The caller may abandon this generator mid-export (client disconnects,
        # an exception upstream). GeneratorExit lands here, so the connection is
        # always returned — previously an abandoned export leaked it.
        if not broken:
            try:
                conn.rollback()  # close the implicit transaction the cursor opened
            except psycopg2.Error:
                broken = True
        pool.putconn(conn, close=broken)
        _report_pool("read", pool)


def run_write_tx(fn):
    """Run ``fn(cursor)`` on the write pool inside ONE transaction and return
    its result. Commits when ``fn`` returns, rolls back if it raises. For
    multi-statement writes that must land together (e.g. an upload that
    closes old rows and inserts new ones with ``execute_values``). Same
    conventions as :func:`run_write`: `qcm` schema only, bound parameters."""
    pool = _get_write_pool()
    conn = _acquire_write()
    _report_pool("write", pool)
    broken = False
    try:
        with conn.cursor() as cur:
            result = fn(cur)
        conn.commit()
        return result
    except (psycopg2.OperationalError, psycopg2.InterfaceError):
        broken = True
        try:
            conn.rollback()
        except psycopg2.Error:
            pass
        raise
    except BaseException:
        try:
            conn.rollback()
        except psycopg2.Error:
            broken = True
        raise
    finally:
        pool.putconn(conn, close=broken)
        _report_pool("write", pool)
