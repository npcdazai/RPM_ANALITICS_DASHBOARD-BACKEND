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
        {"lender": "R", "af_mode": "direct"}, {"lender": "F", "af_mode": "via_lender"}]}}, 99.0)
    assert rows[1]["l0"] == 99.0 and rows[1]["l1"] == 83.9
    assert rows[3]["l0"] == 83.9 and rows[3]["kind"] == "total"
    # 03-Dec-2026: the fee is a parameter, not a fixed ₹99 (e.g. the ₹1 promo)
    one = af_example({"gst": {"rate_pct": 18.0, "lenders": [{"lender": "R", "af_mode": "direct"}]}}, 1.0)
    assert one[0]["l0"] == 1.0 and one[3]["l0"] == 0.85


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


# ── paged record lists on the loan-book pages ───────────────────────────────

def test_alloc_history_rows_keep_portal_order_and_page():
    from app.services import _paging as PG, intel_alloc as AL
    t = lambda d: datetime(2026, 11, d, 10)  # noqa: E731
    A = [{"id": i, "loan_number": ln, "valid_from": t(d), "valid_to": None, "alloc_type": "Self",
          "agency_name": None, "agent_name": "a", "bal_at_alloc": 100.0 * i, "resolved": i % 2 == 0,
          "tat_days": None, "uploaded_by": "ops", "batch_id": "b"}
         for i, (ln, d) in enumerate([("LN2", 3), ("LN1", 5), ("LN2", 1), ("LN3", 2), ("LN1", 9)])]
    rows = AL._history_rows(A)
    # portal: sorted by (loan_number, valid_from), shown reversed → loan desc, newest first
    assert [(r["loan"], r["from"][:10]) for r in rows] == [
        ("LN3", "2026-11-02"), ("LN2", "2026-11-03"), ("LN2", "2026-11-01"), ("LN1", "2026-11-09"), ("LN1", "2026-11-05")]
    p1 = PG.paged_rows(rows, AL.HISTORY_SPEC, PG.PageReq(page=1, page_size=10))
    assert p1["sort"] == "portal_order" and [r["_seq"] for r in p1["rows"]] == [0, 1, 2, 3, 4]
    by_bal = PG.paged_rows(rows, AL.HISTORY_SPEC, PG.PageReq(page=1, page_size=10, sort="bal", dir="desc"))
    assert [r["bal"] for r in by_bal["rows"]] == [400.0, 300.0, 200.0, 100.0, 0.0]
    hit = PG.paged_rows(rows, AL.HISTORY_SPEC, PG.PageReq(q="ln2"))
    assert hit["total"] == 2


def test_npa_detail_rows_all_accounts_newest_first():
    from app.services import _paging as PG, intel_npa as NP
    base = dict(loan_number="LN", customer_id="C", lender="FINTREE FINANCE PRIVATE LIMITED", disbursed_at=datetime(2026, 9, 1),
                due_at=datetime(2026, 10, 1), dpd=40, principal_amount=5000.0, repay_amount=5200.0, bal_at_npa=5200.0,
                npa_payable=5100.0, npa_prin=5000.0, npa_int=100.0, npa_pen=0.0, npa_recovered=0.0, rec_prin=0.0,
                rec_int=0.0, rec_pen=0.0, os_prin=5000.0, os_int=100.0, os_pen=0.0, channel="cready")
    N = [dict(base, loan_id=f"L{i}", loan_number=f"LN{i}", npa_at=datetime(2026, 11, 1 + i)) for i in range(30)]
    rep = [{"loan_id": "L29", "paid_at": datetime(2026, 11, 20), "amount": 500.0}]
    rows = NP._detail_rows(N, rep)
    assert len(rows) == 30                                     # no "latest 500" cap any more
    assert rows[0]["loan"] == "LN29" and rows[0]["payments"].startswith("20-Nov-26 ₹500")
    p2 = PG.paged_rows(rows, NP.DETAIL_SPEC, PG.PageReq(page=2, page_size=25))
    assert [r["loan"] for r in p2["rows"]] == [f"LN{i}" for i in range(4, -1, -1)] and not p2["has_next"]
