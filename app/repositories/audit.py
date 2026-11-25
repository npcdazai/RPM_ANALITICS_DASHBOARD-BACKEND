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
      AND (%(before_ts)s::timestamptz IS NULL
           OR (ts, id) < (%(before_ts)s::timestamptz, %(before_id)s::bigint))
    ORDER BY ts DESC, id DESC
    LIMIT %(limit)s
    OFFSET %(offset)s
"""


_SQL_BASE = """
    SELECT id, id AS _id, ts, request_id, actor_username, actor_role, action, outcome, client_ip,
           metadata::text AS metadata
    FROM qcm.audit
    WHERE (%(action_prefix)s IS NULL
           OR action LIKE %(action_prefix)s || '%%')
      AND (%(actor)s IS NULL
           OR lower(actor_username) = lower(%(actor)s))
      AND (%(outcome)s IS NULL OR outcome = %(outcome)s)
      AND (%(since)s IS NULL OR ts >= %(since)s)
"""


def page(spec, req, *, action_prefix=None, actor=None, outcome=None, since=None) -> dict:
    """One page of the audit log on the shared paging contract
    (app/services/_paging.py), same filters as list_recent, with a total."""
    from app.services import _paging as PG
    try:
        return PG.paged_query(_SQL_BASE, {"action_prefix": action_prefix, "actor": actor,
                                          "outcome": outcome, "since": since}, spec, req)
    except psycopg2.errors.UndefinedTable:
        return PG.envelope([], 0, req)


def list_recent(
    *,
    limit: int = 100,
    offset: int = 0,
    action_prefix: Optional[str] = None,
    actor: Optional[str] = None,
    outcome: Optional[str] = None,
    since: Optional[str] = None,
    before_ts: Optional[str] = None,
    before_id: Optional[int] = None,
) -> list[dict[str, Any]]:
    """Newest first. Two pagination styles:

    * keyset (preferred): pass `before_ts` + `before_id` from the last row of
      the previous page. Cost stays flat however deep the user pages.
    * offset (kept for backward compatibility): `offset` rows are skipped,
      which costs O(offset).
    """
    keyset = before_ts is not None and before_id is not None
    try:
        return run_query(
            _SQL_LIST,
            {
                "limit": max(1, min(int(limit), 500)),
                "offset": 0 if keyset else max(0, int(offset)),
                "action_prefix": action_prefix,
                "actor": actor,
                "outcome": outcome,
                "since": since,
                "before_ts": before_ts if keyset else None,
                "before_id": int(before_id) if keyset else None,
            },
        )
    except psycopg2.errors.UndefinedTable:
        # Pre-migration: no table, no rows.
        return []
