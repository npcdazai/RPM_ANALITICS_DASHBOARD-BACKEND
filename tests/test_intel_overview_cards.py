"""E1-E5 on the Intel executive overview (no DB)."""
from app.services import intel_overview as O
from app.services._sql import intel as I


def _agg():
    keys = ("af_paid", "new_af", "repeat_af", "disbursed", "new_disb", "repeat_disb", "signups",
            "eligible_af", "late_af", "lender_rejected", "screening_exit")
    a = {k: 0 for k in keys}
    a.update({"af_paid": 100, "new_af": 93, "repeat_af": 7, "signups": 310, "leads_per_day": 31.0,
              "af_amount": 9900.0, "new_af_amt": 9207.0, "repeat_af_amt": 693.0, "principal": 0.0,
              "new_amt": 0.0, "repeat_amt": 0.0, "avg_af": 99.0, "avg_ticket": None, "ats_new": None,
              "ats_repeat": None, "af_to_disb_period": None, "af_to_disb_period_new": None,
              "af_to_disb_period_repeat": None, "signup_to_af": 30.0, "af_to_disb": 5.0, "af_to_disb_new": 4.0,
              "af_to_disb_repeat": 9.0, "signup_to_disb": 1.5, "qm_commission": 0.0, "partner_share": 100.0,
              "contribution": 8000.0, "direct_cost": 1800.0, "whatsapp_cost": 1500.0})
    return a


def _page(monkeypatch, wa_ok=True, basis="event", as_of=None):
    monkeypatch.setattr(O.R, "current", lambda: {})
    monkeypatch.setattr(I, "campaign_cost_total", lambda d0, d1: 1500.0)
    monkeypatch.setattr(I, "campaign_import_ok", lambda: wa_ok)
    monkeypatch.setattr(I, "agg", lambda *a, **k: _agg())
    monkeypatch.setattr(I, "breakdown", lambda *a, **k: [])
    monkeypatch.setattr(I, "lender_split", lambda *a, **k: {"type": "table"})
    monkeypatch.setattr(O, "_daily", lambda f: [])
    monkeypatch.setattr(O, "_needs_counts", lambda f, r: {"stuck": 1, "rfd": 171, "inside": 2, "near": 1, "expired": 3})
    monkeypatch.setattr(O, "_signup_users", lambda f: 300)
    f = {"d0": "2026-12-01", "d1": "2026-12-09", "basis": basis}
    if as_of:
        f["as_of"] = as_of
    return O.page(f)


def test_signups_card_restored(monkeypatch):
    k = {x["label"]: x for x in _page(monkeypatch)["kpis"]}
    assert "Journeys started" not in k
    s = k["Signups"]
    assert s["value"] == 310 and s["note"].startswith("31 signups a day") and "300 unique users" in s["note"]
    assert "signup cohort" in s["group"]


def test_rfd_card_and_needs_row(monkeypatch):
    p = _page(monkeypatch)
    k = {x["label"]: x for x in p["kpis"]}
    assert k["Ready for disbursal (RFD)"]["value"] == 171
    needs = next(s for s in p["sections"] if s.get("title", "").startswith("Needs attention"))
    assert needs["title"] == "Needs attention (all history, as of now)"            # default as_of = now
    assert any(r["item"].startswith("Ready for disbursal") for r in needs["rows"])
    p = _page(monkeypatch, as_of="range_end")
    needs = next(s for s in p["sections"] if s.get("title", "").startswith("Needs attention"))
    assert "as of end of 2026-12-09" in needs["title"]


def test_fresh_repeat_and_contribution_notes(monkeypatch):
    k = {x["label"]: x for x in _page(monkeypatch)["kpis"]}
    assert k["AF paid: fresh | repeat users"]["value"] == "93 | 7"
    assert k["AF paid: fresh | repeat users"]["note"] == "fresh 93.0% · repeat 7.0%"
    assert "of which WhatsApp ₹1,500" in k["Direct contribution"]["note"]
    k = {x["label"]: x for x in _page(monkeypatch, wa_ok=False)["kpis"]}
    assert "WhatsApp cost NOT loaded" in k["Direct contribution"]["note"]


def test_as_of_sql():
    assert I.AS_OF == "LEAST(now(), (%(d1)s::date + 1)::timestamptz)"
    past = {"d0": "2026-12-01", "d1": "2026-12-09", "as_of": "range_end"}
    u = I.unpaid_lead_as_of(past)
    assert "af_at < LEAST" in u and "is_direct" in u
    assert "LEAST" in I.age_days_as_of(past)
    # default (and a range ending today) = the portal's "as of now" SQL
    for f in ({"d0": "2026-12-01", "d1": "2026-12-09"}, {"d0": "2026-12-01", "d1": "2999-12-31", "as_of": "range_end"}):
        assert I.unpaid_lead_as_of(f) == "NOT af_paid AND NOT is_direct AND NOT COALESCE(is_rejected, FALSE)"
        assert I.age_days_as_of(f) == "FLOOR(EXTRACT(EPOCH FROM now() - signup_at) / 86400)"
        assert I.as_of_label(f) == "as of now"
    assert I.as_of_label(past) == "as of end of 2026-12-09"


def test_as_of_param_declared():
    """as_of is a declared page parameter (else 422) on the pages that honour it."""
    from app.routers import intel_book, intel_core
    for mod, keys in ((intel_core, ("overview", "af")), (intel_book, ("collections", "npa", "alloc"))):
        for k in keys:
            v = mod.PAGE_EXTRAS[k]["as_of"]
            assert v(None, "as_of") == "now" and v("range_end", "as_of") == "range_end"
