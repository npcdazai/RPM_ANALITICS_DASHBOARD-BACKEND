"""Offline parity harness: Mis_portal_manish intel pages vs the backend's
/api/intel services, on the SAME local disposable fixture database.

    # once per fixture change (drops + rebuilds the fixture DB, backfills analytics)
    venv/Scripts/python.exe -m scripts.intel_parity.run --port 55433 --rebuild
    # compare pages (default: every page that has a backend service)
    venv/Scripts/python.exe -m scripts.intel_parity.run --port 55433 --pages channels,lender

What is compared, per case (page × filters):
  * KPIs by label (value; numbers within ±0.011 absolute or 1e-6 relative)
  * sections by title (+ occurrence), rows matched by their first column's value,
    every key of the portal row (the backend may add keys)
  * the `needs` items

Cases: a default grid (3 ranges × cohort/event × {no slicer, one channel, one
lender}) plus scripts/intel_parity/cases/<page>.json — a list of extra
filter dicts merged over the defaults, e.g. [{"mode": "bottom"}].

Exit code 0 only when every case of every selected page matches.

Requires the portal checkout (MIS_PORTAL_DIR, default ../Mis_portal_manish) and
its venv (MIS_PORTAL_PYTHON, default <portal>/.venv/Scripts/python.exe).
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
PORTAL = Path(os.environ.get("MIS_PORTAL_DIR", ROOT.parent / "Mis_portal_manish"))
PORTAL_PY = Path(os.environ.get("MIS_PORTAL_PYTHON", PORTAL / ".venv" / "Scripts" / "python.exe"))

RANGES = [("2026-08-20", "2026-12-15"), ("2026-10-01", "2026-10-07"), ("2026-11-03", "2026-11-03")]
SLICERS = [{}, {"channel": "cready"}, {"lf": "FINTREE FINANCE PRIVATE LIMITED"}]

# Portal-shaped rules used by BOTH sides during a parity run (rules.py DEFAULTS
# plus values for the optional sections so they are exercised).
PARITY_RULES = {
    "af_share": [
        {"channel": "*", "share_pct": 50.0, "window_days": 30, "effective_from": "2026-01-01"},
        {"channel": "CreditLinks", "share_pct": 40.0, "window_days": 20, "effective_from": "2026-10-01"},
    ],
    "direct_channels": ["unknown"],
    "lenders": [
        {"lender": "FINTREE FINANCE PRIVATE LIMITED", "client_share_pct": 3.5, "effective_from": "2026-01-01", "settle_days": 14},
        {"lender": "RULOANS FINANCIAL SERVICES P LTD", "client_share_pct": 2.25, "effective_from": "2026-01-01", "settle_days": 7},
        {"lender": "RULOANS FINANCIAL SERVICES P LTD", "client_share_pct": 2.5, "effective_from": "2026-10-15", "settle_days": 7},
    ],
    "gst_pct": 18.0,
    "partner_payout_days": 15,
    "gst": {"rate_pct": 18.0, "interest_classification": "TAXABLE_SERVICE", "lenders": [
        {"lender": "RULOANS FINANCIAL SERVICES P LTD", "af_mode": "direct", "pf_share_pct": 12.5, "interest_share_pct": 1.0},
        {"lender": "FINTREE FINANCE PRIVATE LIMITED", "af_mode": "via_lender", "pf_share_pct": 11.5, "interest_share_pct": 1.17}]},
    "targets": {
        "2026-09": {"disb_amount": 400000, "ats": 9000, "af_to_disb_pct": 25.0, "signup_to_af_pct": 30.0},
        "2026-10": {"disb_amount": 500000, "ats": 9500, "af_to_disb_pct": 25.0, "signup_to_af_pct": 30.0, "coll_amount": 150000},
        "2026-11": {"disb_amount": 600000, "ats": 10000, "af_to_disb_pct": 26.0, "signup_to_af_pct": 31.0, "coll_amount": 200000},
    },
    "costs": {"per_signup": 2.0, "per_af": 5.0, "per_disbursal": 50.0, "overhead_per_month": 30000.0,
              "include_whatsapp_cost": True},
    "npa_days": 30,
    "ageing_buckets": "7,15,30,60",
    "standards": {"signup_to_af": {"value": 25.0, "direction": "higher"},
                  "af_to_disb": {"value": 20.0, "direction": "higher"}},
    "lender_limits": [{"lender": "FINTREE FINANCE PRIVATE LIMITED", "limit": 2000000, "effective_from": "2026-09-01"},
                      {"lender": "RULOANS FINANCIAL SERVICES P LTD", "limit": 1500000, "effective_from": "2026-09-01"}],
    "charges_share": [{"lender": "FINTREE FINANCE PRIVATE LIMITED", "lender_share_pct": 50.0}],
}


# ── fixture rebuild ──────────────────────────────────────────────────────────

def rebuild(port: int) -> None:
    os.environ["QM_TEST_PG_PORT"] = str(port)
    sys.path.insert(0, str(ROOT))
    import tests.conftest  # noqa: F401 — loopback-only DB_* override
    from tests.db import conftest as dbc, fixtures
    mig = ROOT / "migrations"
    conn = dbc._connect()
    conn.autocommit = True
    with conn.cursor() as cur:
        for s in ("analytics", "qcm", "campaign_src", "public"):
            cur.execute(f"DROP SCHEMA IF EXISTS {s} CASCADE")
        cur.execute("CREATE SCHEMA public")
        cur.execute((Path(dbc.__file__).parent / "schema.sql").read_text(encoding="utf-8"))
        for m in ("009_analytics_schema.sql", "007_create_intel_rules.sql",
                  "012_intel_config_tables.sql", "013_journey_facts_extended.sql"):
            cur.execute((mig / m).read_text(encoding="utf-8"))
        extra = sorted(mig.glob("01[4-9]_*.sql"))
        for m in extra:
            if not m.name.endswith(".rollback.sql"):
                cur.execute(m.read_text(encoding="utf-8"))
    conn.autocommit = False
    fixtures.load(conn, fixtures.generate())
    fixtures.load_intel_extras(conn)
    hook = getattr(fixtures, "load_parity_extras", None)
    if hook:
        hook(conn)
    # Page-specific fixture modules: tests/db/fixtures_<name>.py exposing load(conn).
    import importlib
    for mod in sorted((ROOT / "tests" / "db").glob("fixtures_*.py")):
        m = importlib.import_module(f"tests.db.{mod.stem}")
        if hasattr(m, "load"):
            print(f"fixtures {mod.stem}:", m.load(conn))
    with conn.cursor() as cur:
        cur.execute("INSERT INTO qcm.intel_rules (saved_by, note, rules) VALUES ('parity', 'parity rules', %s)",
                    (json.dumps(PARITY_RULES),))
    conn.commit()
    from app.workers import rollup as w
    wc = w.connect()
    print("backfill:", w.run_backfill(wc))
    camp = None
    try:
        from app.workers import campaigns_import as camp
    except ImportError:
        pass
    if camp is not None and hasattr(camp, "run_fixture_import"):
        with wc.cursor() as cur:
            cur.execute("SELECT to_regclass('campaign_src.campaigns') IS NOT NULL")
            has_src = cur.fetchone()[0]
        wc.commit()
        if has_src:
            print("campaign import:", camp.run_fixture_import(wc))
            print("facts refresh:", w.run_backfill(wc, "journey_facts"))
        else:
            print("campaign import: skipped (no campaign_src fixtures)")
    wc.close()
    conn.close()


# ── cases ────────────────────────────────────────────────────────────────────

def backend_pages() -> list[str]:
    """Service modules app/services/intel_<key>.py that define `def page(`."""
    out = []
    for p in (ROOT / "app" / "services").glob("intel_*.py"):
        key = p.stem[len("intel_"):]
        # meta / rules mirror portal endpoints (app.py:727-755), not PAGES entries.
        if key not in ("meta", "rules") and "\ndef page(" in p.read_text(encoding="utf-8"):
            out.append(key)
    return sorted(out)


def build_cases(pages: list[str]) -> list[dict]:
    cases = []
    for page in pages:
        extra_file = HERE / "cases" / f"{page}.json"
        extras = json.loads(extra_file.read_text(encoding="utf-8")) if extra_file.exists() else [{}]
        defaults = True
        if isinstance(extras, dict):            # {"defaults": false, "cases": [...]}
            defaults = extras.get("defaults", True)
            extras = extras.get("cases", [{}])
        grid = [(d0, d1, basis, s) for d0, d1 in RANGES for basis in ("cohort", "event") for s in SLICERS] \
            if defaults else [(None, None, None, {})]
        for ex in extras:
            for d0, d1, basis, s in grid:
                f = {"dim": "channel", "dim_label": "Channel"}
                if d0:
                    f.update(d0=d0, d1=d1, basis=basis, **s)
                f.update(ex)
                f.setdefault("d0", RANGES[0][0])
                f.setdefault("d1", RANGES[0][1])
                f.setdefault("basis", "cohort")
                cid = page + "|" + json.dumps(f, sort_keys=True)
                cases.append({"id": cid, "page": page, "f": f})
    unique = {}
    for c in cases:                     # an extra case can override a slicer → same id twice
        unique.setdefault(c["id"], c)
    return list(unique.values())


# ── comparison ───────────────────────────────────────────────────────────────

def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _eq(a, b) -> bool:
    if _num(a) and _num(b):
        return abs(a - b) <= max(0.011, 1e-6 * max(abs(a), abs(b)))
    if a in (None, "") and b in (None, ""):
        return True
    return a == b


def _col_keys(sec) -> list[str]:
    out = []
    for c in sec.get("columns") or []:
        out.append(c[0] if isinstance(c, (list, tuple)) else c.get("key"))
    if not out and sec.get("x"):
        out = [sec["x"]] + [s[0] for s in sec.get("series") or []]
    return out


def compare(portal: dict, backend: dict) -> list[str]:
    diffs = []
    pk = {k["label"]: k.get("value") for k in portal.get("kpis") or []}
    bk = {k["label"]: k.get("value") for k in backend.get("kpis") or []}
    for lab, v in pk.items():
        if lab not in bk:
            diffs.append(f"KPI missing: {lab!r}")
        elif not _eq(v, bk[lab]):
            diffs.append(f"KPI {lab!r}: portal={v!r} backend={bk[lab]!r}")
    for lab in bk:
        if lab not in pk:
            diffs.append(f"KPI extra in backend: {lab!r}")

    def index(secs):
        seen, out = {}, {}
        for s in secs or []:
            t = s.get("title", "")
            n = seen.get(t, 0)
            seen[t] = n + 1
            out[(t, n)] = s
        return out

    ps, bs = index(portal.get("sections")), index(backend.get("sections"))
    for key, s in ps.items():
        b = bs.get(key)
        if b is None:
            diffs.append(f"section missing: {key[0]!r}")
            continue
        keys = _col_keys(s)
        # Row identity: every text column (e.g. source + lender), else the first column.
        tkeys = [c[0] for c in s.get("columns") or []
                 if isinstance(c, (list, tuple)) and len(c) > 2 and c[2] == "text"] or keys[:1]
        prow = list(s.get("rows") or []) + ([s["total"]] if s.get("total") else [])
        brow = list(b.get("rows") or []) + ([b["total"]] if b.get("total") else [])
        if len(prow) != len(brow):
            diffs.append(f"section {key[0]!r}: rows portal={len(prow)} backend={len(brow)}")

        def keyed(rows):
            """Row key = text columns; the n-th repeat of a key gets '#n'
            (e.g. two 'No lender yet' rows: lender None and lender '')."""
            seen, out = {}, []
            for i, r_ in enumerate(rows):
                k = " | ".join(str(r_.get(c)) for c in tkeys) if tkeys else str(i)
                n = seen.get(k, 0)
                seen[k] = n + 1
                out.append((k if n == 0 else f"{k}#{n}", r_))
            return out

        bmap = dict(keyed(brow))
        for rk, r_ in keyed(prow):
            br = bmap.get(rk)
            if br is None:
                diffs.append(f"section {key[0]!r}: row {rk!r} missing")
                continue
            for k, v in r_.items():
                if k in ("fmt",) and k not in br:
                    continue
                if not _eq(v, br.get(k)):
                    diffs.append(f"section {key[0]!r} row {rk!r} [{k}]: portal={v!r} backend={br.get(k)!r}")
    for key in bs:
        if key not in ps:
            diffs.append(f"section extra in backend: {key[0]!r}")
    pn = [n.get("item") for n in portal.get("needs") or []]
    bn = [n.get("item") for n in backend.get("needs") or []]
    if pn != bn:
        diffs.append(f"needs differ: portal={pn} backend={bn}")
    return diffs


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--rebuild", action="store_true")
    ap.add_argument("--pages", default="")
    ap.add_argument("--max-diffs", type=int, default=15)
    a = ap.parse_args()
    try:
        sys.stdout.reconfigure(encoding="utf-8")   # ₹ in diffs; Windows consoles default to cp1252
    except (AttributeError, ValueError):
        pass
    if a.rebuild:
        rebuild(a.port)
        if not a.pages:
            return 0
    pages = [p for p in a.pages.split(",") if p] or backend_pages()
    cases = build_cases(pages)
    with tempfile.TemporaryDirectory() as td:
        cf, po, bo = Path(td, "cases.json"), Path(td, "portal.json"), Path(td, "backend.json")
        cf.write_text(json.dumps(cases), encoding="utf-8")
        subprocess.run([str(PORTAL_PY), str(HERE / "portal_side.py"), "--port", str(a.port),
                        "--cases", str(cf), "--out", str(po)], check=True)
        subprocess.run([sys.executable, str(HERE / "backend_side.py"), "--port", str(a.port),
                        "--cases", str(cf), "--out", str(bo)], check=True)
        P, B = json.loads(po.read_text(encoding="utf-8")), json.loads(bo.read_text(encoding="utf-8"))
    failed = 0
    by_page: dict[str, list] = {}
    for c in cases:
        p, b = P[c["id"]], B[c["id"]]
        if not p["ok"]:
            d = [f"PORTAL ERROR {p['error']}"]
        elif not b["ok"]:
            d = [f"BACKEND ERROR {b['error']}\n{b.get('trace', '')}"]
        else:
            d = compare(p["result"], b["result"])
        by_page.setdefault(c["page"], []).append((c, d))
    for page, res in by_page.items():
        bad = [(c, d) for c, d in res if d]
        print(f"{'PASS' if not bad else 'FAIL'}  {page}: {len(res) - len(bad)}/{len(res)} cases match")
        for c, d in bad[:3]:
            print("   case", json.dumps(c["f"], sort_keys=True))
            for line in d[: a.max_diffs]:
                print("     -", line)
            if len(d) > a.max_diffs:
                print(f"     … {len(d) - a.max_diffs} more")
        failed += len(bad)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
