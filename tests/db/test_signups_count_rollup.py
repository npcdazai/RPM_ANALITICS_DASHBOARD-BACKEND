"""rollups.signups_count (03-Dec-2026): /funnel activity sign-ups from the
daily rollup + live tail equal the live core_users count, for any range,
including sign-ups that arrive after the backfill. Local fixture DB only."""
from datetime import date, timedelta

import pytest

from app.core.database import run_query
from app.repositories import rollups
from app.workers import rollup as worker


def _live(d0, d1):
    if d0:
        return run_query("SELECT COUNT(*) AS n FROM core_users WHERE created_at >= %(a)s::date "
                         "AND created_at < %(b)s::date + INTERVAL '1 day'", {"a": d0, "b": d1})[0]["n"]
    return run_query("SELECT COUNT(*) AS n FROM core_users WHERE created_at IS NOT NULL")[0]["n"]


@pytest.fixture(scope="module")
def backfilled(fixture_db):
    conn = worker.connect()
    worker.run_backfill(conn)
    conn.close()
    return fixture_db


def test_signups_count_equals_live(backfilled, rollups_on):
    span = run_query("SELECT MIN(created_at)::date AS lo, MAX(created_at)::date AS hi FROM core_users")[0]
    today = date.today()
    ranges = [(None, None), (span["lo"].isoformat(), span["hi"].isoformat()),
              ((today - timedelta(days=6)).isoformat(), today.isoformat()),
              ((today - timedelta(days=89)).isoformat(), today.isoformat())]
    for d0, d1 in ranges:
        n = rollups.signups_count(d0, d1)
        assert n is not None, "rollup path must be taken"
        assert n == _live(d0, d1), (d0, d1)


def test_new_signup_counted_without_a_pass(backfilled, rollups_on):
    c = backfilled["conn"]
    with c.cursor() as cur:
        cur.execute("INSERT INTO core_users (user_id, phone_number, created_at, platform) "
                    "VALUES ('su0000000000000000000001', '9999000091', now(), 'web')")
    c.commit()
    today = date.today().isoformat()
    assert rollups.signups_count(today, today) == _live(today, today)
    assert rollups.signups_count(None, None) == _live(None, None)


def test_not_ready_returns_none(backfilled, rollups_off):
    assert rollups.signups_count(None, None) is None
