"""Shared test setup.

Unit tests (tests/test_*.py) run WITHOUT a database: repositories are
monkey-patched with in-memory fakes.

Database tests (tests/db/) run only against a LOCAL, DISPOSABLE PostgreSQL
that the tester creates (e.g. `initdb` + `pg_ctl` in a temp dir). They are
skipped unless QM_TEST_PG_PORT is set. When it is, every DB_* setting is
overridden here — before any `app.*` import — so the app code under test can
never reach a shared, staging or production database:

    QM_TEST_PG_HOST   (default 127.0.0.1; must be a loopback address)
    QM_TEST_PG_PORT   (required to enable DB tests)
    QM_TEST_PG_USER   (default qm_test)
    QM_TEST_PG_DB     (default qm_fixture)
"""
import os
import sys
from pathlib import Path

# Make `import app.…` resolve from the backend root.
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

# Silence the config warnings about missing env vars during test import.
os.environ.setdefault("AUTH_USERNAME", "testadmin")
os.environ.setdefault("AUTH_PASSWORD", "TestAdmin!Pw2026")
os.environ.setdefault("JWT_SECRET", "test-secret-do-not-use-in-prod")
os.environ.setdefault("DB_HOST", "127.0.0.1")
os.environ.setdefault("ALLOW_REMOTE_DB", "1")
# Tests never talk to a real Redis: point at a closed port so the cache layer
# takes its documented "Redis down" path unless a test installs a fake client.
os.environ["REDIS_URL"] = "redis://127.0.0.1:1/0"

TEST_DB_ENABLED = bool(os.getenv("QM_TEST_PG_PORT"))
if TEST_DB_ENABLED:
    host = os.getenv("QM_TEST_PG_HOST", "127.0.0.1")
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise RuntimeError("QM_TEST_PG_HOST must be a loopback address — DB tests "
                           "only run against a local disposable database.")
    os.environ["DB_HOST"] = host
    os.environ["DB_PORT"] = os.environ["QM_TEST_PG_PORT"]
    os.environ["DB_USER"] = os.getenv("QM_TEST_PG_USER", "qm_test")
    os.environ["DB_PASSWORD"] = "local-trust-auth"   # ignored by a trust-auth test cluster
    os.environ["DB_NAME"] = os.getenv("QM_TEST_PG_DB", "qm_fixture")
