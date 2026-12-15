"""
Read-only connection pool for the LeadOps Postgres (WhatsApp campaign stats).

Kept separate from app/core/database.py: it is a different server, it is
optional, and it must not slow the dashboard's startup. The pool is created on
first use, so a missing or unreachable LeadOps DB only affects the Campaign
page.
"""

import threading
import time

import psycopg2
import psycopg2.extras
import psycopg2.pool

from app.core.config import (
    LEADOPS_HOST, LEADOPS_PORT, LEADOPS_USER, LEADOPS_PASSWORD, LEADOPS_DATABASE,
    LEADOPS_CONNECT_TIMEOUT,
)

# The campaign table is small (tens of thousands of rows), so queries are fast;
# a short timeout stops one slow query from holding a connection.
_STATEMENT_TIMEOUT_MS = 30_000
_ACQUIRE_TIMEOUT = 15.0
_ACQUIRE_POLL = 0.05

_pool = None
_pool_lock = threading.Lock()


class LeadopsUnavailable(RuntimeError):
    """LeadOps is not configured or cannot be reached."""


def is_configured() -> bool:
    return all((LEADOPS_HOST, LEADOPS_USER, LEADOPS_PASSWORD, LEADOPS_DATABASE))


def _get_pool():
    global _pool
    if _pool is not None:
        return _pool
    if not is_configured():
        raise LeadopsUnavailable("LeadOps DB is not configured (LEADOPS_* in backend/.env)")
    with _pool_lock:
        if _pool is None:
            try:
                _pool = psycopg2.pool.ThreadedConnectionPool(
                    minconn=1,
                    maxconn=4,
                    host=LEADOPS_HOST,
                    port=LEADOPS_PORT,
                    user=LEADOPS_USER,
                    password=LEADOPS_PASSWORD,
                    dbname=LEADOPS_DATABASE,
                    connect_timeout=LEADOPS_CONNECT_TIMEOUT,
                    options=(
                        "-c default_transaction_read_only=on"
                        " -c timezone=Asia/Kolkata"
                        f" -c statement_timeout={_STATEMENT_TIMEOUT_MS}"
                    ),
                )
            except psycopg2.OperationalError as exc:
                raise LeadopsUnavailable(f"Cannot connect to LeadOps DB: {exc}") from exc
    return _pool


def leadops_query(sql: str, params=None) -> list[dict]:
    """Run a read-only SELECT on LeadOps and return a list of dicts."""
    if not sql.strip().upper().startswith(("SELECT", "WITH")):
        raise ValueError("Only SELECT queries are allowed.")

    pool = _get_pool()
    deadline = time.monotonic() + _ACQUIRE_TIMEOUT
    while True:
        try:
            conn = pool.getconn()
            break
        except psycopg2.pool.PoolError:
            if time.monotonic() >= deadline:
                raise LeadopsUnavailable("LeadOps connection pool exhausted")
            time.sleep(_ACQUIRE_POLL)

    broken = False
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(sql, params)
            return [dict(r) for r in cur.fetchall()]
    except (psycopg2.OperationalError, psycopg2.InterfaceError) as exc:
        broken = True  # dropped connection: discard it rather than reuse it
        raise LeadopsUnavailable(f"LeadOps query failed: {exc}") from exc
    finally:
        if not broken:
            conn.rollback()  # end the read-only transaction before reuse
        pool.putconn(conn, close=broken)
