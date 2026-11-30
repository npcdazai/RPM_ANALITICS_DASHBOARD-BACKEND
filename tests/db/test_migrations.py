"""Index migrations 008/010 and their rollbacks apply cleanly — LOCAL DB only.

Validates syntax, CONCURRENTLY-outside-a-transaction usage, IF [NOT] EXISTS
idempotency, and that the planner can use the new indexes for the predicates
they were designed for.
"""
from tests.db.conftest import apply_index_migration

NEW_008 = {"idx_baf_paid_at_confirmed", "idx_wf_application_id", "idx_wf_created_at",
           "idx_steps_completed_at", "idx_payments_type_status_completed"}


def _indexes(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT indexname FROM pg_indexes WHERE schemaname = 'public'")
        names = {r[0] for r in cur.fetchall()}
    conn.commit()
    return names


def test_008_apply_twice_and_rollback(fixture_db):
    conn = fixture_db["conn"]
    with conn.cursor() as cur:  # 008 also indexes journey_workflow_steps
        cur.execute("""CREATE TABLE IF NOT EXISTS journey_workflow_steps (
            workflow_id character(24), step_name text, step_code text, status text,
            completed_at timestamptz, PRIMARY KEY (workflow_id, step_name))""")
    conn.commit()
    apply_index_migration(conn, "008_dashboard_indexes.sql")
    apply_index_migration(conn, "008_dashboard_indexes.sql")   # idempotent
    assert NEW_008 <= _indexes(conn)
    with conn.cursor() as cur:
        cur.execute("SET enable_seqscan = off")
        cur.execute("EXPLAIN SELECT COUNT(*) FROM billing_assessment_fees "
                    "WHERE assessment_fee_confirmed = true AND processing_fee_paid_at >= now() - interval '1 day'")
        plan = "\n".join(r[0] for r in cur.fetchall())
        cur.execute("RESET enable_seqscan")
    conn.commit()
    assert "idx_baf_paid_at_confirmed" in plan
    apply_index_migration(conn, "008_dashboard_indexes.rollback.sql")
    apply_index_migration(conn, "008_dashboard_indexes.rollback.sql")
    assert not (NEW_008 & _indexes(conn))


def test_010_apply_and_rollback(fixture_db):
    conn = fixture_db["conn"]
    apply_index_migration(conn, "010_rollup_change_indexes.sql")
    assert "idx_core_users_synced_at" in _indexes(conn)
    apply_index_migration(conn, "010_rollup_change_indexes.rollback.sql")
    assert "idx_core_users_synced_at" not in _indexes(conn)


NEW_016 = {"idx_kycscore_fetched_at", "idx_baf_paid_at_confirmed", "idx_disb_completed_at_amounts"}


def test_016_apply_and_rollback(fixture_db):
    conn = fixture_db["conn"]
    apply_index_migration(conn, "016_kpi_live_tail_indexes.sql")
    apply_index_migration(conn, "016_kpi_live_tail_indexes.sql")            # idempotent
    assert NEW_016 <= _indexes(conn)
    apply_index_migration(conn, "016_kpi_live_tail_indexes.rollback.sql")
    apply_index_migration(conn, "016_kpi_live_tail_indexes.rollback.sql")
    assert not (NEW_016 & _indexes(conn))


def test_017_index_serves_leads_default_order(fixture_db):
    """The Leads table's default-order page can be read straight off the
    017 index (no sort), and the migration applies/rolls back idempotently."""
    from app.services import _paging as PG, intel_leads
    conn = fixture_db["conn"]
    seen = []
    orig = PG.paged_query
    PG.paged_query = lambda b, p, s, r, run=None, ctes="": orig(
        b, p, s, r, run=lambda q, a: seen.append((q, a)) or [], ctes=ctes)
    try:
        intel_leads.table_page({"d0": "2026-09-01", "d1": "2026-11-30", "basis": "cohort", "dim": "channel",
                                "dim_label": "Channel", "pii": False},
                               PG.PageReq(page=1, page_size=25, sort="signup_at", dir="desc"))
    finally:
        PG.paged_query = orig
    sql, params = seen[0]
    apply_index_migration(conn, "017_journey_facts_leads_order_index.sql")
    apply_index_migration(conn, "017_journey_facts_leads_order_index.sql")
    with conn.cursor() as cur:
        cur.execute("SET enable_sort = off")          # use the index if it CAN give the order
        cur.execute("EXPLAIN " + sql, params)
        plan = "\n".join(r[0] for r in cur.fetchall())
        cur.execute("RESET enable_sort")
    conn.rollback()
    assert "journey_facts_signup_desc_journey_idx" in plan and "Sort" not in plan, plan
    apply_index_migration(conn, "017_journey_facts_leads_order_index.rollback.sql")
    apply_index_migration(conn, "017_journey_facts_leads_order_index.rollback.sql")
    assert "journey_facts_signup_desc_journey_idx" not in _indexes(conn)
