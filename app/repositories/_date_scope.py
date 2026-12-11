"""Optional IST day range for whole-page aggregates (N12, 11-Dec-2026).

Drop-off, Credit Score and BRE build every card from a set of all-history
queries over one base table. Instead of threading a WHERE clause through each
of them, `scoped()` swaps `FROM <table>` for a range-filtered subquery that
keeps the table's name, so every select list / GROUP BY stays untouched.

Ranges are IST calendar days, inclusive: `col >= d0 AND col < d1 + 1 day`
(no d0 = open start).
The read session runs with timezone=Asia/Kolkata (app/core/database.py), so
`%(d0)s::date` compared with a timestamptz is midnight IST.
"""
from __future__ import annotations

import re
from datetime import date

RANGE = "(%(d0)s::date IS NULL OR {col} >= %(d0)s::date) AND {col} < %(d1)s::date + 1"


def scoped(sql: str, table: str, subquery: str) -> str:
    """`sql` with every `FROM <table>` replaced by `FROM (<subquery>) <table>`.

    The caller passes params {"d0", "d1"}; literal `%` in the original SQL
    (e.g. LIKE '%mpin%') is doubled so the driver does not read it as a
    placeholder.
    """
    out, n = re.subn(rf"\bFROM\s+{re.escape(table)}\b", f"FROM ({subquery}) {table}", sql.replace("%", "%%"))
    if not n:
        raise ValueError(f"no FROM {table} in query")
    return out


def table_range(table: str, col: str) -> str:
    """Subquery: rows of `table` whose `col` falls in the range."""
    return f"SELECT * FROM {table} WHERE {RANGE.format(col=col)}"


def params(d0: date | None, d1: date | None) -> dict:
    return {"d0": d0, "d1": d1}
