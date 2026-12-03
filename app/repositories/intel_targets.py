"""Day-wise targets — qcm.intel_daily_targets + qcm.intel_upload_log (migration 012).

Ported from Mis_portal_manish/intel/ops.py:291-356 (daily_targets,
upload_targets, clear_targets). Bound parameters only; an upload is one
transaction (execute_values upsert + log row).
"""
from __future__ import annotations

from datetime import date

from psycopg2.extras import execute_values

from app.core.database import run_query, run_write, run_write_tx

TARGET_METRICS = [("signups", "Journeys started"), ("af", "AF paid"), ("disb_count", "Disbursals"),
                  ("disb_amount", "Disbursal ₹"), ("coll_amount", "Collection ₹")]


def fetch_range(d0: date, d1: date) -> list[dict]:
    return run_query("SELECT day, metric, value FROM qcm.intel_daily_targets "
                     "WHERE day BETWEEN %(d0)s AND %(d1)s", {"d0": d0, "d1": d1})


def version_token() -> str:
    """Cheap data-version token: changes on every upload / clear."""
    try:
        r = run_query("SELECT COUNT(*) AS n, MAX(uploaded_at) AS t, "
                      "COALESCE(SUM(value), 0) AS s FROM qcm.intel_daily_targets")[0]
        return f"{r['n']}_{r['t'].timestamp() if r['t'] else 0}_{float(r['s'])}"
    except Exception:  # noqa: BLE001 — table missing (012 not applied) = no uploads
        return "none"


def upsert(rows: list[tuple], who: str | None, month: str, note: str) -> int:
    """rows: [(day, metric, value)]. Returns the number of values written.
    A (day, metric) given twice keeps the last value — the portal upserts row
    by row; one multi-row INSERT … ON CONFLICT cannot touch a row twice."""
    count = len(rows)
    rows = list({(d, m): (d, m, v) for d, m, v in rows}.values())

    def tx(cur):
        if rows:
            execute_values(cur, """
                INSERT INTO qcm.intel_daily_targets (day, metric, value, uploaded_by)
                VALUES %s
                ON CONFLICT (day, metric) DO UPDATE SET value = EXCLUDED.value,
                    uploaded_at = now(), uploaded_by = EXCLUDED.uploaded_by""",
                           [(d, m, v, who) for d, m, v in rows])
        cur.execute("INSERT INTO qcm.intel_upload_log (kind, month, rows, uploaded_by, note) "
                    "VALUES ('daily_targets', %s, %s, %s, %s)", (month, count, who, note))
        return count
    return run_write_tx(tx)


def clear(d0: date, d1: date) -> int:
    return run_write("DELETE FROM qcm.intel_daily_targets WHERE day BETWEEN %s AND %s", (d0, d1))
