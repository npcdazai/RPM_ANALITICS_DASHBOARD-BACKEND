"""Nightly repair: a hard DELETE of an old row (invisible to incremental
passes) is repaired by run_nightly, and nightly_due fires once per IST day.
Local disposable fixture DB only."""
from app.workers import rollup as worker


def _exec(conn, sql, params=None):
    with conn.cursor() as cur:
        cur.execute(sql, params)
        rows = cur.fetchall() if cur.description else None
    conn.commit()
    return rows


def _month_gap(conn, month):
    return _exec(conn, """
        SELECT (SELECT count(*) FROM core_users
                 WHERE to_char((created_at AT TIME ZONE 'Asia/Kolkata')::date, 'YYYY-MM') = %(m)s)
             - (SELECT coalesce(sum(cnt), 0) FROM analytics.daily_metrics
                 WHERE metric = 'signups' AND to_char(day, 'YYYY-MM') = %(m)s)""", {"m": month})[0][0]


def test_nightly_repairs_hard_delete(fixture_db):
    c = fixture_db["conn"]
    w = worker.connect()
    try:
        _exec(c, """INSERT INTO core_users (user_id, phone_number, created_at, platform, _synced_at)
                    VALUES ('zn0000000000000000000001', '9999000091', now() - interval '40 days', 'web', now())""")
        month = _exec(c, "SELECT to_char(((now() - interval '40 days') AT TIME ZONE 'Asia/Kolkata')::date, 'YYYY-MM')")[0][0]
        worker.backfill_source(w, "core_users")
        assert _month_gap(c, month) == 0
        _exec(c, "DELETE FROM core_users WHERE user_id = 'zn0000000000000000000001'")
        assert _month_gap(c, month) == -1      # rollup now over-counts the deleted row

        out = worker.run_nightly(w)
        assert "signups" in out["verify"]["drift"] and out["verify"]["fixed"]
        assert _month_gap(c, month) == 0

        # nightly_due: due once per IST day, after the configured hour.
        worker.NIGHTLY_HOUR_IST, saved = 0, worker.NIGHTLY_HOUR_IST
        try:
            _exec(c, "DELETE FROM analytics.rollup_runs WHERE mode = 'nightly'")
            assert worker.nightly_due(w)
            worker._with_run(w, "nightly", lambda: {"ok": True})
            assert not worker.nightly_due(w)
        finally:
            worker.NIGHTLY_HOUR_IST = saved
    finally:
        w.close()
