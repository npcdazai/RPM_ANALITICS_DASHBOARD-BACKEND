"""steps_completed rollup (03-Dec-2026): the /funnel activity step counts read
from analytics.daily_metrics + live tail equal the live query, for any range,
and stay equal after new completions. Local fixture DB only."""
from datetime import date, timedelta

import pytest

from app.core.database import run_query
from app.repositories import funnel as repo, rollups
from app.workers import rollup as worker


def _live(d0, d1):
    if d0 and d1:
        p = {"date_from": d0, "date_to": d1}
        def rng(col):
            return f"{col} >= %(date_from)s::date AND {col} < %(date_to)s::date + INTERVAL '1 day'"
    else:
        p = {}
        def rng(col):
            return f"{col} IS NOT NULL"
    return sorted(((r["code"] or ""), int(r["n"]), int(r["rep"])) for r in run_query(repo.steps_live_sql(rng), p))


def _roll(d0, d1):
    rows = rollups.activity_steps(d0, d1)
    assert rows is not None, "rollup path must be taken"
    return sorted(((r["code"] or ""), int(r["n"]), int(r["rep"])) for r in rows)


@pytest.fixture(scope="module")
def wconn(fixture_db):
    c = fixture_db["conn"]
    with c.cursor() as cur:   # journeys start when created; makes repeat journeys exist
        cur.execute("UPDATE journey_workflows SET workflow_started_at = created_at WHERE workflow_started_at IS NULL")
    c.commit()
    conn = worker.connect()
    worker.run_backfill(conn)
    yield conn
    conn.close()


def _ranges():
    span = run_query("SELECT MIN(completed_at)::date AS lo, MAX(completed_at)::date AS hi "
                     "FROM journey_workflow_steps WHERE status = 'completed'")[0]
    lo, hi, today = span["lo"], span["hi"], date.today()
    return [(None, None), (lo.isoformat(), hi.isoformat()),
            ((lo + (hi - lo) / 3).isoformat(), (lo + (hi - lo) * 2 / 3).isoformat()),
            ((today - timedelta(days=6)).isoformat(), today.isoformat())]


def test_rollup_equals_live(fixture_db, wconn, rollups_on):
    total = 0
    for d0, d1 in _ranges():
        live = _live(d0, d1)
        assert _roll(d0, d1) == live, (d0, d1)
        total += sum(n for _, n, _ in live)
    assert total > 0, "fixture must have completed steps"
    assert any(rep for _, _, rep in _live(None, None)), "fixture must have repeat journeys"


def test_new_completion_visible_before_and_after_a_pass(fixture_db, wconn, rollups_on):
    c = fixture_db["conn"]
    wf = run_query("SELECT workflow_id FROM journey_workflows LIMIT 1")[0]["workflow_id"]
    with c.cursor() as cur:
        cur.execute("""INSERT INTO journey_workflow_steps (workflow_id, step_name, step_code, status, completed_at)
                       VALUES (%s, 'zz_rollup_test', 'pan_verification', 'completed', now())""", (wf,))
    c.commit()
    today = date.today().isoformat()
    assert _roll(today, today) == _live(today, today)          # live tail, no pass yet
    res = worker.run_incremental(wconn)
    assert "journey_workflow_steps" not in res.failed
    assert _roll(None, None) == _live(None, None)               # after the pass


def test_verify_finds_no_drift(fixture_db, wconn):
    out = worker.run_verify(wconn, fix=False)
    assert "steps_completed" not in out["drift"]
