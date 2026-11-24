"""Unit tests for the loan-book intel pages (no database).

* The waterfall split (interest → principal → penal) as computed by
  analytics.loan_payments, reproduced here in Python from the exact formulas in
  app/services/_sql/loan_book.py, on four fixtures: partial payment,
  overpayment, penal charges, and an eNACH + manual mix.
* Pure helpers: ageing buckets, charges detection, targets plan, the GST
  revenue split, allocation upload rules.
"""
from datetime import datetime

import pytest


def waterfall(payments, interest, principal):
    """Mirror of LOAN_BOOK_REFRESH_SQL's split (and ops.py:92-100)."""
    out, cum = [], 0.0
    I, P = interest, principal
    for amt in payments:
        before, cum = cum, cum + amt
        out.append((max(min(cum, I) - max(before, 0), 0),
                    max(min(cum, I + P) - max(before, I), 0),
                    max(cum - max(before, I + P), 0)))
    return out


def test_waterfall_partial_payment():
    s = waterfall([500], interest=600, principal=5000)
    assert s == [(500, 0, 0)]


def test_waterfall_interest_then_principal():
    s = waterfall([500, 3000], interest=600, principal=5000)
    assert s == [(500, 0, 0), (100, 2900, 0)]
    assert sum(sum(x) for x in s) == 3500


def test_waterfall_overpayment_goes_to_penal():
    s = waterfall([5600, 250], interest=600, principal=5000)
    assert s == [(600, 5000, 0), (0, 0, 250)]


def test_waterfall_single_payment_crossing_all_parts():
    s = waterfall([6000], interest=600, principal=5000)
    assert s == [(600, 5000, 400)]


def test_waterfall_enach_and_manual_mix_sums_to_amount():
    pays = [1000, 2500, 4000]          # e.g. NACH, Manual, NACH
    s = waterfall(pays, interest=600, principal=5000)
    for amt, parts in zip(pays, s):
        assert sum(parts) == pytest.approx(amt)
    assert sum(p[0] for p in s) == 600 and sum(p[1] for p in s) == 5000


def test_parse_buckets():
    from app.services.intel_collections import parse_buckets
    assert parse_buckets("30, 7,15,7") == [7, 15, 30]
    assert parse_buckets("") == [7, 15, 30, 60, 90]
    assert parse_buckets("x,1") == [7, 15, 30, 60, 90]
    assert parse_buckets("0,-3") == [7, 15, 30, 60, 90]


def test_target_plan_matches_sheet():
    from app.services.intel_book_common import monthly_from_rules, target_plan
    t = {"disb_amount": 600000, "ats": 10000, "af_to_disb_pct": 25.0, "signup_to_af_pct": 30.0}
    p = target_plan(t, 30)
    assert p["disb_count"] == 60 and p["daily_disb"] == 2
    assert p["daily_af"] == 8 and p["daily_signups"] == pytest.approx(26.6667, rel=1e-4)
    m = monthly_from_rules({"targets": {"2026-11": {**t, "coll_amount": 1000}}}, "2026-11")
    assert m["coll_amount"] == 1000 and m["disb_count"] == 60
    assert monthly_from_rules({"targets": {}}, "2026-11") == {}


def test_gst_revenue_split(monkeypatch):
    from app.services import intel_economics as E
    monkeypatch.setattr(E, "_period_lender_sets", lambda f: [
        {"lender": "RULOANS FINANCIAL SERVICES P LTD", "af_n": 10, "af_customer": 990.0, "loans": 2, "loan_amt": 10000.0},
        {"lender": "FINTREE FINANCE PRIVATE LIMITED", "af_n": 1, "af_customer": 99.0, "loans": 0, "loan_amt": 0.0},
        {"lender": None, "af_n": 3, "af_customer": 297.0, "loans": 0, "loan_amt": 0.0}])
    rules = {"gst": {"rate_pct": 18.0, "interest_classification": "TAXABLE_SERVICE", "lenders": [
        {"lender": "RULOANS FINANCIAL SERVICES P LTD", "af_mode": "direct", "pf_share_pct": 12.5, "interest_share_pct": 1.0},
        {"lender": "FINTREE FINANCE PRIVATE LIMITED", "af_mode": "via_lender", "pf_share_pct": 11.5, "interest_share_pct": 1.17}]}}
    T, rows, taxable, rate = E.gst_revenue({"basis": "cohort"}, rules)
    assert [r["lender"] for r in rows] == ["FINTREE FINANCE PRIVATE LIMITED", "RULOANS FINANCIAL SERVICES P LTD", "(no lender)"]
    fin = rows[0]
    assert fin["af_gross"] == pytest.approx(99 / 1.18)            # via lender: remitted ex-GST
    rul = rows[1]
    assert rul["pf_gross"] == pytest.approx(1250) and rul["int_gross"] == pytest.approx(100)
    assert rul["net_rev"] == pytest.approx((990 + 1250 + 100) / 1.18)
    assert T["af_n"] == 14 and T["loans"] == 2 and T["ats"] == 5000
    assert taxable and rate == 18.0


def test_af_example():
    from app.services.intel_economics import af_example
    rows = af_example({"gst": {"rate_pct": 18.0, "lenders": [
        {"lender": "R", "af_mode": "direct"}, {"lender": "F", "af_mode": "via_lender"}]}})
    assert rows[1]["l0"] == 99.0 and rows[1]["l1"] == 83.9
    assert rows[3]["l0"] == 83.9 and rows[3]["kind"] == "total"


def test_alloc_upload_rules(monkeypatch):
    from app.repositories import intel_alloc as A
    monkeypatch.setattr(A, "allocations", lambda active_only=False: [
        {"id": 7, "loan_number": "LN1", "alloc_type": "Self", "agency_name": None, "agent_name": "Priya"},
        {"id": 8, "loan_number": "LN2", "alloc_type": "Self", "agency_name": None, "agent_name": None}])
    captured = {}

    class Cur:
        def __init__(self):
            self.calls = []

        def execute(self, sql, params=None):
            self.calls.append((sql, params))

    def fake_tx(fn):
        cur = Cur()
        fn(cur)
        captured["calls"] = cur.calls

    inserted = []
    monkeypatch.setattr(A, "run_write_tx", fake_tx)
    monkeypatch.setattr(A, "execute_values", lambda cur, sql, rows: inserted.extend(rows))
    csv = ("loan_number,allocation_type,agency_name,agent_name,allocation_date\n"
           "LN1,Self,,Priya,2026-11-01\n"         # unchanged
           "LN2,Agency,ABC,,2026-11-02\n"         # changed: closes id 8, inserts
           "LN3,inhouse,,Asha,2026-11-03\n"       # new (Inhouse -> Self)
           "LN4,Agency,,,2026-11-03\n"            # error: agency required
           "LN9,Self,,,2026-11-03\n"              # error: not disbursed
           "LN1,Unassign,,,2026-11-05\n").encode()
    res = A.upload(csv, {"LN1", "LN2", "LN3", "LN4"}, who="t")
    assert (res["unchanged"], res["changed"], res["new"], res["unassigned"]) == (1, 1, 1, 1)
    assert len(res["errors"]) == 2
    assert [r[1] for r in inserted] == ["Agency", "Self"]
    closes = [p for s, p in captured["calls"] if s.startswith("UPDATE")]
    assert closes == [(datetime(2026, 11, 2), 8), (datetime(2026, 11, 5), 7)]


def test_alloc_upload_missing_column():
    from app.repositories import intel_alloc as A
    with pytest.raises(ValueError):
        A.upload(b"loan_number,agent_name\nLN1,x\n", set())
