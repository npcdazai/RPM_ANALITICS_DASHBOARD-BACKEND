"""Read pool: lazy start, connection reuse, idle recycle, one retry on a dead connection (no DB)."""
import psycopg2
import psycopg2.extensions as ext
import pytest

import app.core.database as DB

OPENED = []


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        if self.conn.fail:
            exc, self.conn.fail = self.conn.fail, None
            if getattr(exc, "kill", False):
                self.conn.closed = 2
            raise exc

    def fetchall(self):
        return [{"one": 1}]


class FakeConn:
    def __init__(self):
        self.closed = 0
        self.fail = None
        OPENED.append(self)

    class info:
        transaction_status = ext.TRANSACTION_STATUS_IDLE

    def cursor(self, cursor_factory=None):
        return FakeCursor(self)

    def rollback(self):
        pass

    def close(self):
        self.closed = 1


@pytest.fixture
def pool(monkeypatch):
    OPENED.clear()
    monkeypatch.setattr(psycopg2, "connect", lambda *a, **k: FakeConn())
    p = DB._ReusePool(3, maxconn=4)
    monkeypatch.setattr(DB, "_pool", p)
    return p


def test_starts_empty_and_reuses_connections(pool):
    assert OPENED == []                                   # lazy: nothing opened at creation
    for _ in range(5):
        assert DB.run_query("SELECT 1") == [{"one": 1}]
    assert len(OPENED) == 1                               # one connection served all five queries


def test_keeps_at_most_keep_idle(pool):
    conns = [pool.getconn() for _ in range(4)]
    for c in conns:
        pool.putconn(c)
    assert sum(1 for c in OPENED if not c.closed) == 3    # 4th returned connection closed


def test_idle_connection_recycled(pool, monkeypatch):
    DB.run_query("SELECT 1")
    first = OPENED[0]
    monkeypatch.setattr(DB, "_IDLE_RECYCLE_SECONDS", -1.0)   # everything counts as too old
    DB.run_query("SELECT 1")
    assert first.closed and len(OPENED) == 2


def test_dead_connection_retried_once_on_new_one(pool):
    DB.run_query("SELECT 1")
    dead = psycopg2.OperationalError("server closed the connection unexpectedly")
    dead.kill = True
    OPENED[0].fail = dead
    assert DB.run_query("SELECT 1") == [{"one": 1}]       # transparently retried
    assert OPENED[0].closed and len(OPENED) == 2


def test_timeout_is_not_retried(pool):
    DB.run_query("SELECT 1")
    OPENED[0].fail = psycopg2.errors.QueryCanceled("canceling statement due to statement timeout")
    with pytest.raises(psycopg2.errors.QueryCanceled):
        DB.run_query("SELECT 1")
    assert len(OPENED) == 1                               # no second attempt


def test_sql_error_is_not_retried(pool):
    DB.run_query("SELECT 1")
    OPENED[0].fail = psycopg2.ProgrammingError("syntax error")
    with pytest.raises(psycopg2.ProgrammingError):
        DB.run_query("SELECT 1")
    assert len(OPENED) == 1
