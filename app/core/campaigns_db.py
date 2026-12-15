"""
Read-only connection pool for the portal's WhatsApp campaign DB (quickmoney_campaigns).

Used ONLY by the import worker (app/workers/campaigns_import.py) — never on the
request path: the campaigns page reads the analytics.* copies. Kept separate
from app/core/database.py: different server, optional, created on first use.
Same pattern as app/core/leadops.py.

The portal's campaigns.sync TRUNCATEs and reloads qm_events every 30 minutes;
the worker runs offset from it so reads never wait on that reload.
"""

import threading
import time
from contextlib import contextmanager

import psycopg2
import psycopg2.extras
import psycopg2.pool

from app.core.config import (
    CAMPAIGNS_DB_HOST, CAMPAIGNS_DB_PORT, CAMPAIGNS_DB_USER, CAMPAIGNS_DB_PASSWORD, CAMPAIGNS_DB_NAME,
    CAMPAIGNS_DB_CONNECT_TIMEOUT,
)

_STATEMENT_TIMEOUT_MS = 60_000
_ACQUIRE_TIMEOUT = 15.0
_ACQUIRE_POLL = 0.05

_pool = None
_pool_lock = threading.Lock()


class CampaignsDbUnavailable(RuntimeError):
    """The campaign DB is not configured or cannot be reached."""


def is_configured() -> bool:
    return all((CAMPAIGNS_DB_HOST, CAMPAIGNS_DB_USER, CAMPAIGNS_DB_PASSWORD, CAMPAIGNS_DB_NAME))


def _get_pool():
    global _pool
    if _pool is not None:
        return _pool
    if not is_configured():
        raise CampaignsDbUnavailable("campaign DB is not configured (CAMPAIGNS_DB_* in backend/.env)")
    with _pool_lock:
        if _pool is None:
            try:
                _pool = psycopg2.pool.ThreadedConnectionPool(
                    minconn=1, maxconn=2,
                    host=CAMPAIGNS_DB_HOST, port=CAMPAIGNS_DB_PORT, user=CAMPAIGNS_DB_USER,
                    password=CAMPAIGNS_DB_PASSWORD, dbname=CAMPAIGNS_DB_NAME, connect_timeout=CAMPAIGNS_DB_CONNECT_TIMEOUT,
                    options=("-c default_transaction_read_only=on"
                             " -c timezone=Asia/Kolkata"
                             f" -c statement_timeout={_STATEMENT_TIMEOUT_MS}"),
                )
            except psycopg2.OperationalError as exc:
                raise CampaignsDbUnavailable(f"Cannot connect to the campaign DB: {exc}") from exc
    return _pool


@contextmanager
def connection():
    """A read-only connection from the pool (one transaction; rolled back on release)."""
    pool = _get_pool()
    deadline = time.monotonic() + _ACQUIRE_TIMEOUT
    while True:
        try:
            conn = pool.getconn()
            break
        except psycopg2.pool.PoolError:
            if time.monotonic() >= deadline:
                raise CampaignsDbUnavailable("campaign DB connection pool exhausted")
            time.sleep(_ACQUIRE_POLL)
    broken = False
    try:
        yield conn
    except (psycopg2.OperationalError, psycopg2.InterfaceError) as exc:
        broken = True
        raise CampaignsDbUnavailable(f"campaign DB query failed: {exc}") from exc
    finally:
        if not broken:
            try:
                conn.rollback()
            except psycopg2.Error:
                broken = True
        pool.putconn(conn, close=broken)


def campaigns_query(sql: str, params=None) -> list[dict]:
    """Run a read-only SELECT and return a list of dicts."""
    if not sql.strip().upper().startswith(("SELECT", "WITH")):
        raise ValueError("Only SELECT queries are allowed.")
    with connection() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(sql, params)
        return [dict(r) for r in cur.fetchall()]
