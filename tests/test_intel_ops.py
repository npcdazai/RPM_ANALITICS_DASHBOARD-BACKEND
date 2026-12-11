"""Unit tests for the commercial-rules logic behind the intel records pages.
No database: the rules reader is monkey-patched."""
import copy

import pytest

from app.services import _intel_rules as R


@pytest.fixture(autouse=True)
def _fresh_rules(monkeypatch):
    R.invalidate()
    yield
    R.invalidate()


def _good():
    r = copy.deepcopy(R.DEFAULTS)
    r["npa_days"] = 60
    r["standards"] = {"signup_to_af": {"value": "25", "direction": "higher"}, "npa_pct": {"value": 3, "direction": "lower"},
                      "lender_rej": {"value": ""}}
    r["lender_limits"] = [{"lender": "fintree", "limit": "1000000", "effective_from": "2026-09-01"}, {"lender": ""}]
    return r


def test_validate_good_payload_cleans_and_canonicalises():
    out = R.validate(_good())
    assert out["npa_days"] == 60
    assert out["standards"] == {"signup_to_af": {"value": 25.0, "direction": "higher"},
                                "npa_pct": {"value": 3.0, "direction": "lower"}}
    assert out["lender_limits"] == [{"lender": "FINTREE FINANCE PRIVATE LIMITED", "limit": 1000000.0,
                                     "effective_from": "2026-09-01"}]
    assert out["af_share"][0]["window_days"] == 30


@pytest.mark.parametrize("mutate, msg", [
    (lambda r: r["af_share"][0].update(share_pct=120), "share %"),
    (lambda r: r["lenders"][0].update(client_share_pct=16), "client share"),
    (lambda r: r.update(npa_days=0), "NPA days"),
    (lambda r: r["gst"].update(interest_classification="X"), "interest classification"),
    (lambda r: r["gst"]["lenders"][0].update(af_mode="cash"), "af_mode"),
    (lambda r: r.update(targets={"2026-10": {"disb_amount": -1}}), "positive"),
    (lambda r: r.update(targets={"Oct-26": {"disb_amount": 1}}), "YYYY-MM"),
    (lambda r: r.update(charges_share=[{"lender": "fintree", "lender_share_pct": 101}]), "charges share"),
    (lambda r: r["lenders"][0].pop("client_share_pct"), "malformed"),
])
def test_validate_rejects_bad_payloads(mutate, msg):
    r = _good()
    mutate(r)
    with pytest.raises(ValueError, match=msg):
        R.validate(r)


def test_validate_rejects_non_object():
    with pytest.raises(ValueError):
        R.validate(["not", "a", "dict"])


def test_legacy_row_upgrade(monkeypatch):
    legacy = {"pf_rate": 0.15, "gst": 0.18, "partner_af_share": 0.4, "partner_window_days": 20,
              "lenders": [{"lender": "ruloans", "client_share_pct": 2.5, "effective_from": "2026-07-01"}]}
    monkeypatch.setattr(R, "_fetch_latest", lambda: {"id": 7, "rules": legacy, "saved_at": None, "saved_by": "m"})
    monkeypatch.setattr(R, "_redis_version", lambda: None)
    cur = R.current()
    assert cur["gst_pct"] == pytest.approx(18.0) and isinstance(cur["gst"], dict)
    assert cur["af_share"] == [{"channel": "*", "share_pct": pytest.approx(40.0), "window_days": 20,
                                "effective_from": "2026-01-01"}]
    assert cur["lenders"][0]["lender"] == "RULOANS FINANCIAL SERVICES P LTD"
    assert cur["partner_af_share"] == pytest.approx(0.4) and cur["partner_window_days"] == 20
    assert R.version() == 7
    assert R.gst_rate() == pytest.approx(0.18)
    assert R.lender_client_share("RULOANS FINANCIAL SERVICES P LTD") == pytest.approx(0.025)


@pytest.mark.parametrize("raw, full", [
    ("fintree", "FINTREE FINANCE PRIVATE LIMITED"),
    ("FINTREE", "FINTREE FINANCE PRIVATE LIMITED"),
    ("Fintree Finance", "FINTREE FINANCE PRIVATE LIMITED"),
    ("  ruloans financial services p ltd ", "RULOANS FINANCIAL SERVICES P LTD"),
    ("Some New Lender", "Some New Lender"),
    ("", ""),
    (None, None),
])
def test_canonical_lender(raw, full):
    assert R.canonical_lender(raw) == full


def test_rules_page_hides_internal_keys(monkeypatch):
    from app.services import intel_rules
    monkeypatch.setattr(R, "_fetch_latest", lambda: None)
    monkeypatch.setattr(R, "history", lambda limit=20: [])
    out = intel_rules.page()
    assert not [k for k in out["rules"] if k.startswith("_") or k in ("pf_rate", "partner_af_share")]
    assert out["version"] == 0


def test_standards_meta_uses_rules_values():
    from app.services.intel_standards import STANDARDS, standards_meta
    meta = standards_meta({"standards": {"npa_pct": {"value": 4.0, "direction": "lower"}}})
    assert len(meta) == len(STANDARDS)
    npa = next(m for m in meta if m["key"] == "npa_pct")
    assert npa["value"] == 4.0 and npa["direction"] == "lower"
    assert next(m for m in meta if m["key"] == "signup_to_af")["value"] is None


def test_leads_mask():
    from app.services.intel_leads import _mask
    assert _mask("+91 90000 00105", False) == "******0105"
    assert _mask("9000000105", True) == "9000000105"
    assert _mask(None, False) == ""


def test_api_range_clamped_not_refused():
    """I3 (11-Dec-2026): >31 days is clamped to the last 31 days with a notice."""
    from app.routers import intel_ops as ops
    f = ops.clamp_range({"d0": "2026-10-01", "d1": "2026-12-09"}, 31)
    assert f["d0"] == "2026-11-09" and f["requested_d0"] == "2026-10-01"
    assert ops.clamp_range({"d0": "2026-12-01", "d1": "2026-12-09"}, 31) == {"d0": "2026-12-01", "d1": "2026-12-09"}
    out = ops._with_clamp_note(f, {"needs": []})
    assert "at most 31 days" in out["notice"] and out["needs"][0]["item"] == "Range clamped"
    assert ops.PAGE_MAX_DAYS.get("api") is None
