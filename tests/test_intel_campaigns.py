"""Unit tests for the WhatsApp campaigns page and import helpers (no DB)."""
import hashlib
from datetime import date, datetime

from app.services import intel_campaigns as C
from app.workers import campaigns_import as CI


def _ev(cid, ph, event, first=True, amount=None, lender=None, channel=None):
    return {"campaign_id": cid, "phone_hash": ph, "event": event, "first_time": first, "amount": amount,
            "lender": lender, "channel": channel, "campaign_family": None}


def test_outcomes_unique_phones_first_time_only():
    o = C._outcomes([
        _ev("c1", "a", "application"), _ev("c1", "a", "application"), _ev("c1", "b", "application", first=False),
        _ev("c1", "a", "af_paid", amount=99.0), _ev("c1", "b", "af_paid", first=False, amount=149.0),
        _ev("c1", "a", "disbursed", first=False, amount=5000.0), _ev("c1", "c", "rejected"),
    ])["c1"]
    assert o == {"applications": 1.0, "af_paid": 1.0, "af_amount": 99.0, "disbursed": 1.0,
                 "disbursed_amount": 5000.0, "rejected": 1.0}


def test_share_falls_back_to_af_then_zero():
    assert C._share({"applications": 1, "af_paid": 0}, {"applications": 4, "af_paid": 9}) == 0.25
    assert C._share({"applications": 0, "af_paid": 1}, {"applications": 0, "af_paid": 2}) == 0.5
    assert C._share({"applications": 0, "af_paid": 0}, {"applications": 0, "af_paid": 0}) == 0.0


def test_unit_ratios_and_reminder_rule():
    r = C._unit({"cost": 100.0, "delivered": 50.0, "clicked": 10.0, "applications": 2.0, "af_paid": 3.0,
                 "af_amount": 300.0, "disbursed": 0.0, "disbursed_amount": 0.0, "rejected": 0.0})
    assert r["cpa"] == 50.0 and r["cpc"] == 10.0 and r["cpd"] is None
    assert r["af_pct"] is None          # more AF than applications (reminder campaign)
    assert r["ret"] == 3.0 and r["net"] == 200.0 and r["click_pct"] == 20.0


def test_phone_hash_matches_sql_definition(monkeypatch):
    monkeypatch.setattr(CI, "CAMPAIGN_PHONE_PEPPER", "pep")
    assert CI.phone_hash("9000000001") == hashlib.sha256(b"9000000001pep").hexdigest()
    assert CI.phone_hash("          ") is None and CI.phone_hash(None) is None


def test_page_groups_and_slices(monkeypatch):
    rows = [
        {"campaign_id": "c1", "send_day": date(2026, 10, 5), "campaign_name": "A", "family": "F1",
         "campaign_type": "Lead", "cost": 100, "delivered": 40, "clicked": 10, "applications": 4, "af_paid": 2,
         "af_amount": 200, "disbursed": 1, "disbursed_amount": 5000, "rejected": 0},
        {"campaign_id": "c2", "send_day": date(2026, 10, 7), "campaign_name": "B", "family": "F2",
         "campaign_type": None, "cost": 50, "delivered": 20, "clicked": 5, "applications": 0, "af_paid": 0,
         "af_amount": 0, "disbursed": 0, "disbursed_amount": 0, "rejected": 0},
    ]
    events = [_ev("c1", "p1", "application", channel="cready", lender="FINTREE FINANCE PRIVATE LIMITED"),
              _ev("c1", "p2", "application", channel="other")]

    def fake_query(sql, params=None):
        if "rollup_watermarks" in sql:
            return [{"first": date(2026, 10, 5), "synced_upto": datetime(2026, 11, 24, 9), "last_success_at":
                     datetime(2026, 11, 24, 9), "last_error": None, "last_error_at": None}]
        if "FROM analytics.campaign_funnel ORDER BY" in sql:
            return rows
        return [dict(e) for e in events]

    monkeypatch.setattr(C, "run_query", fake_query)
    base = {"d0": "2026-10-01", "d1": "2026-10-31", "basis": "cohort", "dim": "channel", "dim_label": "Channel"}
    out = C.page(dict(base))
    kp = {k["label"]: k["value"] for k in out["kpis"]}
    assert kp["Campaigns sent"] == 2 and kp["Campaign cost"] == 150.0 and kp["Applications"] == 4.0
    titles = [s["title"] for s in out["sections"]]
    assert titles[1] == "By month" and "By campaign type" in titles
    ctype = next(s for s in out["sections"] if s["title"] == "By campaign type")
    assert [r["label"] for r in ctype["rows"]] == ["Lead"] and ctype["rows"][0]["n"] == 2
    # "Every campaign" is a paged record list: page 1 embedded, highest cost first, period total kept
    every = next(s for s in out["sections"] if s["title"].startswith("Every campaign"))
    assert every["paging"]["id"] == "campaigns" and every["paging"]["total"] == 2
    assert every["paging"]["sort"] == "cost" and every["paging"]["dir"] == "desc"
    assert [r["_id"] for r in every["rows"]] == ["c1", "c2"] and every["rows"][0]["cpa"] == 25.0
    assert every["total"]["cost"] == 150.0
    out = C.page(dict(base, channel="cready"))
    kp = {k["label"]: k["value"] for k in out["kpis"]}
    # one of c1's four applications is in the slice → a quarter of its cost; c2 has no apps / AF → 0
    assert kp["Campaign cost (shared)"] == 25.0 and kp["Applications"] == 1.0
