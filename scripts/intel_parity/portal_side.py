"""Portal side of the offline parity harness — run with the PORTAL's Python.

    <Mis_portal_manish>/.venv/Scripts/python.exe scripts/intel_parity/portal_side.py \
        --port 55433 --cases cases.json --out portal.json

Runs the real Mis_portal_manish intel code (data._build → JOURNEY_SQL on the
operational tables, enrich, agg, every page function) against the LOCAL
DISPOSABLE fixture database instead of the replica / campaign DB:

  * pg_source.connect         → fixture DB (operational tables in `public`)
  * campaigns.sync.local_conn → fixture DB with search_path qcm, campaign_src, public
                                (intel_rules / ops tables in `qcm`, campaign
                                tables — if a test created them — in `campaign_src`)

Loopback only. Never point it at a shared database.
"""
import argparse
import json
import math
import os
import sys
from datetime import date, datetime
from pathlib import Path

PORTAL = Path(os.environ.get("MIS_PORTAL_DIR", Path(__file__).resolve().parents[3] / "Mis_portal_manish"))
sys.path.insert(0, str(PORTAL))


def _jsonable(o):
    import numpy as np
    import pandas as pd
    if isinstance(o, dict):
        return {str(k): _jsonable(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_jsonable(v) for v in o]
    if isinstance(o, (np.integer,)):
        return int(o)
    if isinstance(o, (np.floating, float)):
        return None if math.isnan(float(o)) else float(o)
    if isinstance(o, (np.bool_,)):
        return bool(o)
    if o is pd.NaT:
        return None
    if isinstance(o, (pd.Timestamp, datetime)):
        return None if pd.isna(o) else o.strftime("%Y-%m-%d %H:%M")
    if isinstance(o, date):
        return o.isoformat()
    return o


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--user", default="qm_test")
    ap.add_argument("--db", default="qm_fixture")
    ap.add_argument("--cases", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    if a.host not in ("127.0.0.1", "localhost", "::1"):
        raise SystemExit("refusing: fixture DB must be on loopback")

    import psycopg2

    def fixture_conn(search_path="public"):
        cn = psycopg2.connect(host=a.host, port=a.port, user=a.user, dbname=a.db,
                              options=f"-c timezone=Asia/Kolkata -c search_path={search_path}")
        return cn

    # Patch BEFORE importing the intel modules (they bind these names at import).
    import pg_source
    pg_source.connect = lambda: fixture_conn("public")
    import campaigns.sync as cs
    cs.local_conn = lambda: fixture_conn("qcm,campaign_src,public")

    from intel import data as D
    from intel import metrics as M
    import intel.ops  # noqa: F401 — registers the ops pages / wrappers

    D._cache["data"] = D._build()
    D._cache["t"] = 9e18          # never rebuild during the run

    # ── PATCH (campaigns page, fork E): build the portal's per-send-day campaign
    # cache (campaigns/alltime.py pickles) from the fixture's campaign_src schema
    # with the portal's own funnel / EVENTS_SQL code, in a temp dir, once; and
    # stop page_campaigns from starting background refreshes.
    import tempfile
    with fixture_conn() as _cn, _cn.cursor() as _cur:
        _cur.execute("SELECT to_regclass('campaign_src.campaigns') IS NOT NULL")
        _has_campaigns = _cur.fetchone()[0]
    from campaigns import alltime
    alltime.CACHE_DIR = tempfile.mkdtemp(prefix="qm_alltime_")
    alltime.refresh_async = lambda *a_, **k_: False
    if _has_campaigns:
        alltime.refresh(full=True)
    # ── END PATCH

    cases = json.loads(Path(a.cases).read_text(encoding="utf-8"))
    out = {}
    for c in cases:
        key, f = c["page"], dict(c["f"])
        try:
            res = M.PAGES[key](dict(f))
            out[c["id"]] = {"ok": True, "result": _jsonable(res)}
        except Exception as e:  # noqa: BLE001 — report, keep going
            import traceback
            out[c["id"]] = {"ok": False, "error": f"{type(e).__name__}: {e}",
                            "trace": traceback.format_exc()[-2000:]}
    Path(a.out).write_text(json.dumps(out, default=str), encoding="utf-8")


if __name__ == "__main__":
    main()
