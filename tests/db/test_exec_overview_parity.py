"""Executive Overview: legacy (git HEAD) vs rewritten SQL — identical results.

Runs on the local disposable fixture DB only (see tests/db/conftest.py).

Compared for every combination of basis × channel × lender × range:
  * legacy  — the six original per-section queries (tests/legacy/*_head.py)
  * live    — the new single-statement bundle over the live tables
  * facts   — the new bundle over analytics.journey_facts (after a backfill)
"""
import itertools
import json
from decimal import Decimal

import pytest

from app.repositories import executive_overview as new_repo
from app.workers import rollup as worker
from tests.legacy import executive_overview_head as legacy

COMBOS = list(itertools.product(
    ("cohort", "event"),
    ("all", "web", "app"),
    ("all", "fintree"),
    (("2026-08-20", "2026-12-15"), ("2026-10-01", "2026-10-07"), ("2026-11-03", "2026-11-03")),
))


def _norm(v):
    """Decimal/float → rounded float, recursively; dict/list preserved."""
    if isinstance(v, (Decimal, float)):
        return round(float(v), 6)
    if isinstance(v, dict):
        return {k: _norm(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_norm(x) for x in v]
    return v


def _legacy_bundle(d0, d1, channel, lender, basis, window_days=30, direct=("unknown",)):
    return {
        "agg": legacy.fetch_overview_agg(d0, d1, channel, lender, basis=basis),
        "partner": legacy.fetch_partner_split(d0, d1, channel, lender, basis=basis,
                                              window_days=window_days, direct_channels=direct),
        "lender_rows": legacy.fetch_lender_split(d0, d1, channel, basis=basis),
        "daily": legacy.fetch_daily_activity(d0, d1, channel, lender),
        "needs": legacy.fetch_needs_attention(channel),
        "channels": legacy.fetch_by_channel(d0, d1, channel, lender),
    }


def _canon(bundle):
    # Numbers first (Decimal → float), then a JSON round trip for dates.
    b = json.loads(json.dumps(_norm(bundle), default=str))
    # Ties in the original ORDER BYs are resolved arbitrarily; compare as sets.
    b["lender_rows"] = sorted(b["lender_rows"], key=lambda r: r["lender_name"])
    b["channels"] = sorted(b["channels"], key=lambda r: r["channel"])
    return b


@pytest.fixture(scope="module")
def facts_built(fixture_db):
    conn = worker.connect()
    try:
        worker.backfill_facts(conn)
    finally:
        conn.close()
    return True


def test_fixture_exercises_edge_cases(fixture_db):
    """Guard: the synthetic data really contains the cases the rewrite touches."""
    from app.core.database import run_query
    r = run_query("""
        SELECT
          (SELECT count(*) FROM kyc_profiles o WHERE application_id IS NOT NULL
             AND NOT EXISTS (SELECT 1 FROM journey_workflows w WHERE w.application_id = o.application_id)) AS orphans,
          (SELECT count(*) FROM core_users WHERE phone_number IS NULL) AS null_phones,
          (SELECT count(*) FROM lending_loan_disbursements WHERE status = 'completed') AS disbursed,
          (SELECT count(*) FROM comms_firebase_logs) AS app_phones
    """)[0]
    assert r["orphans"] > 10 and r["null_phones"] > 5 and r["disbursed"] > 20 and r["app_phones"] > 20


@pytest.mark.parametrize("basis,channel,lender,rng", COMBOS)
def test_bundle_live_matches_legacy(fixture_db, basis, channel, lender, rng):
    d0, d1 = rng
    expected = _canon(_legacy_bundle(d0, d1, channel, lender, basis))
    got = _canon(new_repo.fetch_overview_bundle(d0, d1, channel, lender, basis=basis,
                                                window_days=30, direct_channels=("unknown",)))
    assert got == expected


@pytest.mark.parametrize("basis,channel,lender,rng", COMBOS)
def test_bundle_facts_matches_legacy(fixture_db, facts_built, basis, channel, lender, rng):
    d0, d1 = rng
    expected = _canon(_legacy_bundle(d0, d1, channel, lender, basis))
    got = _canon(new_repo.fetch_overview_bundle(d0, d1, channel, lender, basis=basis,
                                                window_days=30, direct_channels=("unknown",),
                                                source="facts"))
    assert got == expected


def test_partner_direct_channel_list(fixture_db):
    """Bound-parameter direct-channel list behaves like the old IN (…) literal."""
    d0, d1 = "2026-08-20", "2026-12-15"
    direct = ("unknown", "cready")
    exp = _canon(_legacy_bundle(d0, d1, "all", "all", "cohort", 15, direct))["partner"]
    got = _canon(new_repo.fetch_overview_bundle(d0, d1, "all", "all", "cohort", 15, direct))["partner"]
    assert got == exp


def test_service_payload_identical(fixture_db, monkeypatch):
    """Full service output (KPIs, sections) is unchanged apart from the
    additive meta.source field."""
    from app.services import executive_overview as svc
    from tests.legacy import executive_overview_head as legacy_repo

    new_payload = svc.overview("2026-09-01", "2026-11-30", "all", "all", "cohort")

    # Re-run the service against the legacy repository functions.
    monkeypatch.setattr(svc.repo, "fetch_overview_bundle",
                        lambda d0, d1, channel, lender, basis, window_days, direct_channels, source:
                        _legacy_bundle(d0, d1, channel, lender, basis, window_days, direct_channels))
    old_payload = svc.overview("2026-09-01", "2026-11-30", "all", "all", "cohort")
    assert legacy_repo is not None
    new_payload["meta"].pop("source")
    old_payload["meta"].pop("source")

    def canon(p):
        p = json.loads(json.dumps(_norm(p), default=str))
        for s in p["sections"]:
            if s["type"] == "table" and s["title"] in ("By lender", "By channel (signup cohort)"):
                s["rows"] = sorted(s["rows"], key=lambda r: r["name"])
        return p
    assert canon(new_payload) == canon(old_payload)
