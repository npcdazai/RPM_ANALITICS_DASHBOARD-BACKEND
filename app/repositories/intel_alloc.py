"""qcm.collection_allocations + qcm.intel_upload_log (migration 012).

Ported from Mis_portal_manish/intel/ops.py:491-592 (allocations,
alloc_template_csv, upload_allocations). Bound parameters only; an upload is
ONE transaction (app.core.database.run_write_tx).
"""
from __future__ import annotations

import csv
import io
from datetime import datetime
from decimal import Decimal

from psycopg2.extras import execute_values

from app.core.database import run_query, run_write_tx
from app.utils.dates import now_ist

ALLOC_COLS = ["loan_number", "allocation_type", "agency_name", "agent_name", "allocation_date"]


def allocations(active_only: bool = False) -> list[dict]:
    try:
        rows = run_query("SELECT id, loan_number, alloc_type, agency_name, agent_name, valid_from, valid_to, "
                         "batch_id, uploaded_by, uploaded_at, note FROM qcm.collection_allocations "
                         "ORDER BY loan_number, valid_from")
    except Exception:  # noqa: BLE001 — table missing = nothing allocated
        return []
    rows = [{k: (float(v) if isinstance(v, Decimal) else v) for k, v in r.items()} for r in rows]
    return [r for r in rows if r["valid_to"] is None] if active_only else rows


def template_csv() -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    today = now_ist().strftime("%Y-%m-%d")
    w.writerow(ALLOC_COLS)
    w.writerow(["LN2026000123", "Self", "", "Priya (internal)", today])
    w.writerow(["LN2026000124", "Agency", "ABC Recoveries", "Ramesh", today])
    w.writerow(["LN2026000125", "Unassign", "", "", today])
    return "﻿" + buf.getvalue()


def _read_rows(data: bytes) -> list[dict]:
    """CSV (UTF-8, optional BOM) or .xlsx (openpyxl) → list of dicts with
    lower-cased, trimmed header names; every value a string."""
    if data[:2] == b"PK":
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        it = wb.active.iter_rows(values_only=True)
        header = [str(h or "").strip().lower() for h in next(it, [])]
        out = []
        for row in it:
            vals = ["" if v is None else (v.strftime("%Y-%m-%d") if isinstance(v, datetime) else str(v)) for v in row]
            out.append(dict(zip(header, vals)))
        return out
    txt = data.decode("utf-8-sig", errors="replace")
    rd = csv.DictReader(io.StringIO(txt))
    return [{(k or "").strip().lower(): (v or "") for k, v in r.items()} for r in rd]


def _parse_when(s: str):
    s = (s or "").strip()
    if not s:
        return now_ist()
    for fmt in ("%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%d-%m-%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def upload(data: bytes, known_loans: set[str], who: str | None = None) -> dict:
    """Same rules as ops.upload_allocations: a changed allocation closes the
    current row (valid_to) and opens a new one; Unassign only closes;
    identical rows are skipped. Raises ValueError for a missing column."""
    rows = _read_rows(data)
    cols = set(rows[0]) if rows else set()
    miss = [c for c in ("loan_number", "allocation_type") if c not in cols]
    if miss:
        raise ValueError(f"missing column(s): {', '.join(miss)} — download the format")
    batch = now_ist().strftime("%Y%m%d%H%M%S%f")
    cur_map = {r["loan_number"]: r for r in allocations(True)}
    res = {"new": 0, "changed": 0, "unassigned": 0, "unchanged": 0, "errors": []}
    closes: list[tuple] = []
    inserts: list[tuple] = []
    for i, r in enumerate(rows, start=2):
        ln = str(r.get("loan_number") or "").strip()
        typ = str(r.get("allocation_type") or "").strip().title()
        agency = str(r.get("agency_name") or "").strip() or None
        agent = str(r.get("agent_name") or "").strip() or None
        when = _parse_when(str(r.get("allocation_date") or ""))
        if not ln:
            continue
        if ln not in known_loans:
            res["errors"].append(f"row {i}: {ln} is not a disbursed loan")
            continue
        if typ in ("Internal", "Inhouse", "In-House"):
            typ = "Self"
        if typ in ("Vendor", "External"):
            typ = "Agency"
        if typ not in ("Self", "Agency", "Unassign"):
            res["errors"].append(f"row {i}: allocation_type must be Self, Agency or Unassign (got '{r.get('allocation_type')}')")
            continue
        if typ == "Agency" and not agency:
            res["errors"].append(f"row {i}: agency_name is required for Agency")
            continue
        if when is None:
            res["errors"].append(f"row {i}: bad allocation_date")
            continue
        c = cur_map.get(ln)
        if typ == "Unassign":
            if c is not None:
                closes.append((when, int(c["id"])))
                cur_map.pop(ln, None)
                res["unassigned"] += 1
            continue
        if c is not None and c["alloc_type"] == typ and (c["agency_name"] or None) == agency \
                and (c["agent_name"] or None) == agent:
            res["unchanged"] += 1
            continue
        if c is not None:
            closes.append((when, int(c["id"])))
            res["changed"] += 1
        else:
            res["new"] += 1
        inserts.append((ln, typ, agency, agent, when, batch, who))
        cur_map[ln] = {"id": None, "alloc_type": typ, "agency_name": agency, "agent_name": agent}

    note = (f"batch {batch}: {res['new']} new, {res['changed']} changed, {res['unassigned']} unassigned, "
            f"{len(res['errors'])} errors")

    def tx(cur):
        for when, rid in closes:
            cur.execute("UPDATE qcm.collection_allocations SET valid_to = %s WHERE id = %s", (when, rid))
        if inserts:
            execute_values(cur, "INSERT INTO qcm.collection_allocations (loan_number, alloc_type, agency_name, "
                                "agent_name, valid_from, batch_id, uploaded_by) VALUES %s", inserts)
        cur.execute("INSERT INTO qcm.intel_upload_log (kind, rows, uploaded_by, note) VALUES ('allocations', %s, %s, %s)",
                    (len(rows), who, note))

    run_write_tx(tx)
    res["batch"] = batch
    return res
