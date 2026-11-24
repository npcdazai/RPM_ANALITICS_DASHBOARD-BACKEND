"""Rate limiter: per-user buckets from the verified JWT only (no DB),
atomic counting, 429 past the limit, fail-open when Redis is down."""
import asyncio

import pytest
from starlette.requests import Request
from starlette.responses import PlainTextResponse

from app.core import auth_cache, cache
from app.middleware import rate_limit
from tests.fakes import FakeRedis
from tests.test_auth_cache import _token


def _req(path="/api/overview/kpis", token=None, query=b"", ip="10.0.0.9"):
    headers = []
    if token:
        headers.append((b"authorization", f"Bearer {token}".encode()))
    return Request({"type": "http", "method": "GET", "path": path, "headers": headers,
                    "query_string": query, "client": (ip, 1234), "server": ("t", 80),
                    "scheme": "http", "root_path": ""})


async def _ok(_request):
    return PlainTextResponse("ok")


def _run(mw, req):
    return asyncio.run(mw.dispatch(req, _ok))


@pytest.fixture()
def no_db(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("rate limiter must not touch the database")
    monkeypatch.setattr(auth_cache, "get_auth_state", boom)


def test_bucket_uses_hashed_subject_without_db(no_db):
    key, limit = rate_limit._bucket(_req(token=_token("alice")))
    assert key.startswith("user:") and "alice" not in key
    assert limit == rate_limit.RATE_LIMIT_PER_USER_PER_MIN


def test_bad_token_falls_back_to_ip(no_db):
    key, _ = rate_limit._bucket(_req(token="forged.token.value"))
    assert key == "ip:10.0.0.9"


def test_login_is_ip_keyed(no_db):
    key, limit = rate_limit._bucket(_req(path="/api/auth/login"))
    assert key == "ip:10.0.0.9:login" and limit == rate_limit.RATE_LIMIT_LOGIN_PER_IP_PER_MIN


def test_sse_query_token(no_db):
    tok = _token("alice")
    key, _ = rate_limit._bucket(_req(path="/api/events", query=f"access_token={tok}".encode()))
    assert key.startswith("user:") and key.endswith(":sse")


def test_limit_enforced_with_retry_after(monkeypatch, no_db):
    r = FakeRedis()
    monkeypatch.setattr(cache, "_client", r)
    monkeypatch.setattr(rate_limit, "RATE_LIMIT_PER_USER_PER_MIN", 3)
    mw = rate_limit.RateLimitMiddleware(app=None)
    tok = _token("bob")
    codes = [_run(mw, _req(token=tok)).status_code for _ in range(5)]
    assert codes == [200, 200, 200, 429, 429]
    resp = _run(mw, _req(token=tok))
    assert int(resp.headers["retry-after"]) >= 1
    # The counter key got its TTL on the first hit (atomic INCR+EXPIRE).
    assert all(k in r.exp for k in r.data if k.startswith("qm:rl:"))


def test_fail_open_when_redis_missing_or_erroring(monkeypatch, no_db):
    mw = rate_limit.RateLimitMiddleware(app=None)
    monkeypatch.setattr(cache, "_client", None)
    assert _run(mw, _req(token=_token())).status_code == 200
    r = FakeRedis()
    r.fail = True
    monkeypatch.setattr(cache, "_client", r)
    assert _run(mw, _req(token=_token())).status_code == 200
