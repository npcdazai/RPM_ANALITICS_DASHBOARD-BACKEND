"""run_query(serial=True) disables parallel workers for that statement only:
the SET LOCAL must not leak to the next query on the pooled connection.
Local disposable fixture DB only."""
from app.core.database import run_query


def test_serial_is_statement_scoped(fixture_db):
    default = run_query("SELECT current_setting('max_parallel_workers_per_gather') AS v")[0]["v"]
    assert default != "0"
    inside = run_query("SELECT current_setting('max_parallel_workers_per_gather') AS v", serial=True)
    assert inside[0]["v"] == "0"
    for _ in range(5):   # every pooled connection is back to the default
        assert run_query("SELECT current_setting('max_parallel_workers_per_gather') AS v")[0]["v"] == default
