"""Unit tests for app.services.users.

The service owns the domain rules: role whitelist, last-superadmin guards,
audit trail, and now the password-policy check + token-version bump on
reset. The repo is faked in-memory per test; the audit writer is spied on.
"""
from __future__ import annotations

import pytest
from fastapi import HTTPException

from app.core.roles import Role, UserPrincipal
from app.services import users as users_service


# ── Fakes ──────────────────────────────────────────────────────────────────

class _FakeRepo:
    def __init__(self, users):
        self._users = {u["id"]: dict(u) for u in users}
        self._token_versions = {u["id"]: 1 for u in users}
        self.last_update = None

    def fetch_by_id(self, user_id):
        return dict(self._users[user_id]) if user_id in self._users else None

    def find_id_by_username(self, username):
        for u in self._users.values():
            if u["username"].lower() == (username or "").lower():
                return u["id"]
        return None

    def count_other_active_superadmins(self, exclude_user_id):
        return sum(
            1
            for u in self._users.values()
            if u["role"] == "superadmin"
            and u.get("disabled_at") is None
            and u["id"] != exclude_user_id
        )

    def update_role(self, user_id, role):
        self._users[user_id]["role"] = role
        self.last_update = ("role", user_id, role)
        return 1

    def update_password(self, user_id, password_hash):
        self._users[user_id]["password_hash"] = password_hash
        self.last_update = ("password", user_id, password_hash)
        return 1

    def set_disabled(self, user_id, disabled):
        self._users[user_id]["disabled_at"] = "2026-01-01" if disabled else None
        self.last_update = ("disabled", user_id, disabled)
        return 1

    def bump_token_version(self, user_id):
        self._token_versions[user_id] = self._token_versions.get(user_id, 1) + 1
        return 1


class _FakeAudit:
    def __init__(self):
        self.rows = []

    def write(self, action, outcome, *, request=None, actor=None, metadata=None, **kw):
        self.rows.append({"action": action, "outcome": outcome,
                          "actor": actor.username if actor else None,
                          "metadata": metadata or {}})


class _FakeRequest:
    pass


def _principal(name="root", role=Role.SUPERADMIN, group="Admins"):
    return UserPrincipal(username=name, role=role, group_name=group,
                         permissions=frozenset())


# ── Fixtures ───────────────────────────────────────────────────────────────

@pytest.fixture
def patched(monkeypatch):
    """Patches the repo + audit modules the service imports. Returns
    (repo, audit) so tests can assert on their state."""
    repo = _FakeRepo([
        {"id": 1, "username": "root", "role": "superadmin", "disabled_at": None},
        {"id": 2, "username": "alice", "role": "admin", "disabled_at": None},
        {"id": 3, "username": "bob", "role": "viewer", "disabled_at": None},
    ])
    audit = _FakeAudit()
    monkeypatch.setattr(users_service, "users_repo", repo)
    monkeypatch.setattr(users_service, "audit", audit)
    # hash_password is slow (PBKDF2 240k iters); stub for the test.
    monkeypatch.setattr(users_service, "hash_password", lambda pw: f"hash::{pw}")
    return repo, audit


# ── change_role ────────────────────────────────────────────────────────────

def test_change_role_happy_path(patched):
    repo, audit = patched
    out = users_service.change_role(
        user_id=3, raw_role="admin",
        actor=_principal("root"), request=_FakeRequest(),
    )
    assert out["ok"] is True
    assert repo.fetch_by_id(3)["role"] == "admin"
    assert audit.rows[-1]["action"] == "admin.user.role_changed"
    assert audit.rows[-1]["metadata"]["new_role"] == "admin"


def test_change_role_normalizes_case_and_whitespace(patched):
    repo, _ = patched
    users_service.change_role(
        user_id=3, raw_role="  ADMIN  ",
        actor=_principal("root"), request=_FakeRequest(),
    )
    assert repo.fetch_by_id(3)["role"] == "admin"


def test_change_role_rejects_unknown_role(patched):
    with pytest.raises(HTTPException) as exc:
        users_service.change_role(
            user_id=3, raw_role="godmode",
            actor=_principal("root"), request=_FakeRequest(),
        )
    assert exc.value.status_code == 400


def test_change_role_404_on_missing_user(patched):
    with pytest.raises(HTTPException) as exc:
        users_service.change_role(
            user_id=999, raw_role="admin",
            actor=_principal("root"), request=_FakeRequest(),
        )
    assert exc.value.status_code == 404


def test_change_role_blocks_only_superadmin_self_demote(patched):
    # root is the only superadmin → cannot demote self.
    with pytest.raises(HTTPException) as exc:
        users_service.change_role(
            user_id=1, raw_role="admin",
            actor=_principal("root"), request=_FakeRequest(),
        )
    assert exc.value.status_code == 400
    assert "only superadmin" in exc.value.detail.lower()


def test_change_role_allows_self_demote_when_another_superadmin_exists(patched):
    repo, _ = patched
    # Promote alice to superadmin first.
    users_service.change_role(
        user_id=2, raw_role="superadmin",
        actor=_principal("root"), request=_FakeRequest(),
    )
    # Now root can safely step down.
    users_service.change_role(
        user_id=1, raw_role="admin",
        actor=_principal("root"), request=_FakeRequest(),
    )
    assert repo.fetch_by_id(1)["role"] == "admin"


# ── reset_password ─────────────────────────────────────────────────────────

def test_reset_password_happy_path_bumps_token_version(patched):
    repo, audit = patched
    before = repo._token_versions[3]
    out = users_service.reset_password(
        user_id=3, new_password="Fresh!Pass2026",
        actor=_principal("root"), request=_FakeRequest(),
    )
    assert out["ok"] is True
    assert repo.fetch_by_id(3)["password_hash"] == "hash::Fresh!Pass2026"
    assert repo._token_versions[3] == before + 1, (
        "reset must invalidate existing sessions"
    )
    assert audit.rows[-1]["action"] == "admin.user.password_reset"


def test_reset_password_rejects_weak_password(patched):
    with pytest.raises(HTTPException) as exc:
        users_service.reset_password(
            user_id=3, new_password="short",
            actor=_principal("root"), request=_FakeRequest(),
        )
    assert exc.value.status_code == 400


def test_reset_password_rejects_password_containing_username(patched):
    with pytest.raises(HTTPException):
        users_service.reset_password(
            user_id=3, new_password="BobLovesPass2026!",
            actor=_principal("root"), request=_FakeRequest(),
        )


# ── set_disabled ───────────────────────────────────────────────────────────

def test_set_disabled_happy_path(patched):
    repo, audit = patched
    users_service.set_disabled(
        user_id=3, disabled=True,
        actor=_principal("root"), request=_FakeRequest(),
    )
    assert repo.fetch_by_id(3)["disabled_at"] is not None
    assert audit.rows[-1]["action"] == "admin.user.disabled"
    assert audit.rows[-1]["metadata"]["disabled"] is True


def test_set_disabled_blocks_disabling_only_superadmin(patched):
    with pytest.raises(HTTPException) as exc:
        users_service.set_disabled(
            user_id=1, disabled=True,
            actor=_principal("root"), request=_FakeRequest(),
        )
    assert exc.value.status_code == 400
    assert "only superadmin" in exc.value.detail.lower()


def test_set_disabled_allows_enable_even_if_only_superadmin(patched):
    # Enabling (disabled=False) should never trigger the guard.
    users_service.set_disabled(
        user_id=1, disabled=False,
        actor=_principal("root"), request=_FakeRequest(),
    )


# ── force_logout ───────────────────────────────────────────────────────────

def test_force_logout_bumps_token_version(patched):
    repo, audit = patched
    before = repo._token_versions[3]
    users_service.force_logout(
        user_id=3, actor=_principal("root"), request=_FakeRequest(),
    )
    assert repo._token_versions[3] == before + 1
    assert audit.rows[-1]["action"] == "admin.user.force_logout"


def test_force_logout_404_on_missing(patched):
    with pytest.raises(HTTPException) as exc:
        users_service.force_logout(
            user_id=999, actor=_principal("root"), request=_FakeRequest(),
        )
    assert exc.value.status_code == 404
