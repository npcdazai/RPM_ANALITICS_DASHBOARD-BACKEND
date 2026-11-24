"""Migrations 012 / 013 (Lending Intelligence) apply twice, roll back and
re-apply cleanly — LOCAL disposable DB only. The session fixture already
applied them once; this leaves the schema as it found it (re-applied)."""
from pathlib import Path

_M = Path(__file__).resolve().parents[2] / "migrations"


def _run(conn, name):
    old = conn.autocommit
    conn.autocommit = True                 # the files carry their own BEGIN / COMMIT
    with conn.cursor() as cur:
        cur.execute((_M / name).read_text(encoding="utf-8"))
    conn.autocommit = old


def _cols(conn, schema, table):
    with conn.cursor() as cur:
        cur.execute("SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = %s AND table_name = %s", (schema, table))
        out = {r[0] for r in cur.fetchall()}
    conn.commit()
    return out


def _tables(conn, schema):
    with conn.cursor() as cur:
        cur.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = %s", (schema,))
        out = {r[0] for r in cur.fetchall()}
    conn.commit()
    return out


def test_012_idempotent_and_rollback(fixture_db):
    conn = fixture_db["conn"]
    new = {"intel_daily_targets", "intel_upload_log", "intel_expenses", "collection_allocations"}
    _run(conn, "012_intel_config_tables.sql")
    assert new <= _tables(conn, "qcm")
    _run(conn, "012_intel_config_tables.rollback.sql")
    assert not (new & _tables(conn, "qcm"))
    assert "intel_rules" in _tables(conn, "qcm")          # 007's table is untouched
    _run(conn, "012_intel_config_tables.sql")
    assert new <= _tables(conn, "qcm")


def test_013_idempotent_and_rollback(fixture_db):
    conn = fixture_db["conn"]
    ext = {"channel", "campaign_family", "phone_hash", "repeat_cust", "due_at", "dob"}
    _run(conn, "013_journey_facts_extended.sql")
    assert ext <= _cols(conn, "analytics", "journey_facts")
    assert {"loan_book", "loan_payments", "campaign_touches", "campaign_daily"} <= _tables(conn, "analytics")
    with conn.cursor() as cur:
        cur.execute("SELECT analytics.try_date('2026-02-30'), analytics.try_date('2026-02-28')")
        bad, good = cur.fetchone()
    conn.commit()
    assert bad is None and str(good) == "2026-02-28"
    _run(conn, "013_journey_facts_extended.rollback.sql")
    assert not (ext & _cols(conn, "analytics", "journey_facts"))
    assert "journey_id" in _cols(conn, "analytics", "journey_facts")   # 009's columns stay
    _run(conn, "013_journey_facts_extended.sql")
    assert ext <= _cols(conn, "analytics", "journey_facts")
