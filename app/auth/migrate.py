"""Apply the RBAC migration and run the seed.

    python -m app.auth.migrate            # 015 SQL (idempotent) + seed_auth()
    python -m app.auth.migrate --seed     # seed only

Writes to the qcm schema of the configured database through the write pool.
Both steps are idempotent and safe to re-run.
"""
from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path

from app.core.database import _acquire_write, _get_write_pool

MIGRATION = Path(__file__).resolve().parents[2] / "migrations" / "015_rbac_roles_modules_sessions.sql"


def apply_sql(path: Path = MIGRATION) -> None:
    """Run a migration file as-is (it holds its own BEGIN/COMMIT)."""
    sql = path.read_text(encoding="utf-8")
    pool = _get_write_pool()
    conn = _acquire_write()
    broken = False
    try:
        old = conn.autocommit
        conn.autocommit = True
        try:
            with conn.cursor() as cur:
                cur.execute(sql)
        finally:
            conn.autocommit = old
    except Exception:
        broken = True
        raise
    finally:
        pool.putconn(conn, close=broken)


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--seed", action="store_true", help="run the seed only")
    args = ap.parse_args()
    if not args.seed:
        apply_sql()
        print(f"applied {MIGRATION.name}")
    from app.auth.seed import seed_auth
    print("seed:", json.dumps(seed_auth()))


if __name__ == "__main__":
    main()
