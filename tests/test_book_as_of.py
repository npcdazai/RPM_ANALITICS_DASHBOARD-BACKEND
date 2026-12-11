"""E4 / I1 (11-Dec-2026): book pages recompute balance / DPD / NPA as of the
end of the selected range (no DB)."""
from datetime import datetime, timedelta

from app.services import intel_book_common as B


def _loan(**k):
    x = {"loan_id": "L1", "disbursed_at": datetime(2026, 10, 1), "due_at": datetime(2026, 10, 31),
         "closed_at": None, "loan_status": "active", "repay_amount": 1100.0, "interest_amount": 100.0,
         "principal_amount": 1000.0, "charges_applied": 0.0, "fully_paid_at": None,
         "npa_at": datetime(2026, 10, 31) + timedelta(days=30), "bal_at_npa": 1100.0, "is_npa": True,
         "npa_payable": 1100.0, "balance": 600.0, "dpd": 40}
    x.update(k)
    return x


def test_as_of_past_recomputes(monkeypatch):
    monkeypatch.setattr(B, "now_ist", lambda: datetime(2026, 12, 11, 12))
    L = [_loan(), _loan(loan_id="L2", disbursed_at=datetime(2026, 11, 20))]
    rep = [{"loan_id": "L1", "paid_at": datetime(2026, 11, 5), "amount": 200.0, "p_int": 100.0, "p_prin": 100.0, "p_pen": 0},
           {"loan_id": "L1", "paid_at": datetime(2026, 12, 5), "amount": 300.0, "p_int": 0, "p_prin": 300.0, "p_pen": 0}]
    asof = datetime(2026, 11, 11)           # end of 10-Nov
    L2, rep2 = B.as_of(L, rep, asof)
    assert [x["loan_id"] for x in L2] == ["L1"]          # L2 not disbursed yet
    assert len(rep2) == 1
    x = L2[0]
    assert x["balance"] == 900.0 and x["dpd"] == 11 and x["is_npa"] is False and x["npa_payable"] == 0.0
    assert x["os_prin"] == 900.0 and x["os_int"] == 0.0


def test_as_of_now_is_identity(monkeypatch):
    now = datetime(2026, 12, 11, 12)
    monkeypatch.setattr(B, "now_ist", lambda: now)
    L, rep = [_loan()], []
    assert B.as_of(L, rep, now) == (L, rep)
    f = {"d0": "2026-12-01", "d1": "2026-12-11"}
    assert B.as_of_time(f) == now and B.as_of_label(f) == "as of now"
    f = {"d0": "2026-12-01", "d1": "2026-12-11", "as_of": "range_end"}
    assert B.as_of_time(f) == now and B.as_of_label(f) == "as of now"      # range ends today: same as now
    f = {"d0": "2026-11-01", "d1": "2026-11-30", "as_of": "range_end"}
    assert B.as_of_time(f) == datetime(2026, 12, 1) and B.as_of_label(f).startswith("as of 30 Nov 2026")


def test_as_of_switch_defaults_to_now(monkeypatch):
    """11-Dec-2026 user decision: default = now; as_of=range_end = end of the selected range."""
    now = datetime(2026, 12, 11, 12)
    monkeypatch.setattr(B, "now_ist", lambda: now)
    for f in ({"d0": "2026-12-01", "d1": "2026-12-10"}, {"d0": "2026-12-01", "d1": "2026-12-10", "as_of": "now"}):
        assert B.as_of_time(f) == now and B.as_of_label(f) == "as of now"
    f = {"d0": "2026-12-01", "d1": "2026-12-10", "as_of": "range_end"}
    assert B.as_of_time(f) == datetime(2026, 12, 11)
    assert B.as_of_label(f) == "as of 10 Dec 2026 (end of day)"
