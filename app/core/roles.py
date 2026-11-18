"""Role model for RBAC (POR Track 1 Phase A1).

Three roles, additive: `viewer ⊂ admin ⊂ superadmin`. One role per user.
Multi-role support is a deliberate non-goal — if that becomes a requirement
later, promote from `IntEnum` to a flag field and update `require_role`.

`UserPrincipal` is the single authenticated-caller object shuttled from
`authenticate_token` → `require_auth` / `require_role` → the handler.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import IntEnum
from typing import FrozenSet


class Role(IntEnum):
    """Privilege tier (Track 1). Ordered so `require_role(min)` is a simple
    `>=` comparison. Orthogonal to the group-based permission matrix (Track 3)
    — the tier decides *administrative* capability; the group decides which
    *dashboard pages* the user can see."""
    VIEWER = 1
    ADMIN = 2
    SUPERADMIN = 3

    @classmethod
    def parse(cls, value: str | None) -> "Role":
        """String → Role. Case-insensitive. Falls back to VIEWER on any
        unknown or missing value — the safest default (least privilege)."""
        if not value:
            return cls.VIEWER
        try:
            return cls[value.strip().upper()]
        except KeyError:
            return cls.VIEWER

    @property
    def label(self) -> str:
        """Lowercase name for JWT claims, logs, and the frontend."""
        return self.name.lower()


@dataclass(frozen=True)
class UserPrincipal:
    """A validated caller. Frozen so handlers can't mutate it mid-request.

    Carries both axes (see Track 3 BRD §15):
      * `role` — administrative tier (require_role).
      * `permissions` — the set of dashboard-page keys the user's group
        grants (require_permission). Empty set = user has no group yet /
        matrix tables are missing; downstream `has_permission` returns
        False for every check.
    """
    username: str
    role: Role
    permissions: FrozenSet[str] = field(default_factory=frozenset)
    group_name: str | None = None

    @property
    def role_label(self) -> str:
        return self.role.label

    def has_permission(self, key: str) -> bool:
        return key in self.permissions
