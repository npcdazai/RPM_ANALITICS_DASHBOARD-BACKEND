"""Backend side of the offline parity harness — run with the BACKEND's Python.

    venv/Scripts/python.exe scripts/intel_parity/backend_side.py --port 55433 \
        --cases cases.json --out backend.json

Calls `app.services.intel_<page>.page(f)` for every case against the local
disposable fixture DB (tests/conftest.py forces DB_* to loopback).
"""
import argparse
import importlib
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--cases", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    os.environ["QM_TEST_PG_PORT"] = str(a.port)
    os.environ["ANALYTICS_ROLLUPS_ENABLED"] = "1"
    import tests.conftest  # noqa: F401 — forces DB_* to the loopback test cluster

    from app.core.cache import _json_default
    cases = json.loads(Path(a.cases).read_text(encoding="utf-8"))
    out = {}
    for c in cases:
        try:
            svc = importlib.import_module(f"app.services.intel_{c['page']}")
            res = svc.page(dict(c["f"]))
            out[c["id"]] = {"ok": True, "result": json.loads(json.dumps(res, default=_json_default))}
        except Exception as e:  # noqa: BLE001
            import traceback
            out[c["id"]] = {"ok": False, "error": f"{type(e).__name__}: {e}",
                            "trace": traceback.format_exc()[-2000:]}
    Path(a.out).write_text(json.dumps(out, default=str), encoding="utf-8")


if __name__ == "__main__":
    main()
