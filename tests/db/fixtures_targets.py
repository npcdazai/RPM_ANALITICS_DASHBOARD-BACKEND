"""Day-wise target uploads for the Target page parity cases (qcm.intel_daily_targets).

Loaded by scripts/intel_parity/run.py --rebuild (any tests/db/fixtures_*.py
with load(conn)). November 2026 days 1-10 get uploaded values; some metrics
are left out so the "monthly ÷ days" fallback is exercised on the same days.
"""
from datetime import date


def load(conn) -> int:
    rows = []
    for d in range(1, 11):
        day = date(2026, 11, d)
        rows += [(day, "signups", 6 + d), (day, "af", 2 + d % 3), (day, "disb_amount", 15000 + 1000 * d)]
        if d % 2:
            rows += [(day, "disb_count", 2), (day, "coll_amount", 5000)]
    with conn.cursor() as cur:
        cur.executemany("INSERT INTO qcm.intel_daily_targets (day, metric, value, uploaded_by) "
                        "VALUES (%s, %s, %s, 'fixture') ON CONFLICT (day, metric) DO UPDATE SET value = EXCLUDED.value",
                        rows)
    conn.commit()
    return len(rows)
