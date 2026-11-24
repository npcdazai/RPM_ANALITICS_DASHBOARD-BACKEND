"""Fixtures for tests that need PostgreSQL — LOCAL DISPOSABLE DATABASE ONLY.

Skipped unless QM_TEST_PG_PORT is set (see tests/conftest.py, which forces
every DB_* setting to the loopback test cluster before any app import).

The session fixture DROPS and recreates the `public`, `qcm` and `analytics`
schemas of that database, so never point QM_TEST_PG_* at anything you care
about. A loopback-only host check runs before anything is dropped.
"""
import os
from pathlib import Path

import psycopg2
import pytest

from tests.conftest import TEST_DB_ENABLED

pytestmark = pytest.mark.skipif(not TEST_DB_ENABLED, reason="QM_TEST_PG_PORT not set")

_HERE = Path(__file__).resolve().parent
_MIGRATIONS = _HERE.parents[1] / "migrations"


def _connect():
    from app.core import config
    assert config.DB_HOST in ("127.0.0.1", "localhost", "::1"), "refusing: not a local DB"
    assert str(config.DB_PORT) == os.environ["QM_TEST_PG_PORT"], "refusing: unexpected port"
    conn = psycopg2.connect(host=config.DB_HOST, port=config.DB_PORT, user=config.DB_USER,
                            dbname=config.DB_NAME, options="-c timezone=Asia/Kolkata")
    return conn


def apply_index_migration(conn, filename: str) -> None:
    """Run a CONCURRENTLY migration statement by statement in autocommit."""
    sql = (_MIGRATIONS / filename).read_text(encoding="utf-8")
    stmts = [s.strip() for s in "\n".join(
        line for line in sql.splitlines() if not line.strip().startswith("--")
    ).split(";") if s.strip()]
    old = conn.autocommit
    conn.autocommit = True
    with conn.cursor() as cur:
        for s in stmts:
            cur.execute(s)
    conn.autocommit = old


@pytest.fixture(scope="session")
def fixture_db():
    if not TEST_DB_ENABLED:
        pytest.skip("QM_TEST_PG_PORT not set")
    from tests.db import fixtures

    conn = _connect()
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("DROP SCHEMA IF EXISTS analytics CASCADE")
        cur.execute("DROP SCHEMA IF EXISTS qcm CASCADE")
        cur.execute("DROP SCHEMA IF EXISTS public CASCADE")
        cur.execute("CREATE SCHEMA public")
        cur.execute((_HERE / "schema.sql").read_text(encoding="utf-8"))
        # The migration file exactly as written (it has its own BEGIN/COMMIT).
        cur.execute((_MIGRATIONS / "009_analytics_schema.sql").read_text(encoding="utf-8"))
        # Lending Intelligence port: rules (007), config tables (012), extended
        # facts / loan book / campaign tables (013).
        for m in ("007_create_intel_rules.sql", "012_intel_config_tables.sql",
                  "013_journey_facts_extended.sql"):
            cur.execute((_MIGRATIONS / m).read_text(encoding="utf-8"))
    conn.autocommit = False
    counts = fixtures.load(conn, fixtures.generate())
    counts.update(fixtures.load_intel_extras(conn))
    with conn.cursor() as cur:
        cur.execute("ANALYZE")
    conn.commit()
    yield {"conn": conn, "counts": counts}
    conn.close()


@pytest.fixture()
def rollups_on(monkeypatch):
    from app.repositories import rollups
    monkeypatch.setenv("ANALYTICS_ROLLUPS_ENABLED", "1")
    rollups.reset_state()
    yield
    rollups.reset_state()


@pytest.fixture()
def rollups_off(monkeypatch):
    from app.repositories import rollups
    monkeypatch.setenv("ANALYTICS_ROLLUPS_ENABLED", "0")
    rollups.reset_state()
    yield
    rollups.reset_state()
