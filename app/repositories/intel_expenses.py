"""qcm.intel_expenses (migration 012) — manual expenses on the Revenue &
expenses page. Ported from Mis_portal_manish/intel/ops.py:905-919."""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from app.core.database import run_query, run_write


def expenses(d0: str | None = None, d1: str | None = None) -> list[dict]:
    try:
        if d0:
            rows = run_query("SELECT id, day, category, description, amount, created_by, created_at "
                             "FROM qcm.intel_expenses WHERE day BETWEEN %(a)s::date AND %(b)s::date "
                             "ORDER BY day DESC, id DESC", {"a": d0, "b": d1})
        else:
            rows = run_query("SELECT id, day, category, description, amount, created_by, created_at "
                             "FROM qcm.intel_expenses ORDER BY day DESC, id DESC")
    except Exception:  # noqa: BLE001 — table missing = no expenses
        return []
    return [{k: (float(v) if isinstance(v, Decimal) else v) for k, v in r.items()} for r in rows]


def add(day: str, category: str, description: str | None, amount: float, who: str | None = None) -> None:
    if not category or amount is None:
        raise ValueError("category and amount are required")
    d = date.fromisoformat(str(day)[:10])
    run_write("INSERT INTO qcm.intel_expenses (day, category, description, amount, created_by) "
              "VALUES (%s, %s, %s, %s, %s)",
              (d, category.strip()[:80], (description or "").strip()[:300], float(amount), who))


def delete(eid: int) -> int:
    return run_write("DELETE FROM qcm.intel_expenses WHERE id = %s", (int(eid),))
