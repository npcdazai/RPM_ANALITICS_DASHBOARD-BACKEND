"""Read-only connection pool for the RapidMoney operational database.

RapidMoney's own tables (rapidmoney_*) live on a different server from the
dashboard's qcm/analytics schemas, so they get their own pool -- the same
pattern as app/core/campaigns_db.py and app/core/leadops.py.

Read-only is enforced on the connection (`default_transaction_read_only=on`),
not merely by convention: the dashboard must never write to a lender's
production database, and the account it uses has no DDL rights there anyway.

Timestamps: RapidMoney stores naive `timestamp` already in IST (verified from
the data -- sign-ups peak at 12:00 and trough at 04:00). The session runs with
timezone=Asia/Kolkata and queries treat those values as IST directly; there is
no UTC conversion to undo.
"""
from __future__ import annotations

import threading
import time
from contextlib import contextmanager

import psycopg2
import psycopg2.extras
import psycopg2.pool

from app.core.config import (
    RPM_DB_HOST, RPM_DB_PORT, RPM_DB_USER, RPM_DB_PASSWORD, RPM_DB_NAME,
    RPM_DB_CONNECT_TIMEOUT,
)

_STATEMENT_TIMEOUT_MS = 120_000      # RapidMoney is ~6x QuickMoney; aggregates take longer
_ACQUIRE_TIMEOUT = 15.0
_ACQUIRE_POLL = 0.05

_pool = None
_pool_lock = threading.Lock()


class RpmDbUnavailable(RuntimeError):
    """The RapidMoney database is not configured or cannot be reached."""


def is_configured() -> bool:
    return all((RPM_DB_HOST, RPM_DB_USER, RPM_DB_PASSWORD, RPM_DB_NAME))


def _get_pool():
    global _pool
    if _pool is not None:
        return _pool
    if not is_configured():
        raise RpmDbUnavailable("RapidMoney DB is not configured (RPM_DB_* in backend/.env)")
    with _pool_lock:
        if _pool is None:
            try:
                _pool = psycopg2.pool.ThreadedConnectionPool(
                    minconn=1, maxconn=6,
                    host=RPM_DB_HOST, port=RPM_DB_PORT, user=RPM_DB_USER,
                    password=RPM_DB_PASSWORD, dbname=RPM_DB_NAME,
                    connect_timeout=RPM_DB_CONNECT_TIMEOUT,
                    options=("-c default_transaction_read_only=on"
                             " -c timezone=Asia/Kolkata"
                             f" -c statement_timeout={_STATEMENT_TIMEOUT_MS}"),
                )
            except psycopg2.OperationalError as exc:
                raise RpmDbUnavailable(f"Cannot connect to the RapidMoney DB: {exc}") from exc
    return _pool


@contextmanager
def connection():
    """A read-only connection from the pool (one transaction, rolled back on release)."""
    pool = _get_pool()
    deadline = time.monotonic() + _ACQUIRE_TIMEOUT
    while True:
        try:
            conn = pool.getconn()
            break
        except psycopg2.pool.PoolError:
            if time.monotonic() >= deadline:
                raise RpmDbUnavailable("RapidMoney DB connection pool exhausted")
            time.sleep(_ACQUIRE_POLL)
    broken = False
    try:
        yield conn
    except (psycopg2.OperationalError, psycopg2.InterfaceError) as exc:
        broken = True
        raise RpmDbUnavailable(f"RapidMoney DB query failed: {exc}") from exc
    finally:
        if not broken:
            try:
                conn.rollback()
            except psycopg2.Error:
                broken = True
        pool.putconn(conn, close=broken)


def rpm_query(sql: str, params=None) -> list[dict]:
    """Run a read-only SELECT against RapidMoney and return a list of dicts."""
    if not sql.strip().upper().startswith(("SELECT", "WITH")):
        raise ValueError("Only SELECT queries are allowed.")
    with connection() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(sql, params)
        return [dict(r) for r in cur.fetchall()]


def rpm_one(sql: str, params=None) -> dict:
    rows = rpm_query(sql, params)
    return rows[0] if rows else {}


def close_pool() -> None:
    global _pool
    with _pool_lock:
        if _pool is not None:
            try:
                _pool.closeall()
            finally:
                _pool = None
