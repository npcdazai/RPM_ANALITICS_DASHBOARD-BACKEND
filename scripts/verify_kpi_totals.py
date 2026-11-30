"""Exactness check for the headline KPI totals (rollup + live tail).

For every headline KPI it compares, inside ONE read-only REPEATABLE READ
snapshot:
    rollup   SUM(analytics.daily_metrics) for days before the cutoff
  + tail     live COUNT/SUM of source rows dated on/after the cutoff
against an exact live COUNT/SUM over the source table, for all time and for
date ranges (IST days, inclusive). Cutoff = start of yesterday, IST — the
same boundary app/repositories/rollups.headline_totals() uses.

Read-only: the session is default_transaction_read_only. It scans the
source tables, so run it off-peak.

Run from the backend root:
    python -m scripts.verify_kpi_totals
    python -m scripts.verify_kpi_totals --range 2026-09-01:2026-09-30 --range 2026-11-23:2026-11-30
Exit code 1 on any mismatch.
"""
from __future__ import annotations

import argparse
import sys

import psycopg2

from app.core.config import DB_HOST, DB_NAME, DB_PASSWORD, DB_PORT, DB_USER
from app.repositories.rollups import HEADLINE_KPIS, TAIL_CUTOFF_DAY, TZ


def _queries(kpi, lo, hi):
    metric, src, col, where, sums = kpi
    day = f"({col} AT TIME ZONE '{TZ}')::date"
    cut_ts = f"({TAIL_CUTOFF_DAY})::timestamp AT TIME ZONE '{TZ}'"
    rng_r = "" if lo is None else " AND day BETWEEN %(lo)s AND %(hi)s"
    rng_l = "" if lo is None else f" AND {day} BETWEEN %(lo)s AND %(hi)s"
    rollup = (f"(SELECT COALESCE(SUM({{r}}), 0) FROM analytics.daily_metrics "
              f"WHERE metric = '{metric}' AND day < {TAIL_CUTOFF_DAY}{rng_r})")
    tail = f"(SELECT COALESCE({{l}}, 0) FROM {src} WHERE ({where}) AND {col} >= {cut_ts}{rng_l})"
    live = f"(SELECT COALESCE({{l}}, 0) FROM {src} WHERE ({where}){rng_l})"
    cols = [("cnt", "count(*)")] + [(r, f"SUM({l})") for r, l in sums]
    new = ", ".join(rollup.format(r=r) + " + " + tail.format(l=l) for r, l in cols)
    old = ", ".join(live.format(l=l) for _, l in cols)
    return f"SELECT {new}", f"SELECT {old}"


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="python -m scripts.verify_kpi_totals")
    p.add_argument("--range", action="append", default=[], metavar="FROM:TO",
                   help="IST date range, inclusive (repeatable)")
    args = p.parse_args(argv)
    ranges = [(None, None)] + [tuple(r.split(":", 1)) for r in args.range]

    conn = psycopg2.connect(host=DB_HOST, port=DB_PORT, user=DB_USER, password=DB_PASSWORD,
                            dbname=DB_NAME, application_name="qm-verify-kpi-totals",
                            options=f"-c timezone={TZ} -c default_transaction_read_only=on")
    conn.set_session(isolation_level="REPEATABLE READ", readonly=True)
    bad = 0
    try:
        with conn.cursor() as cur:
            for name, kpi in HEADLINE_KPIS.items():
                for lo, hi in ranges:
                    new_sql, old_sql = _queries(kpi, lo, hi)
                    params = {"lo": lo, "hi": hi}
                    cur.execute(new_sql, params)
                    new = [str(v) for v in cur.fetchone()]
                    cur.execute(old_sql, params)
                    old = [str(v) for v in cur.fetchone()]
                    ok = new == old
                    bad += not ok
                    label = "all-time" if lo is None else f"{lo}..{hi}"
                    print(f"{name:10s} {label:24s} {'MATCH' if ok else 'MISMATCH'}  "
                          f"rollup+tail={new}  live={old}")
        conn.commit()
    finally:
        conn.close()
    print(f"mismatches: {bad}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
