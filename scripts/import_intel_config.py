"""One-time copy of the Lending Intelligence configuration from the Manish
portal's local campaign DB (quickmoney_campaigns) into the main database's
`qcm` schema (INTEL_PORT_PLAN.md §0.1). After it runs, `qcm` is the single
source of truth.

    # dry run (default): connect to both sides, print row counts, write nothing
    python -m scripts.import_intel_config --src "host=127.0.0.1 port=5432 dbname=quickmoney_campaigns user=… password=…"
    # write
    python -m scripts.import_intel_config --src "…" --apply

Source DSN may also come from CAMPAIGNS_DB_DSN. The target is the backend's own
DB settings (DB_* in .env) — the write pool, `qcm` schema only. Requires
migrations 007 and 012.

What is copied, and how it stays idempotent
  * intel_rules             every portal row in id order, appended to
                            qcm.intel_rules with note "[portal #<id>] …".
                            Rows whose marker is already present are skipped,
                            so a re-run only appends rows saved since — and the
                            latest qcm row equals the latest portal row.
  * intel_daily_targets     upsert on (day, metric).
  * intel_upload_log,
    intel_expenses,
    collection_allocations  copied only when the qcm table is empty (or with
                            --replace, which empties the qcm table first —
                            use only before anyone edits these in the backend).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import psycopg2
import psycopg2.extras

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

_APPEND_TABLES = {
    "intel_upload_log": "kind, month, rows, uploaded_by, uploaded_at, note",
    "intel_expenses": "day, category, description, amount, created_by, created_at",
    "collection_allocations": ("loan_number, alloc_type, agency_name, agent_name, valid_from, valid_to, "
                               "batch_id, uploaded_by, uploaded_at, note"),
}


def _src_rows(src, sql):
    with src.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        try:
            cur.execute(sql)
        except psycopg2.errors.UndefinedTable:
            src.rollback()
            return None
        return [dict(r) for r in cur.fetchall()]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m scripts.import_intel_config")
    ap.add_argument("--src", default=os.getenv("CAMPAIGNS_DB_DSN"), help="libpq DSN of quickmoney_campaigns")
    ap.add_argument("--apply", action="store_true", help="write (default: dry run)")
    ap.add_argument("--replace", action="store_true",
                    help="empty the qcm append-only tables before copying them")
    a = ap.parse_args(argv)
    if not a.src:
        ap.error("--src (or CAMPAIGNS_DB_DSN) is required")

    from app.core.config import DB_HOST, DB_NAME, DB_PASSWORD, DB_PORT, DB_USER
    src = psycopg2.connect(a.src, connect_timeout=15)
    src.set_session(readonly=True)
    dst = psycopg2.connect(host=DB_HOST, port=DB_PORT, user=DB_USER, password=DB_PASSWORD, dbname=DB_NAME,
                           connect_timeout=15, options="-c timezone=Asia/Kolkata")
    report = {}
    try:
        with dst.cursor() as cur:
            # ── rules history ───────────────────────────────────────────────
            rules = _src_rows(src, "SELECT id, saved_at, saved_by, note, rules FROM intel_rules ORDER BY id") or []
            cur.execute("SELECT note FROM qcm.intel_rules WHERE note LIKE '[portal #%%'")
            done = {n.split("]")[0] + "]" for (n,) in cur.fetchall()}
            todo = [r for r in rules if f"[portal #{r['id']}]" not in done]
            for r in todo:
                cur.execute("INSERT INTO qcm.intel_rules (saved_at, saved_by, note, rules) VALUES (%s, %s, %s, %s)",
                            (r["saved_at"], r["saved_by"], f"[portal #{r['id']}] {r['note'] or ''}".strip(),
                             json.dumps(r["rules"])))
            report["intel_rules"] = {"portal": len(rules), "appended": len(todo)}

            # ── day-wise targets (upsert) ───────────────────────────────────
            tg = _src_rows(src, "SELECT day, metric, value, uploaded_at, uploaded_by FROM intel_daily_targets") or []
            if tg:
                psycopg2.extras.execute_values(cur, """
                    INSERT INTO qcm.intel_daily_targets (day, metric, value, uploaded_at, uploaded_by) VALUES %s
                    ON CONFLICT (day, metric) DO UPDATE SET value = EXCLUDED.value,
                        uploaded_at = EXCLUDED.uploaded_at, uploaded_by = EXCLUDED.uploaded_by""",
                    [(r["day"], r["metric"], r["value"], r["uploaded_at"], r["uploaded_by"]) for r in tg])
            report["intel_daily_targets"] = {"portal": len(tg), "upserted": len(tg)}

            # ── append-only tables ──────────────────────────────────────────
            for t, cols in _APPEND_TABLES.items():
                rows = _src_rows(src, f"SELECT {cols} FROM {t} ORDER BY id")
                if rows is None:
                    report[t] = {"portal": "table missing", "copied": 0}
                    continue
                if a.replace:
                    cur.execute(f"DELETE FROM qcm.{t}")
                cur.execute(f"SELECT count(*) FROM qcm.{t}")
                existing = cur.fetchone()[0]
                if existing:
                    report[t] = {"portal": len(rows), "copied": 0, "qcm_existing": existing,
                                 "note": "qcm table not empty — skipped (use --replace)"}
                    continue
                keys = [c.strip() for c in cols.split(",")]
                if rows:
                    psycopg2.extras.execute_values(cur, f"INSERT INTO qcm.{t} ({cols}) VALUES %s",
                                                   [tuple(r[k] for k in keys) for r in rows])
                report[t] = {"portal": len(rows), "copied": len(rows)}

            for t in ("intel_rules", "intel_daily_targets", *_APPEND_TABLES):
                cur.execute(f"SELECT count(*) FROM qcm.{t}")
                report[t]["qcm_after"] = cur.fetchone()[0]
        if a.apply:
            dst.commit()
        else:
            dst.rollback()
    finally:
        src.close()
        dst.close()
    print(json.dumps({"applied": a.apply, **report}, indent=1, default=str))
    if a.apply:
        print("Done. Restart the API (or wait 60 s) so every worker reloads the rules.")
    else:
        print("Dry run: nothing written. Re-run with --apply.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
