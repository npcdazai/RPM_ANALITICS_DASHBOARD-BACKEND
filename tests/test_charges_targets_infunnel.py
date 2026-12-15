"""11-Dec-2026 features: charges sharing per lender × charge type, lender ×
fresh/repeat targets, and the In-funnel now page. No database: queries are
monkey-patched."""
import copy
from datetime import date, datetime

import pytest

from app.services import _intel_rules as R
from app.services import intel_economics as E
from app.services import intel_infunnel as F
from app.services import intel_target as T

FT, RU = "FINTREE FINANCE PRIVATE LIMITED", "RULOANS FINANCIAL SERVICES P LTD"


@pytest.fixture(autouse=True)
def _fresh_rules():
    R.invalidate()
    yield
    R.invalidate()


# ── Feature 1: charges sharing ───────────────────────────────────────────────

def test_default_charges_share_is_owner_decision():
    rules = copy.deepcopy(R.DEFAULTS)
    assert R.charges_qm_share(rules, FT, "bounce") == 0.0
    assert R.charges_qm_share(rules, FT, "penal") == 1.0
    assert R.charges_qm_share(rules, RU, "bounce") == 1.0
    assert R.charges_qm_share(rules, RU, "penal") == 1.0
    assert R.charges_qm_share(rules, "EMKAY FINANCE", "bounce") == 1.0      # unknown lender = 100% QM
    assert R.charges_qm_share(rules, None, "penal") == 1.0


def test_charges_share_is_effective_dated():
    rules = {"charges_share": [
        {"lender": FT, "charge_type": "penal", "qm_share_pct": 100, "effective_from": "2026-01-01"},
        {"lender": FT, "charge_type": "penal", "qm_share_pct": 40, "effective_from": "2026-12-05"}]}
    assert R.charges_qm_share(rules, FT, "penal", date(2026, 12, 4)) == 1.0
    assert R.charges_qm_share(rules, FT, "penal", date(2026, 12, 5)) == pytest.approx(0.4)
    assert R.charges_qm_share(rules, "fintree", "penal") == pytest.approx(0.4)          # latest; alias matches
    assert R.charges_qm_share(rules, FT, "bounce") == 1.0                              # no bounce row


def test_legacy_charges_share_upgraded_to_types():
    out = R._upgrade_charges_share([{"lender": "fintree", "lender_share_pct": 30}])
    assert out == [{"lender": FT, "charge_type": t, "qm_share_pct": 70.0, "effective_from": "2026-01-01"}
                   for t in ("bounce", "penal")]


def test_validate_charges_share():
    r = copy.deepcopy(R.DEFAULTS)
    r["charges_share"] = [{"lender": "ruloans", "charge_type": "Bounce", "qm_share_pct": "50"},
                          {"lender": "", "charge_type": "penal", "qm_share_pct": 1}]
    out = R.validate(r)
    assert out["charges_share"] == [{"lender": RU, "charge_type": "bounce", "qm_share_pct": 50.0,
                                     "effective_from": "2026-01-01"}]
    for bad, msg in (({"lender": "x", "charge_type": "late", "qm_share_pct": 1}, "bounce or penal"),
                     ({"lender": "x", "charge_type": "penal", "qm_share_pct": 101}, "charges share"),
                     ({"lender": "x", "charge_type": "penal", "qm_share_pct": 1, "effective_from": "bad"}, "")):
        r["charges_share"] = [bad]
        with pytest.raises(ValueError, match=msg):
            R.validate(r)
    r["charges_share"] = [{"lender": "x", "charge_type": "penal", "qm_share_pct": 1}] * 2
    with pytest.raises(ValueError, match="duplicate"):
        R.validate(r)


def _loan(lid, lender, repay, applied=0.0):
    return {"loan_id": lid, "lender": lender, "repay_amount": repay, "charges_applied": applied}


def _pay(lid, day, cum):
    return {"loan_id": lid, "paid_at": datetime(2026, 12, day, 12), "cum": cum}


def test_charge_events_cap_at_applied_and_split_pro_rata():
    L = [_loan("a", FT, 1000, 700), _loan("b", RU, 1000), _loan("c", RU, 1000, 300)]
    rep = [_pay("a", 1, 1000), _pay("a", 2, 1350), _pay("a", 3, 2000),   # 350 then 650 over; applied 700
           _pay("b", 2, 1000), _pay("b", 3, 2000),                        # double booking, no charge applied
           _pay("c", 2, 1300)]                                            # no split in the data → penal
    split = {"a": (200.0, 500.0)}
    ev = E.charge_events(L, rep, split, "2026-12-01", "2026-12-10")
    a = [e for e in ev if e["loan_id"] == "a"]
    assert [round(e["charge"]) for e in a] == [350, 350] and [round(e["excess"]) for e in a] == [0, 300]
    assert sum(e["bounce"] for e in a) == pytest.approx(200) and sum(e["penal"] for e in a) == pytest.approx(500)
    b = [e for e in ev if e["loan_id"] == "b"]
    assert b[0]["charge"] == 0 and b[0]["excess"] == 1000
    c = [e for e in ev if e["loan_id"] == "c"][0]
    assert c["penal"] == 300 and c["bounce"] == 0
    # outside the range: nothing
    assert E.charge_events(L, rep, split, "2026-12-04", "2026-12-10") == []


def test_charges_table_applies_rules_per_type():
    rules = copy.deepcopy(R.DEFAULTS)
    ev = [{"loan_id": "a", "lender": FT, "paid_at": datetime(2026, 12, 2), "over": 700, "charge": 700,
           "bounce": 200.0, "penal": 500.0, "excess": 0.0},
          {"loan_id": "b", "lender": RU, "paid_at": datetime(2026, 12, 2), "over": 400, "charge": 236,
           "bounce": 118.0, "penal": 118.0, "excess": 164.0}]
    rows, tot = E.charges_table(ev, rules)
    ft = next(r for r in rows if r["name"] == "Fintree")
    assert ft["collected"] == 700 and ft["lender"] == 200 and ft["qm_gross"] == 500
    assert ft["bounce_qm_pct"] == 0 and ft["penal_qm_pct"] == 100
    assert ft["qm_rev"] == pytest.approx(500 / 1.18) and ft["qm_gst"] == pytest.approx(500 - 500 / 1.18)
    ru = next(r for r in rows if r["name"] == "Ruloans")
    assert ru["lender"] == 0 and ru["qm_gross"] == 236 and ru["excess"] == 164
    assert tot["collected"] == 936 and tot["lender"] == 200 and tot["qm_gross"] == 736 and tot["excess"] == 164


# ── Feature 2: lender × fresh/repeat targets ─────────────────────────────────

def _segs():
    return [{"lender": "fintree", "ctype": "fresh", "disb_count": 100, "disb_amount": 500000, "af": 800},
            {"lender": "fintree", "ctype": "repeat", "disb_count": 50, "disb_amount": 300000, "af": 200},
            {"lender": "ruloans", "ctype": "fresh", "disb_count": 50, "disb_amount": 200000, "af": 500},
            {"lender": "", "ctype": "fresh", "disb_count": 9}]


def test_validate_segments_overall_is_sum():
    r = copy.deepcopy(R.DEFAULTS)
    r["targets"] = {"2026-12": {"disb_amount": 1, "ats": 1, "af_to_disb_pct": 10, "signup_to_af_pct": 20,
                                "segments": _segs()}}
    t = R.validate(r)["targets"]["2026-12"]
    assert len(t["segments"]) == 3 and t["segments"][0]["lender"] == FT
    assert t["disb_amount"] == 1000000 and t["ats"] == pytest.approx(5000)
    assert t["af_to_disb_pct"] == pytest.approx(100 * 200 / 1500)       # every segment has AF
    assert t["signup_to_af_pct"] == 20
    plan = T.target_plan(t, 31)
    assert plan["disb_count"] == pytest.approx(200) and plan["daily_af"] * 31 == pytest.approx(1500)


def test_validate_segments_keeps_ratio_without_full_af_and_rejects_bad():
    r = copy.deepcopy(R.DEFAULTS)
    segs = _segs()[:2]
    segs[1].pop("af")
    r["targets"] = {"2026-12": {"af_to_disb_pct": 10, "signup_to_af_pct": 20, "segments": segs}}
    t = R.validate(r)["targets"]["2026-12"]
    assert t["af_to_disb_pct"] == 10 and t["disb_amount"] == 800000
    for bad, msg in (([{"lender": "x", "ctype": "new", "disb_count": 1, "disb_amount": 1}], "fresh or repeat"),
                     ([{"lender": "x", "ctype": "fresh", "disb_count": 1}], "both"),
                     ([{"lender": "x", "ctype": "fresh", "disb_count": -1, "disb_amount": 1}], "≥ 0"),
                     ([{"lender": "x", "ctype": "fresh", "disb_count": 1, "disb_amount": 1}] * 2, "duplicate")):
        r["targets"] = {"2026-12": {"af_to_disb_pct": 10, "signup_to_af_pct": 20, "segments": bad}}
        with pytest.raises(ValueError, match=msg):
            R.validate(r)


def test_segment_table_rows_and_totals(monkeypatch):
    act = {(FT, "fresh"): {"cnt": 30, "amt": 150000.0, "af": 200, "cnt_full": 25, "amt_full": 125000.0, "af_full": 180},
           (FT, "repeat"): {"cnt": 10, "amt": 60000.0, "af": 40, "cnt_full": 10, "amt_full": 60000.0, "af_full": 40},
           (None, "fresh"): {"cnt": 2, "amt": 8000.0, "af": 5, "cnt_full": 2, "amt_full": 8000.0, "af_full": 5}}
    monkeypatch.setattr(T, "_segment_actuals", lambda f, s, l, t: act)
    t = {"segments": [{"lender": FT, "ctype": "fresh", "disb_count": 100, "disb_amount": 500000, "af": 800},
                      {"lender": FT, "ctype": "repeat", "disb_count": 50, "disb_amount": 300000}]}
    rows, tot = T.segment_table({}, t, date(2026, 12, 1), date(2026, 12, 6), date(2026, 12, 6), 31, 5, 26)
    assert [(r["lender"], r["ctype"]) for r in rows] == [("Fintree", "Fresh"), ("Fintree", "Repeat"),
                                                         ("No lender", "Fresh")]
    fr = rows[0]
    assert fr["a_cnt"] == 30 and fr["ach_cnt"] == 30.0
    assert fr["pace_cnt"] == pytest.approx(round(100 * 25 / (100 / 31 * 5), 2))
    assert fr["need_cnt"] == pytest.approx(75 / 26) and fr["proj_cnt"] == pytest.approx(25 + 5 * 26)
    assert rows[1]["t_af"] is None and rows[1]["ach_af"] is None
    assert rows[2]["t_cnt"] is None and rows[2]["a_cnt"] == 2
    assert tot["t_cnt"] == 150 and tot["a_cnt"] == 42 and tot["a_amt"] == 218000
    assert tot["need_cnt"] == pytest.approx(sum(r["need_cnt"] for r in rows if r["need_cnt"] is not None))
    assert tot["proj_cnt"] == pytest.approx(sum(r["proj_cnt"] for r in rows))
    assert tot["ach_cnt"] == pytest.approx(round(100 * 42 / 150, 2))


def test_effective_target_default_carries_segments():
    rules = {"targets": {"2026-11": {"disb_amount": 1e6, "ats": 5000, "af_to_disb_pct": 10, "signup_to_af_pct": 20,
                                     "segments": [{"lender": FT, "ctype": "fresh", "disb_count": 200,
                                                   "disb_amount": 1e6}]}}}
    t, src = T.effective_target(rules, "2026-12")
    assert src == "2026-11" and t["segments"][0]["disb_count"] == 200


# ── Feature 3: in-funnel now ─────────────────────────────────────────────────

def test_window_modes():
    f = {"d0": "2026-12-01", "d1": "2026-12-11"}
    assert F.window(f) == ("2026-12-07", "2026-12-11")                       # default: 5 days incl. end
    assert F.window({**f, "win": "range"}) == ("2026-12-01", "2026-12-11")
    assert F.window({**f, "win": "all"}) == (None, "2026-12-11")


@pytest.mark.parametrize("days, label", [(0, "0–1 days"), (1, "0–1 days"), (3, "2–3 days"), (7, "4–7 days"),
                                         (15, "8–15 days"), (16, "16+ days"), (-1, "0–1 days"), (None, None)])
def test_age_bucket(days, label):
    assert F.age_bucket(days) == label


def test_mask_name():
    assert F.mask_name("Ravi  Kumar", False) == "R*** K****"
    assert F.mask_name("Ravi Kumar", True) == "Ravi Kumar"
    assert F.mask_name(None, False) == ""


def test_breakdown_and_totals():
    rows = [{"bucket": "af_not_paid", "rfd": False, "current_step": "assessment_fee_payment", "lender": None,
             "channel": "meta", "repeat_cust": False, "days_waiting": 0, "n": 10},
            {"bucket": "af_paid_pending", "rfd": True, "current_step": "disbursement", "lender": FT,
             "channel": "meta", "repeat_cust": True, "days_waiting": 9, "n": 3},
            {"bucket": "af_paid_pending", "rfd": False, "current_step": "ekyc_ckyc", "lender": FT,
             "channel": "unknown", "repeat_cust": False, "days_waiting": 2, "n": 4}]
    t = F.totals(rows)
    assert (t["af_not_paid"], t["af_paid_pending"], t["rfd"], t["repeat_b"], t["old_b"]) == (10, 7, 3, 3, 3)
    by = {x["name"]: x for x in F.breakdown(rows, lambda r: F.I.lender_name(r["lender"]))}
    assert by["Fintree"] == {"name": "Fintree", "af_not_paid": 0, "af_paid_pending": 7, "rfd": 3, "total": 7}
    assert by["No lender"]["af_not_paid"] == 10


def test_page_sql_and_shape(monkeypatch):
    seen = []

    def fake(sql, params=None, **kw):
        seen.append((sql, params))
        if "GROUP BY 1, 2, 3, 4, 5, 6, 7" in sql:
            return [{"bucket": "af_not_paid", "rfd": False, "current_step": "assessment_fee_payment",
                     "lender": None, "channel": "meta", "repeat_cust": False, "days_waiting": 1, "n": 4}]
        if "FROM core_users u" in sql:
            return [{"user_id": "u1", "phone_number": "+91 98765 43210", "name": "Asha Rao"}]
        return [{"journey_id": "j1", "_id": "j1", "user_id": "u1", "customer_id": "C1", "application_id": "A1",
                 "signup_at": datetime(2026, 12, 10, 9), "af_at": None, "current_step": "assessment_fee_payment",
                 "lender": None, "channel": "meta", "loan_id": None, "repeat_cust": False, "bucket": "af_not_paid",
                 "rfd": False, "days_waiting": 1, "ckey": "k"}]
    monkeypatch.setattr(F, "run_query", fake)
    monkeypatch.setattr(F.PG, "run_query", fake)
    out = F.page({"d0": "2026-12-05", "d1": "2026-12-11", "dim": "channel", "lf": FT})
    k = {x["label"]: x["value"] for x in out["kpis"]}
    assert k["Signed up — AF not paid"] == 4 and out["window"] == {"from": "2026-12-07", "to": "2026-12-11", "win": "5d"}
    lst = out["sections"][-1]
    assert lst["paging"]["id"] == "list"
    row = lst["rows"][0]
    assert row["phone"] == "******3210" and row["name"] == "A*** R**" and row["bucket_label"].startswith("Signed up")
    sql, params = seen[0]
    s = " ".join(sql.split())
    assert "current_step = 'assessment_fee_payment'" in s and "NOT EXISTS (SELECT 1 FROM analytics.journey_facts g" in s
    assert "NOT IN ('active', 'closed', 'overdue')" in s and "DISTINCT ON (c.bucket, c.ckey)" in s
    assert "2026-12-07" in params.values()
    # 15-Dec-2026: the lender slicer binds every spelling of the lender.
    assert any(FT in v for v in params.values() if isinstance(v, list))
