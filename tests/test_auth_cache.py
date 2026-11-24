"""Auth-state cache + token validation (no DB, no Redis — fakes only)."""
import json

import pytest

from app.core import auth_cache, cache, security
from app.core.roles import Role, UserPrincipal
from app.repositories import app_users as users_repo
from tests.fakes import FakeRedis


@pytest.fixture()
def fake_redis(monkeypatch):
    r = FakeRedis()
    monkeypatch.setattr(cache, "_client", r)
    monkeypatch.setattr(cache, "_redis_ok", True)
    return r


@pytest.fixture()
def db(monkeypatch):
    """Fake qcm.app_users state + call counter for the single auth query."""
    state = {"alice": {"disabled": False, "token_version": 3, "group_name": "Finance",
                       "permissions": ["dash.fees", "dash.overview"]}}
    calls = {"n": 0}

    def fetch_auth_state(username):
        calls["n"] += 1
        row = state.get(username.lower())
        return dict(row) if row else None

    monkeypatch.setattr(users_repo, "fetch_auth_state", fetch_auth_state)
    return state, calls


def _token(sub="alice", tv=3, role=Role.VIEWER):
    import jwt, datetime
    from app.core.config import JWT_SECRET
    now = datetime.datetime.now(datetime.timezone.utc)
    payload = {"sub": sub, "role": role.label, "iat": now,
               "exp": now + datetime.timedelta(hours=1)}
    if tv is not None:
        payload["tv"] = tv
    return jwt.encode(payload, JWT_SECRET, algorithm="HS256")


def test_second_validation_is_a_cache_hit(fake_redis, db):
    _, calls = db
    p1 = security.authenticate_token(_token())
    p2 = security.authenticate_token(_token())
    assert isinstance(p1, UserPrincipal) and p1 == p2
    assert p1.permissions == frozenset({"dash.fees", "dash.overview"})
    assert p1.group_name == "Finance"
    assert calls["n"] == 1          # was 4 queries per validation before


def test_disable_is_immediate_after_invalidation(fake_redis, db):
    state, _ = db
    assert security.authenticate_token(_token()) is not None
    state["alice"]["disabled"] = True
    auth_cache.invalidate_user("Alice")       # case-insensitive key
    assert security.authenticate_token(_token()) is None


def test_force_logout_token_version_mismatch(fake_redis, db):
    state, _ = db
    tok = _token(tv=3)
    assert security.authenticate_token(tok) is not None
    state["alice"]["token_version"] = 4
    auth_cache.invalidate_user("alice")
    assert security.authenticate_token(tok) is None
    assert security.authenticate_token(_token(tv=4)) is not None


def test_group_permission_change_via_epoch(fake_redis, db):
    state, calls = db
    security.authenticate_token(_token())
    state["alice"]["permissions"] = ["dash.overview"]
    auth_cache.invalidate_all()
    p = security.authenticate_token(_token())
    assert p.permissions == frozenset({"dash.overview"})
    assert calls["n"] == 2


def test_env_fallback_user_is_never_disabled(fake_redis, db):
    p = security.authenticate_token(_token(sub="envadmin", tv=None, role=Role.SUPERADMIN))
    assert p is not None and p.role == Role.SUPERADMIN and p.permissions == frozenset()


def test_redis_down_falls_back_to_db_every_time(monkeypatch, db):
    _, calls = db
    monkeypatch.setattr(cache, "_client", None)
    monkeypatch.setattr(cache, "_redis_ok", False)
    for _ in range(3):
        assert security.authenticate_token(_token()) is not None
    assert calls["n"] == 3


def test_redis_errors_fall_back_to_db(fake_redis, db):
    fake_redis.fail = True
    assert security.authenticate_token(_token()) is not None
    auth_cache.invalidate_user("alice")   # must not raise either


def test_cached_value_holds_no_secrets(fake_redis, db):
    tok = _token()
    security.authenticate_token(tok)
    stored = [v for k, v in fake_redis.data.items() if k.startswith("qm:auth:v1:")]
    assert len(stored) == 1
    assert set(json.loads(stored[0])) == {"x", "d", "tv", "g", "p", "e"}
    assert "alice" not in "".join(fake_redis.data)        # username hashed in key
    assert tok not in stored[0]


def test_ttl_is_bounded(fake_redis, db):
    security.authenticate_token(_token())
    key = next(k for k in fake_redis.data if k.startswith("qm:auth:v1:"))
    import time
    assert 0 < fake_redis.exp[key] - time.time() <= auth_cache.AUTH_CACHE_TTL_SECONDS


def test_invalid_or_expired_token_rejected_without_lookup(fake_redis, db):
    _, calls = db
    assert security.authenticate_token("not-a-jwt") is None
    assert security.authenticate_token(None) is None
    assert calls["n"] == 0


def test_token_subject_needs_valid_signature():
    assert security.token_subject(_token()) == "alice"
    assert security.token_subject(_token()[:-3] + "abc") is None
    assert security.token_subject("garbage") is None


def test_admin_disable_invalidates(fake_redis, db, monkeypatch):
    """users.set_disabled deletes the cached entry right after the write."""
    from app.services import users as users_service, audit
    state, _ = db
    security.authenticate_token(_token())
    monkeypatch.setattr(users_repo, "fetch_by_id",
                        lambda uid: {"id": 7, "username": "alice", "role": "viewer"})
    monkeypatch.setattr(users_repo, "set_disabled",
                        lambda uid, d: state["alice"].__setitem__("disabled", d))
    monkeypatch.setattr(audit, "write", lambda *a, **k: None)
    actor = UserPrincipal(username="root", role=Role.SUPERADMIN)
    users_service.set_disabled(user_id=7, disabled=True, actor=actor, request=None)
    assert security.authenticate_token(_token()) is None
