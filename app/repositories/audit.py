"""audit — SQL only.

Read-side of the `qcm.audit` table. Writes live in `app/services/audit.py`
(so the writer can degrade to stderr on DB failure without a repo coupling).

Returns rows the admin audit viewer renders directly — metadata is kept as
JSON text so the client can pretty-print it however it likes.
"""
from __future__ import annotations

from typing import Any, Optional

import psycopg2

from app.core.database import run_query


_SQL_LIST = """
    SELECT
        id,
        ts,
        request_id,
        actor_username,
        actor_role,
        action,
        outcome,
        client_ip,
        metadata
    FROM qcm.audit
    WHERE (%(action_prefix)s IS NULL
           OR action LIKE %(action_prefix)s || '%%')
      AND (%(actor)s IS NULL
           OR lower(actor_username) = lower(%(actor)s))
      AND (%(outcome)s IS NULL OR outcome = %(outcome)s)
      AND (%(since)s IS NULL OR ts >= %(since)s)
    ORDER BY ts DESC, id DESC
    LIMIT %(limit)s
    OFFSET %(offset)s
"""


def list_recent(
    *,
    limit: int = 100,
    offset: int = 0,
    action_prefix: Optional[str] = None,
    actor: Optional[str] = None,
    outcome: Optional[str] = None,
    since: Optional[str] = None,
) -> list[dict[str, Any]]:
    try:
        return run_query(
            _SQL_LIST,
            {
                "limit": max(1, min(int(limit), 500)),
                "offset": max(0, int(offset)),
                "action_prefix": action_prefix,
                "actor": actor,
                "outcome": outcome,
                "since": since,
            },
        )
    except psycopg2.errors.UndefinedTable:
        # Pre-migration: no table, no rows.
        return []
