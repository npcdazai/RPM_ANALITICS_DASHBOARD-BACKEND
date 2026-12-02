"""/overview/platform-summary: the rollup fast path (daily signups by
platform + first/repeat fees) returns exactly what the live path returns,
and falls back to live while days are not yet aggregated with the split.
Local disposable fixture DB only."""
from datetime import date, timedelta

import pytest

from app.core.database import run_query
from app.repositories import rollups
from app.services import overview as svc
from app.workers import rollup as worker

# Fee platform comes from a different rule on the fast path (the payment's own
# platform instead of the KYC's latest payment); on production they are equal
# for every fee (checked 02-Dec-2026). Compared separately below.
_FEE_PLATFORM = ("fees",)


@pytest.fixture(scope="module")
def wconn(fixture_db):
    conn = worker.connect()
    worker.run_backfill(conn)
    yield conn
    conn.close()


def _both(monkeypatch, d0, d1):
    monkeypatch.setenv("ANALYTICS_ROLLUPS_ENABLED", "0")
    rollups.reset_state()
    live = svc.platform_summary(d0, d1)
    monkeypatch.setenv("ANALYTICS_ROLLUPS_ENABLED", "1")
    rollups.reset_state()
    fast_tot = rollups.platform_summary_totals(d0 or date.today().isoformat(), d1 or date.today().isoformat())
    fast = svc.platform_summary(d0, d1)
    return live, fast, fast_tot


def _ranges():
    span = run_query("""SELECT MIN(completed_at)::date AS lo, MAX(completed_at)::date AS hi FROM billing_payments
                        WHERE payment_type = 'assessment_fee' AND status = 'completed'""")[0]
    lo, hi = span["lo"], span["hi"]
    mid = lo + (hi - lo) / 2
    return [(lo.isoformat(), hi.isoformat()),                                   # whole history
            (mid.isoformat(), (mid + timedelta(days=30)).isoformat()),          # a month inside it
            ((date.today() - timedelta(days=3)).isoformat(), date.today().isoformat()),  # spans the live tail
            (None, None)]                                                       # "today" default


def test_fast_path_equals_live(fixture_db, wconn, monkeypatch):
    checked = 0
    for d0, d1 in _ranges():
        live, fast, tot = _both(monkeypatch, d0, d1)
        assert tot is not None, f"fast path not used for {d0}..{d1}"
        for key in live:
            if key in _FEE_PLATFORM:
                assert fast[key]["all"] == live[key]["all"], (d0, d1, key)
                assert (fast[key]["web"] + fast[key]["app"] + fast[key]["unknown"]) == fast[key]["all"]
            else:
                assert fast[key] == live[key], (d0, d1, key, fast[key], live[key])
        checked += live["fees"]["all"]
    # the fixture must exercise first AND repeat fees, or the test proves little
    whole, _, _ = _both(monkeypatch, *_ranges()[0])
    assert whole["fees_first"]["all"] > 0 and whole["fees_repeat"]["all"] > 0 and checked > 0


def test_unsplit_days_fall_back_to_live_until_rebuild(fixture_db, wconn, monkeypatch):
    d0, d1 = _ranges()[0]
    c = fixture_db["conn"]
    with c.cursor() as cur:   # simulate rows written before the spec change
        cur.execute("UPDATE analytics.daily_metrics SET amount2 = NULL, cnt_a = 0 "
                    "WHERE metric = 'af_paid' AND day = (SELECT MIN(day) FROM analytics.daily_metrics "
                    "WHERE metric = 'af_paid')")
    c.commit()
    monkeypatch.setenv("ANALYTICS_ROLLUPS_ENABLED", "1")
    rollups.reset_state()
    assert rollups.platform_summary_totals(d0, d1) is None          # -> live query, never wrong numbers
    out = worker.run_rebuild(wconn, ["af_paid", "signups"])
    assert out["af_paid"]["rows"] > 0 and out["signups"]["rows"] > 0
    live, fast, tot = _both(monkeypatch, d0, d1)
    assert tot is not None
    assert fast["fees_first"] == live["fees_first"] and fast["fees_repeat_amt"] == live["fees_repeat_amt"]
    assert fast["signups"] == live["signups"]


def test_rebuild_rejects_unknown_metric(wconn):
    with pytest.raises(ValueError):
        worker.run_rebuild(wconn, ["nope"])
