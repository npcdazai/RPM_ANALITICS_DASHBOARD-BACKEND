"""LIVE parity: the running Manish portal vs the running backend, over HTTP
(INTEL_PORT_PLAN.md, Verification 1). Read-only on both sides.

    python -m scripts.intel_parity.live \
        --portal http://127.0.0.1:8000 \
        --backend http://127.0.0.1:8010 --token "$BACKEND_BEARER" \
        [--pages channels,lender] [--channel cready] [--lender "FINTREE FINANCE PRIVATE LIMITED"]

Ranges (relative to today, IST):
  * closed ranges — yesterday, last full week (Mon–Sun), last full month and a
    fixed past quarter — must match EXACTLY (counts; amounts within ₹1);
  * "today" is reported only (the portal's data is up to 15 minutes old).
Each range runs for basis cohort and event, with no slicer, one channel and one
lender (if given).

Known, documented definition differences are whitelisted by KPI / section
label in scripts/intel_parity/live_whitelist.json with a reason — never silently.

Exit code 0 when every closed-range case matches.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, timedelta
from pathlib import Path

import requests

from scripts.intel_parity.run import compare

HERE = Path(__file__).resolve().parent
DEFAULT_PAGES = ["overview", "target", "daily", "monthly", "quarterly", "yearly", "campaigns", "channels",
                 "lender", "matrix", "limits", "dayfunnel", "funnel", "af", "segments", "collections", "npa",
                 "alloc", "repeat", "economics", "forecast", "leads", "standards", "api"]


def ranges(today: date) -> list[tuple[str, str, str, bool]]:
    y = today - timedelta(days=1)
    mon = today - timedelta(days=today.weekday() + 7)
    first = today.replace(day=1)
    lm_end = first - timedelta(days=1)
    lm_start = lm_end.replace(day=1)
    cur_q_start = date(today.year, 3 * ((today.month - 1) // 3) + 1, 1)
    pq_end = cur_q_start - timedelta(days=1)                      # previous full quarter
    pq_start = date(pq_end.year, 3 * ((pq_end.month - 1) // 3) + 1, 1)
    return [
        ("yesterday", y.isoformat(), y.isoformat(), True),
        ("last week", mon.isoformat(), (mon + timedelta(days=6)).isoformat(), True),
        ("last month", lm_start.isoformat(), lm_end.isoformat(), True),
        ("past quarter", pq_start.isoformat(), pq_end.isoformat(), True),
        ("today", today.isoformat(), today.isoformat(), False),
    ]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m scripts.intel_parity.live")
    ap.add_argument("--portal", required=True)
    ap.add_argument("--backend", required=True)
    ap.add_argument("--token", required=True, help="backend bearer token (a user with every dash.* page)")
    ap.add_argument("--pages", default=",".join(DEFAULT_PAGES))
    ap.add_argument("--channel")
    ap.add_argument("--lender")
    ap.add_argument("--max-diffs", type=int, default=10)
    a = ap.parse_args(argv)
    wl_file = HERE / "live_whitelist.json"
    whitelist = json.loads(wl_file.read_text(encoding="utf-8")) if wl_file.exists() else {}
    slicers = [{}] + ([{"channel": a.channel}] if a.channel else []) + ([{"lf": a.lender}] if a.lender else [])
    hdr = {"Authorization": f"Bearer {a.token}"}
    failed = 0
    for page in [p for p in a.pages.split(",") if p]:
        allowed = whitelist.get(page, {})
        for label, d0, d1, closed in ranges(date.today()):
            for basis in ("cohort", "event"):
                for s in slicers:
                    q = {"from": d0, "to": d1, "basis": basis, **s}
                    p = requests.get(f"{a.portal}/api/intel/{page}", params=q, timeout=300)
                    bq = {"date_from": d0, "date_to": d1, "basis": basis, **s}
                    b = requests.get(f"{a.backend}/api/intel/{page}", params=bq, headers=hdr, timeout=300)
                    if p.status_code != 200 or b.status_code != 200:
                        diffs = [f"HTTP portal={p.status_code} backend={b.status_code}: {b.text[:200]}"]
                    else:
                        diffs = [d for d in compare(p.json(), b.json())
                                 if not any(w in d for w in allowed)]
                    tag = "PASS" if not diffs else ("FAIL" if closed else "INFO")
                    if diffs and closed:
                        failed += 1
                    print(f"{tag} {page} {label} {basis} {s or ''}")
                    for d in diffs[: a.max_diffs]:
                        print("    -", d)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
