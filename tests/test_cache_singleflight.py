"""Endpoint cache: one computation per key however many concurrent callers,
and waiters never start a duplicate computation while the lock is held."""
import threading
import time

import pytest

from app.core import cache
from tests.fakes import FakeRedis


@pytest.fixture()
def r(monkeypatch):
    fake = FakeRedis()
    monkeypatch.setattr(cache, "_client", fake)
    monkeypatch.setattr(cache, "_redis_ok", True)
    monkeypatch.setattr(cache, "_WAIT_POLL_SECONDS", 0.01)
    return fake


def test_concurrent_misses_compute_once(r):
    calls = {"n": 0}

    def slow():
        calls["n"] += 1
        time.sleep(0.3)
        return {"v": 1}

    out = []
    threads = [threading.Thread(target=lambda: out.append(cache.cached("k1", slow))) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert calls["n"] == 1
    assert out == [{"v": 1}] * 8


def test_waiter_serves_stale_instead_of_duplicating(r, monkeypatch):
    """Lock held by another worker past the deadline + a stale entry exists →
    the waiter returns the stale entry and does NOT run the query."""
    monkeypatch.setattr(cache, "_LIVE_LOCK_TTL", 0.2)
    monkeypatch.setattr(cache, "_WAIT_GRACE_SECONDS", 0.2)
    r.set("qm:v:k2", '{"g": "-5", "t": 0, "d": "stale"}')   # older generation → not fresh
    r.set("qm:lock:k2", "someone-else")                      # held, no expiry (stuck holder)
    called = {"n": 0}

    def fn():
        called["n"] += 1
        return "fresh"

    assert cache.cached("k2", fn) == "stale"
    assert called["n"] == 0


def test_dead_holder_lock_expires_and_one_waiter_takes_over(r, monkeypatch):
    monkeypatch.setattr(cache, "_LIVE_LOCK_TTL", 5)
    r.set("qm:lock:k3", "dead", ex=0.15)                    # holder died; lock expires soon
    assert cache.cached("k3", lambda: "computed") == "computed"


def test_redis_down_bypasses(monkeypatch):
    monkeypatch.setattr(cache, "_redis_ok", False)
    assert cache.cached("k4", lambda: 42) == 42


def test_family_bump_and_read(r):
    cache.bump_family("fees", "bre")
    cache.bump_family("fees")
    cache._refresh_family_generations()
    assert cache.family_generations() == {"fees": "2", "bre": "1"}


def test_only_leader_polls_database(r, monkeypatch):
    polls = {"n": 0}

    def wm():
        polls["n"] += 1
        return "0/1"

    monkeypatch.setattr(cache, "_read_watermark", wm)
    r.set(cache._K_LEADER, "another-process", ex=60)        # someone else leads
    r.set(cache._K_GEN, "17")
    cache._refresh_generation()
    assert polls["n"] == 0 and cache.current_generation() == "17"
    r.delete(cache._K_LEADER)                                 # leader gone → we take over
    cache._refresh_generation()
    assert polls["n"] == 1
