"""Shared test setup.

Tests in this directory run WITHOUT a database. The admin surface talks to
Postgres through `app.repositories.*` modules — those are monkey-patched in
each test with small in-memory fakes. No fixture here imports psycopg2 or
opens a real connection.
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
