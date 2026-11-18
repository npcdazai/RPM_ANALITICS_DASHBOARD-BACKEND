# tests/ — unit tests

Pure-Python unit tests that never touch Postgres or Redis. The DB-dependent
layer (`app.repositories.*`) is monkey-patched per test with small in-memory
fakes.

**Run**:

```
pip install -r requirements-dev.txt
pytest -q
```

Golden-response integration tests live in `scripts/golden.py`, not here —
those boot the real app against the real warehouse.
