"""Audit writer (POR Track 1 Phase B2 / FR-5, FR-6).

Writes forensic rows to `qcm.audit`. Synchronous within the request path.
On DB failure, degrades to a single-line structured log on stderr so the
record is at least recoverable from the log pipeline; the request itself
never fails because audit failed.

Public API:
    audit.write(action, outcome, *, request=None, actor=None,
                target_kind=None, target_hash=None, metadata=None)

Action naming:
    `<domain>.<event>` — `auth.login_success`, `rbac.access_denied`,
    `export.started`, `admin.<thing>`. Keep stable: the DB index is
    `(action, ts)` and dashboards group on action.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Mapping, Optional

import psycopg2

from app.core.database import run_write
from app.core.pii import redact, redact_mapping
from app.core.roles import UserPrincipal


logger = logging.getLogger("rpm.audit")


_SQL_INSERT = """
    INSERT INTO qcm.audit (
        request_id, actor_username, actor_role,
        action, target_kind, target_hash, outcome,
        client_ip, metadata
    ) VALUES (
        %(request_id)s, %(actor_username)s, %(actor_role)s,
        %(action)s, %(target_kind)s, %(target_hash)s, %(outcome)s,
        %(client_ip)s, %(metadata)s::jsonb
    )
"""


_VALID_OUTCOMES = frozenset(("ok", "failure", "denied"))


def _client_ip_from_request(request) -> Optional[str]:
    if request is None:
        return None
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        return fwd.split(",", 1)[0].strip() or None
    client = getattr(request, "client", None)
    return client.host if client else None


def write(
    action: str,
    outcome: str,
    *,
    request=None,
    actor: Optional[UserPrincipal] = None,
    actor_username: Optional[str] = None,
    target_kind: Optional[str] = None,
    target_hash: Optional[str] = None,
    metadata: Optional[Mapping[str, Any]] = None,
) -> None:
    """Persist one audit row. Never raises — degrades to stderr log on error.

    `actor` takes precedence over `actor_username`; the latter exists so
    login failures (no principal yet) can still record the attempted name
    verbatim.
    """
    if outcome not in _VALID_OUTCOMES:
        logger.error("audit.write: bad outcome %r — dropping row", outcome)
        return

    username = actor.username if actor else actor_username
    role = actor.role_label if actor else None

    # PII redaction applied to both the free-text target hash (if a caller
    # accidentally put a phone in there) and every string leaf in metadata.
    safe_target_hash = redact(target_hash) if target_hash else None
    safe_metadata = redact_mapping(metadata or {})

    params = {
        "request_id": getattr(getattr(request, "state", None), "request_id", None),
        "actor_username": redact(username) if username else None,
        "actor_role": role,
        "action": action,
        "target_kind": target_kind,
        "target_hash": safe_target_hash,
        "outcome": outcome,
        "client_ip": _client_ip_from_request(request),
        "metadata": json.dumps(safe_metadata, separators=(",", ":"),
                               ensure_ascii=False),
    }

    try:
        run_write(_SQL_INSERT, params)
    except (psycopg2.Error, ValueError) as exc:
        # Degraded path: at least emit the row so an ops tail can scrape it.
        # No new PII can enter here — everything in `params` has already been
        # redacted above.
        logger.error(
            "audit.write failed (%s) — row shadowed to log: %s",
            type(exc).__name__,
            json.dumps(
                {k: v for k, v in params.items() if k != "metadata"},
                separators=(",", ":"),
            ),
        )
