"""Fixture rows for the loan-book intel pages (LOCAL DISPOSABLE test DB only).

Auto-loaded by scripts/intel_parity/run.py --rebuild (load(conn)). Adds:
collection allocations with re-allocation history, manual expenses, day-wise
collection / disbursal targets and upload-log rows, all in `qcm`.
Deterministic (own RNG); no real data.
"""
from __future__ import annotations

import random
from datetime import date, timedelta

from psycopg2.extras import execute_values


def load(conn, seed: int = 23) -> dict:
    rng = random.Random(seed)
    with conn.cursor() as cur:
        cur.execute("""SELECT l.loan_number, l.created_at FROM lending_loans l
                       JOIN lending_loan_disbursements d ON d.loan_id = l.loan_id AND d.status = 'completed'
                       WHERE l.status IN ('active', 'closed') AND l.loan_number IS NOT NULL
                       ORDER BY l.loan_number""")
        loans = cur.fetchall()
        alloc = []
        for i, (ln, created) in enumerate(loans[:24]):
            start = created + timedelta(days=rng.uniform(10, 40))
            typ = rng.choice(["Self", "Agency"])
            agency = rng.choice(["ABC Recoveries", "Zed Collect"]) if typ == "Agency" else None
            agent = rng.choice(["Priya", "Ramesh", None])
            if i % 4 == 0:   # re-allocated once: closed row + open row
                switch = start + timedelta(days=rng.uniform(2, 15))
                alloc.append((ln, typ, agency, agent, start, switch, "b1", "fixture"))
                typ2 = "Agency" if typ == "Self" else "Self"
                alloc.append((ln, typ2, "ABC Recoveries" if typ2 == "Agency" else None, "Asha", switch, None, "b2", "fixture"))
            elif i % 7 == 0:  # unassigned later
                alloc.append((ln, typ, agency, agent, start, start + timedelta(days=5), "b1", "fixture"))
            else:
                alloc.append((ln, typ, agency, agent, start, None, "b1", "fixture"))
        execute_values(cur, "INSERT INTO qcm.collection_allocations (loan_number, alloc_type, agency_name, agent_name, "
                            "valid_from, valid_to, batch_id, uploaded_by) VALUES %s", alloc)
        exp = [(date(2026, 10, 1) + timedelta(days=rng.randint(0, 50)), rng.choice(["Salaries", "Rent", "Tools"]),
                rng.choice(["monthly", "", None]), round(rng.uniform(1000, 60000), 2), "fixture") for _ in range(9)]
        execute_values(cur, "INSERT INTO qcm.intel_expenses (day, category, description, amount, created_by) VALUES %s", exp)
        tg = []
        for dd in range(5, 12):
            tg.append((date(2026, 10, dd), "coll_amount", 9000 + 500 * dd, "fixture"))
            tg.append((date(2026, 10, dd), "disb_amount", 20000, "fixture"))
        execute_values(cur, "INSERT INTO qcm.intel_daily_targets (day, metric, value, uploaded_by) VALUES %s", tg)
        cur.execute("INSERT INTO qcm.intel_upload_log (kind, month, rows, uploaded_by, note) VALUES "
                    "('daily_targets', '2026-10', 14, 'fixture', '0 rows with bad dates skipped'), "
                    "('allocations', NULL, %s, 'fixture', 'batch b1')", (len(alloc),))
    conn.commit()
    return {"collection_allocations": len(alloc), "intel_expenses": len(exp), "intel_daily_targets": len(tg)}
