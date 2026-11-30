"""Headline totals (rollup + live tail) are exact with NO worker pass after
new rows arrive — today, and late yesterday just before IST midnight (the
day boundary the tail exists to cover). Local disposable fixture DB only."""
import pytest

from app.repositories import credit, fees, kyc, overview, rollups
from app.services import overview as overview_svc
from app.workers import rollup as worker


def _exec(conn, sql, params=None):
    with conn.cursor() as cur:
        cur.execute(sql, params)
    conn.commit()


def _all(monkeypatch, enabled):
    monkeypatch.setenv("ANALYTICS_ROLLUPS_ENABLED", "1" if enabled else "0")
    rollups.reset_state()
    return {"users": kyc.fetch_total_users(), "kyc": kyc.fetch_total_kyc(),
            "user_kyc": kyc.fetch_user_kyc_totals(),
            "signups": fees.fetch_total_signups(), "bureau": credit.fetch_bureau_total(),
            "kpis": overview_svc.kpis("all")}


@pytest.fixture(scope="module")
def backfilled(fixture_db):
    w = worker.connect()
    worker.run_backfill(w)
    w.close()
    return fixture_db


def test_rollup_plus_tail_matches_live_without_a_pass(backfilled, monkeypatch):
    c = backfilled["conn"]
    assert _all(monkeypatch, True) == _all(monkeypatch, False)

    # New rows after the backfill; no incremental pass runs.
    _exec(c, """
        INSERT INTO core_users (user_id, phone_number, created_at, platform, _synced_at) VALUES
          ('zh0000000000000000000001', '9999000081', now(), 'web', now()),
          ('zh0000000000000000000002', '9999000082',
           (((now() AT TIME ZONE 'Asia/Kolkata')::date)::timestamp - interval '1 minute') AT TIME ZONE 'Asia/Kolkata',
           'web', now());
        INSERT INTO kyc_profiles (kyc_id, user_id, application_id, created_at, _synced_at)
        VALUES ('zh0000000000000000000k01', 'zh0000000000000000000001', 'APPZH1', now(), now());
        INSERT INTO kyc_credit_scores (kyc_id, score, fetched_at, _synced_at)
        VALUES ('zh0000000000000000000k01', NULL, now(), now());
        INSERT INTO billing_assessment_fees (kyc_id, user_id, assessment_fee_confirmed,
                                             processing_fee_paid_at, assessment_fee_amount, created_at, _synced_at)
        VALUES ('zh0000000000000000000k01', 'zh0000000000000000000001', true, now(), 149, now(), now());
    """)
    on, off = _all(monkeypatch, True), _all(monkeypatch, False)
    assert on == off
    monkeypatch.setenv("ANALYTICS_ROLLUPS_ENABLED", "1")
    rollups.reset_state()
    assert rollups.headline_totals() is not None, "rollup path must actually be taken"


def test_types_match_live(backfilled, monkeypatch):
    """Same Python types as the live queries (int counts, Decimal sums)."""
    monkeypatch.setenv("ANALYTICS_ROLLUPS_ENABLED", "1")
    rollups.reset_state()
    t = rollups.headline_totals()
    assert t is not None
    monkeypatch.setenv("ANALYTICS_ROLLUPS_ENABLED", "0")
    rollups.reset_state()
    from app.services._sql.platform import platform_cte
    live = overview.fetch_kpis(*platform_cte("all"))
    mapped = {"total_signups": t["signups"], "total_kyc": t["kyc"], "total_fees": t["fees"],
              "total_fees_amt": t["fees_amount"], "total_disb": t["disbursed"],
              "total_disb_amt": t["disbursed_amount"], "total_net": t["disbursed_amount2"],
              "pending": t["pending"]}
    assert {k: (type(v).__name__, v) for k, v in mapped.items()} == \
           {k: (type(v).__name__, v) for k, v in live.items()}
