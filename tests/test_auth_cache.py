"""Auth-state cache + session token validation (no DB, no Redis: fakes only)."""
import json
import time

import pytest

from app.auth import errors, tokens
from app.auth import repo as auth_repo
from app.core import auth_cache, cache, security
from app.core.roles import Role, UserPrincipal
from tests.fakes import FakeRedis


@pytest.fixture()
def fake_redis(monkeypatch):
    r = FakeRedis()
    monkeypatch.setattr(cache, "_client", r)
    monkeypatch.setattr(cache, "_redis_ok", True)
    return r


def _session_token(sub="alice", tv=3, role=Role.VIEWER, ttl=3600):
    return tokens.sign_token({"sub": sub, "role": role.label, "tv": tv}, ttl, tokens.SESSION)


@pytest.fixture()
def db(monkeypatch):
    """Fake per-user auth state (as app.auth.repo.fetch_auth_state returns it)
    + a call counter. `alice` has one live session for TOKEN."""
    token = _session_token()
    state = {"alice": {"user_id": 7, "email": "alice@example.com", "name": "Alice", "password_set": True,
                       "disabled": False, "token_version": 3, "roles": ["Finance"], "group_name": "Finance",
                       "permissions": ["dash.fees", "dash.overview"],
                       "modules": ["overview", "metrics"],
                       "sessions": {tokens.token_hash(token): int(time.time()) + 3600}}}
    calls = {"n": 0}

    def fetch_auth_state(username):
        calls["n"] += 1
        row = state.get(username.lower())
        return json.loads(json.dumps(row)) if row else None

    monkeypatch.setattr(auth_repo, "fetch_auth_state", fetch_auth_state)
    return state, calls, token


def test_second_validation_is_a_cache_hit(fake_redis, db):
    _, calls, tok = db
    p1 = security.authenticate_token(tok)
    p2 = security.authenticate_token(tok)
    assert isinstance(p1, UserPrincipal) and p1 == p2
    assert p1.permissions == frozenset({"dash.fees", "dash.overview"})
    assert p1.roles == ("Finance",) and p1.user_id == 7
    assert calls["n"] == 1


def test_module_filters_effective_permissions(fake_redis, db):
    state, _, tok = db
    state["alice"]["modules"] = ["metrics"]            # overview module removed
    p = security.authenticate_token(tok)
    assert p.permissions == frozenset({"dash.fees"})
    assert p.has_module("metrics") and not p.has_module("overview")


def test_disable_is_immediate_after_invalidation(fake_redis, db):
    state, _, tok = db
    assert security.authenticate_token(tok) is not None
    state["alice"]["disabled"] = True
    auth_cache.invalidate_user("Alice")       # case-insensitive key
    assert security.validate_token(tok) == (None, errors.ACCOUNT_INACTIVE)


def test_logout_removes_session(fake_redis, db):
    state, _, tok = db
    assert security.authenticate_token(tok) is not None
    state["alice"]["sessions"] = {}
    auth_cache.invalidate_user("alice")
    assert security.validate_token(tok) == (None, errors.INVALID_OR_EXPIRED_TOKEN)


def test_token_without_session_row_rejected(fake_redis, db):
    other = _session_token()                       # valid signature, never recorded
    assert security.validate_token(other) == (None, errors.INVALID_OR_EXPIRED_TOKEN)


def test_expired_session_row_rejected(fake_redis, db):
    state, _, tok = db
    state["alice"]["sessions"] = {tokens.token_hash(tok): int(time.time()) - 5}
    assert security.authenticate_token(tok) is None


def test_force_logout_token_version_mismatch(fake_redis, db):
    state, _, tok = db
    assert security.authenticate_token(tok) is not None
    state["alice"]["token_version"] = 4
    auth_cache.invalidate_user("alice")
    assert security.authenticate_token(tok) is None


def test_non_session_token_types_rejected(fake_redis, db):
    state, _, _ = db
    reset = tokens.sign_token({"sub": "alice", "tv": 3}, 600, tokens.RESET_PASSWORD)
    state["alice"]["sessions"][tokens.token_hash(reset)] = int(time.time()) + 600
    assert security.authenticate_token(reset) is None


def test_role_permission_change_via_epoch(fake_redis, db):
    state, calls, tok = db
    security.authenticate_token(tok)
    state["alice"]["permissions"] = ["dash.overview"]
    auth_cache.invalidate_all()
    p = security.authenticate_token(tok)
    assert p.permissions == frozenset({"dash.overview"})
    assert calls["n"] == 2


def test_env_fallback_user_needs_no_session(fake_redis, db, monkeypatch):
    monkeypatch.setattr(security, "AUTH_CONFIGURED", True)
    monkeypatch.setattr(security, "AUTH_USERNAME", "envadmin")
    p = security.authenticate_token(_session_token(sub="envadmin", tv=None, role=Role.SUPERADMIN))
    assert p is not None and p.role == Role.SUPERADMIN and p.modules is None


def test_deleted_user_token_rejected(fake_redis, db):
    assert security.authenticate_token(_session_token(sub="ghost")) is None


def test_redis_down_falls_back_to_db_every_time(monkeypatch, db):
    _, calls, tok = db
    monkeypatch.setattr(cache, "_client", None)
    monkeypatch.setattr(cache, "_redis_ok", False)
    for _ in range(3):
        assert security.authenticate_token(tok) is not None
    assert calls["n"] == 3


def test_redis_errors_fall_back_to_db(fake_redis, db):
    _, _, tok = db
    fake_redis.fail = True
    assert security.authenticate_token(tok) is not None
    auth_cache.invalidate_user("alice")   # must not raise either


def test_cached_value_holds_no_secrets(fake_redis, db):
    _, _, tok = db
    security.authenticate_token(tok)
    stored = [v for k, v in fake_redis.data.items() if k.startswith("qm:auth:v2:")]
    assert len(stored) == 1
    assert set(json.loads(stored[0])) == {"s", "e"}
    assert "alice" not in "".join(fake_redis.data)        # username hashed in key
    assert tok not in stored[0]                           # only sha256(token) is cached


def test_ttl_is_bounded(fake_redis, db):
    _, _, tok = db
    security.authenticate_token(tok)
    key = next(k for k in fake_redis.data if k.startswith("qm:auth:v2:"))
    assert 0 < fake_redis.exp[key] - time.time() <= auth_cache.AUTH_CACHE_TTL_SECONDS


def test_invalid_or_expired_token_rejected_without_lookup(fake_redis, db):
    _, calls, _ = db
    assert security.authenticate_token("not-a-jwt") is None
    assert security.authenticate_token(None) is None
    assert security.authenticate_token(_session_token(ttl=-10)) is None
    assert calls["n"] == 0


def test_token_subject_needs_valid_signature():
    tok = _session_token()
    assert security.token_subject(tok) == "alice"
    assert security.token_subject(tok[:-3] + "abc") is None
    assert security.token_subject("garbage") is None


def _token(sub="alice", tv=3, role=Role.VIEWER):
    """Signed session token (used by tests/test_rate_limit.py)."""
    return _session_token(sub=sub, tv=tv, role=role)
