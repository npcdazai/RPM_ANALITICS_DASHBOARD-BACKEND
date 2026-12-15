"""Collections MIS (app/services/collections_mis.py) on hand-made loans and payments — no database.

Rules under test (agreed with the collections team, same as the MIS portal):
collected = min(P+I paid by the end of the IST day, EMI); closed = fully collected; fully paid = within Re 1;
partial = some money, not full; NPA = not fully paid 75 days after the due date, settlement cycle 6th -> 5th.
"""
import re
from datetime import date, datetime
from pathlib import Path

import pytest
from fastapi import HTTPException

from app.services import collections_mis as C

ROOT = Path(__file__).resolve().parents[1]


def L(loan_id, due, emi, lender="Ruloans Finance", borrower=None, created=None, status="active", closed=None):
    return {"loan_id": loan_id, "lender_name": lender, "status": status, "borrower": borrower,
            "created_at": created, "due": date.fromisoformat(due), "emi": emi,
            "closed_at": datetime.fromisoformat(closed) if closed else None}


def P(loan_id, at, amt, pfx="LO", method="upi"):
    return {"loan_id": loan_id, "paid_at": datetime.fromisoformat(at), "amt": amt, "method": method, "pfx": pfx}


LOANS = [
    # due 01-Nov: paid in full on the due date (UPI, app)
    L("a", "2026-11-01", 1000, borrower="u1", created=datetime(2026, 10, 1)),
    # due 01-Nov: 400 paid 05-Nov (eNACH), 600 still unpaid -> partial
    L("b", "2026-11-01", 1000, lender="Fintree", borrower="u2", created=datetime(2026, 10, 2)),
    # due 02-Nov: nothing paid, repeat borrower of u1
    L("c", "2026-11-02", 2000, borrower="u1", created=datetime(2026, 10, 20)),
    # due 02-Nov: closed on 10-Nov without a payment record
    L("d", "2026-11-02", 500, lender="Fintree", borrower="u3", created=datetime(2026, 10, 5),
      status="closed", closed="2026-11-10T12:00:00"),
    # due 15-Aug: NPA on 29-Oct (75 DPD); 300 paid 03-Nov
    L("e", "2026-08-15", 1000, borrower="u4", created=datetime(2026, 7, 1)),
    # ignored: zero EMI, duplicate row
    L("z", "2026-11-01", 0),
    L("a", "2026-11-01", 999),
]
PAYS = [
    P("a", "2026-11-01T10:00:00", 1000),
    P("b", "2026-11-05T09:00:00", 400, pfx="PR", method=""),
    P("e", "2026-11-03T18:30:00", 300, pfx="EC", method="easycollect"),
    P("x", "2026-11-03T18:30:00", 300),                       # unknown loan: dropped
    P("a", "2026-11-20T10:00:00", 50),                        # overpayment: capped at the EMI
]
PRESENT = [
    {"loan_id": "b", "pstatus": "failure", "presented_at": datetime(2026, 11, 1, 8), "bank_status": "Insufficient funds"},
    {"loan_id": "a", "pstatus": "success", "presented_at": datetime(2026, 11, 1, 8), "bank_status": None},
]


@pytest.fixture(autouse=True)
def base_data(monkeypatch):
    loans, present, n = C.build(LOANS, PAYS, PRESENT)
    monkeypatch.setitem(C._state, "loans", loans)
    monkeypatch.setitem(C._state, "dues", [x.due for x in loans])
    monkeypatch.setitem(C._state, "present", present)
    monkeypatch.setitem(C._state, "built_at", C.now_ist())
    monkeypatch.setitem(C._state, "n_pays", n)
    return loans


def test_build_drops_bad_rows_and_marks_repeat(base_data):
    keys = [x.key for x in base_data]
    assert sorted(keys) == ["a", "b", "c", "d", "e"]
    by = {x.key: x for x in base_data}
    assert by["a"].emi == 1000                       # first duplicate row kept
    assert by["c"].client == "repeat" and by["a"].client == "fresh"
    assert by["b"].lender == "fintree" and by["a"].lender == "ruloans"
    assert C._state["n_pays"] == 4


def test_collected_rules():
    by = {x.key: x for x in C._state["loans"]}
    end = C._end("2026-11-30")
    assert by["a"].collected(end) == 1000            # 1050 paid, capped at EMI
    assert by["b"].collected(end) == 400
    assert by["d"].collected(C._end("2026-11-09")) == 0
    assert by["d"].collected(C._end("2026-11-10")) == 500   # closed counts as collected
    assert by["b"].collected(C._end("2026-11-04")) == 0      # end of 04-Nov excludes 05-Nov payment


def test_rows_by_day_and_month():
    r = C.rows("day", "2026-11-01", "2026-11-30", "2026-11-30")
    assert [x["key"] for x in r] == ["2026-11-01", "2026-11-02"]
    d1 = r[0]
    assert (d1["count"], d1["amt"], d1["fullPaid"], d1["partial"], d1["partialAmt"], d1["paidAmt"],
            d1["recvCount"], d1["recvAmt"]) == (2, 2000, 1, 1, 400, 1400, 1, 600)
    m = C.rows("month", "2026-08-01", "2026-11-30", "2026-11-30")
    assert [x["key"] for x in m] == ["2026-08-01", "2026-11-01"]
    assert m[1]["amt"] == 4500 and m[1]["paidAmt"] == 1900
    # client filter
    assert C.rows("month", "2026-11-01", "2026-11-30", "2026-11-30", client="repeat")[0]["amt"] == 2000
    # as of an earlier date: only dues up to the as-of date
    assert [x["key"] for x in C.rows("day", "2026-11-01", "2026-11-30", "2026-11-01")] == ["2026-11-01"]


def test_split_and_due_window():
    s = C.split("lender", "2026-11-01", "2026-11-30", "2026-11-30")
    assert [(x["key"], x["amt"], x["paidAmt"]) for x in s] == [("Ruloans", 3000, 1000), ("Fintree", 1500, 900)]
    assert C.split("entity", "2026-11-01", "2026-11-30", "2026-11-30")[0]["key"] == "QuickMoney"
    w = C.due_window("2026-11-01", "2026-11-30", "2026-10-31")
    assert (w["count"], w["amt"], w["prepaidAmt"], w["toCollect"]) == (4, 4500, 0, 4500)


def test_progress_month_and_day():
    p = C.progress("day", "2026-11-01", "2026-11-03", "2026-11-03")
    assert p["keys"] == ["2026-11-01", "2026-11-02", "2026-11-03"]
    # 01-Nov dues 2000: unpaid 1000 at end of 01-Nov; 02-Nov dues 2500 unpaid all
    assert p["cells"][0] == [50.0, 50.0, 50.0]
    assert p["cells"][1] == [None, 100.0, 100.0]
    assert p["cells"][2] == [None, None, None]
    m = C.progress("month", "2026-11-01", "2026-11-30", "2026-11-30", align="age")
    assert m["cells"] == [[round(100 * 2600 / 4500, 4)]]


def test_dpd_bands_and_recovery():
    d = C.dpd("2026-11-30")
    now = {x["key"]: x for x in d["now"]}
    assert now["16–30 DPD"]["count"] == 2            # b (29 DPD) and c (28 DPD)
    assert now["75+ DPD (NPA)"]["recvAmt"] == 700    # e: 1000 - 300
    rec = {x["key"]: x for x in d["rec"]}
    assert rec["75+ DPD (NPA)"]["n0"] == 1 and rec["75+ DPD (NPA)"]["u0"] == 1000 and rec["75+ DPD (NPA)"]["uNow"] == 700


def test_npa_settlement():
    r = C.npa("2026-11-01", "2026-11-30")
    # e crosses 75 DPD on 29-Oct: cycle 06-Oct..05-Nov -> payable as of 05-Nov = 1000 - 300
    assert r["ruloans"]["paidThisMonth"] == 700
    assert r["ruloans"]["recovery"] == 300           # paid 03-Nov, after NPA
    assert r["fintree"]["p1"] == {"emi": 0.0, "coll": 0.0}
    nxt = C.npa("2026-12-01", "2026-12-14")
    # b and c cross 75 DPD on 15/16-Jan -> cycle 06-Jan..05-Feb = p2 of December
    assert nxt["ruloans"]["p2"] == {"emi": 2000.0, "coll": 0.0}
    assert nxt["fintree"]["p2"] == {"emi": 1000.0, "coll": 400.0}


def test_payments_timing_mode_method():
    r = C.payments("month", "2026-08-01", "2026-11-30", "2026-11-30")
    nov = next(x for x in r["rows"] if x["key"] == "2026-11-01")
    assert nov["paidAmt"] == 1900
    assert nov["timing"]["On due date"] == 1000
    assert nov["timing"]["1–7 days late"] == 400
    assert nov["timing"][C.CLOSED_NO_PAY] == 500
    assert nov["mode"] == {"App / web payment": 1000, "Auto-debit (eNACH)": 400, C.CLOSED_NO_PAY: 500,
                           "Payment link": 0.0}
    assert nov["method"]["eNACH"] == 400 and nov["method"]["UPI"] == 1000
    aug = next(x for x in r["rows"] if x["key"] == "2026-08-01")
    assert aug["timing"]["61–90 days late"] == 300


def test_autodebit():
    r = C.autodebit("day", "2026-11-01", "2026-11-30", "2026-11-30")
    d1 = r["rows"][0]["qm"]
    assert (d1["due"], d1["presented"], d1["presentedOk"], d1["failed"], d1["success"], d1["successAmt"]) == \
        (2, 2, 1, 1, 1, 400)
    assert r["reasons"] == [{"reason": "Insufficient funds", "count": 1}]


def test_router_validation():
    from app.routers import collections_mis as R
    with pytest.raises(HTTPException) as e:
        R.rows(kind="week", date_from="2026-11-01", to="2026-11-30", asof="2026-11-30")
    assert e.value.status_code == 400
    with pytest.raises(HTTPException):
        R.rows(kind="day", date_from="bad", to="2026-11-30", asof="2026-11-30")
    with pytest.raises(HTTPException):
        R.split(by="lender", date_from="2026-11-01", to="2026-11-30", asof="2026-11-30", lender="emkay")
    with pytest.raises(HTTPException):
        R.progress(mode="day", date_from="2026-01-01", to="2026-11-30", asof="2026-11-30")
    assert R.rows(kind="day", date_from="2026-11-01", to="2026-11-30", asof="2026-11-30", lender="all",
                  exact=0, client="all", through=None)[0]["key"] == "2026-11-01"


def test_permission_keys_exist_in_migrations():
    sql = "".join(p.read_text(encoding="utf-8") for p in (ROOT / "migrations").glob("0*.sql")
                  if not p.name.endswith(".rollback.sql"))
    known = set(re.findall(r"\('(dash\.[a-z_.]+)'", sql))
    src = (ROOT / "app" / "routers" / "collections_mis.py").read_text(encoding="utf-8")
    src += (ROOT / "app" / "main.py").read_text(encoding="utf-8")
    used = set(re.findall(r"[\"'](dash\.collections_mis[a-z_.]*)[\"']", src))
    assert used == {"dash.collections_mis", "dash.collections_mis.edit"}
    assert used <= known
    from app.auth.modules import module_for_permission
    assert module_for_permission("dash.collections_mis") == "collections"
