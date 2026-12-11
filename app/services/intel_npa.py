"""NPA — Mis_portal_manish/intel/ops.py:395-487 (page_npa) + ops_needs (metrics.py:1750-1754).

"Which accounts turned NPA, what do we owe lenders, and what was recovered?"
Page params: npa_days, grain (daily | monthly | yearly), limit (detail rows).
"""
from __future__ import annotations

from datetime import timedelta

from app.services import _intel_rules as R
from app.services import _paging as PG
from app.services._sql import intel as I
from app.services import intel_book_common as B

_r, col, kpi, table = I.r, I.col, I.kpi, I.table

_KEYF = {"daily": "%Y-%m-%d", "monthly": "%Y-%m", "yearly": "%Y"}


# ── NPA accounts detail (server-side paged) ─────────────────────────────────
# Every row is computed from the loan-book ledger (DPD, NPA date, recovery
# split) in Python — the portal's logic — so the list is paged server-side
# from the computed, cached list (app/services/_paging.paged_rows), not in SQL.
# The portal capped it at `limit` (default 500); paging shows every account.

DETAIL_ID = "npa_accounts"
DETAIL_COLS = [col("loan", "Loan", "text"), col("customer", "Customer", "text"), col("lender", "Lender", "text"),
               col("channel", "Channel", "text"), col("disbursed", "Disbursed", "text"), col("due", "EMI date", "text"),
               col("npa_on", "NPA on", "text"), col("dpd", "DPD"), col("loan_amt", "Loan ₹", "inr"),
               col("repay", "Repayment due ₹", "inr"), col("paid_before", "Paid before NPA ₹", "inr"),
               col("payable", "Payable to lender ₹", "inr"), col("npa_prin", "…principal", "inr"),
               col("npa_int", "…interest", "inr"), col("npa_pen", "Penal due", "inr"),
               col("recovered", "Recovered ₹", "inr"), col("rec_prin", "Rec. principal", "inr"),
               col("rec_int", "Rec. interest", "inr"), col("rec_pen", "Rec. penal", "inr"),
               col("os_prin", "O/s principal", "inr"), col("os_int", "O/s interest", "inr"),
               col("os_pen", "O/s penal", "inr"), col("net", "Net loss ₹", "inr"),
               col("payments", "Repayment history", "text")]
_NUM = ("dpd", "loan_amt", "repay", "paid_before", "payable", "npa_prin", "npa_int", "npa_pen", "recovered",
        "rec_prin", "rec_int", "rec_pen", "os_prin", "os_int", "os_pen", "net")
DETAIL_SPEC = PG.TableSpec(
    sortable={**{k: k for k in ("npa_on", "disbursed", "due", "loan", "customer", "lender", "channel")},
              **{k: k for k in _NUM}},
    default_sort="npa_on", default_dir="desc", tiebreak="_seq ASC",
    search=("loan", "customer", "lender", "channel"))


def _detail_rows(N: list[dict], rep: list[dict]) -> list[dict]:
    """Every NPA account, newest NPA first (portal order), cleaned (JSON-safe).
    `_seq` = position in that order (stable tiebreak / row id)."""
    det = sorted(N, key=lambda x: x["npa_at"], reverse=True)
    det_ids = {x["loan_id"] for x in det}
    pays: dict = {}
    for p in rep:
        if p["loan_id"] in det_ids:
            pays.setdefault(p["loan_id"], []).append(f"{p['paid_at']:%d-%b-%y} ₹{p['amount']:,.0f}")
    rows = [{"_id": x["loan_id"], "_seq": i, "loan": x["loan_number"], "customer": x["customer_id"],
             "lender": I.lender_name(x["lender"]),
             "disbursed": x["disbursed_at"], "due": x["due_at"], "npa_on": x["npa_at"], "dpd": x["dpd"],
             "loan_amt": x["principal_amount"], "repay": x["repay_amount"],
             "paid_before": x["repay_amount"] - x["bal_at_npa"], "payable": x["npa_payable"],
             "npa_prin": x["npa_prin"], "npa_int": x["npa_int"], "npa_pen": x["npa_pen"],
             "recovered": x["npa_recovered"], "rec_prin": x["rec_prin"], "rec_int": x["rec_int"],
             "rec_pen": x["rec_pen"], "os_prin": x["os_prin"], "os_int": x["os_int"], "os_pen": x["os_pen"],
             "net": x["npa_payable"] - x["npa_recovered"],
             "payments": "; ".join(pays[x["loan_id"]]) if x["loan_id"] in pays else "—", "channel": x["channel"]}
            for i, x in enumerate(det)]
    return I.clean(rows)


def detail_page(f: dict, req: PG.PageReq) -> dict:
    from app.services import intel_tables

    def build():
        rules = R.current()
        L = B.loans(f, B.npa_days_of(f, rules))
        N = [x for x in L if x["is_npa"]]
        return _detail_rows(N, B.payments([x["loan_id"] for x in N]))
    return PG.paged_rows(intel_tables.cached_rows("npa", DETAIL_ID, f, build), DETAIL_SPEC, req)


def needs(kpis) -> list[dict]:
    n = []
    if not kpis or not kpis[0]["value"]:
        n.append(I.need("Accounts past the NPA threshold", "no loan is old enough yet", "nothing to do — fills in automatically"))
    n.append(I.need("Lender settlement / claim file", "'payable to lender' is our calculation (principal + interest due)",
                    "share the lender's NPA claim / FLDG statement to reconcile"))
    return n


def page(f: dict) -> dict:
    rules = R.current()
    npa_days = B.npa_days_of(f, rules)
    L = B.loans(f, npa_days)
    rep = B.payments([x["loan_id"] for x in L])
    # I1/E4 (11-Dec-2026): the book as of the end of the selected range; the period table shows the range only
    now = B.as_of_time(f)
    L, rep = B.as_of(L, rep, now)
    asof = B.as_of_label(f)
    grain = f.get("grain") or "daily"
    fmt = _KEYF[grain if grain in _KEYF else "daily"]
    N = [x for x in L if x["is_npa"]]
    npa_at = {x["loan_id"]: x["npa_at"] for x in N}
    rec = [p for p in rep if p["loan_id"] in npa_at and p["paid_at"] >= npa_at[p["loan_id"]]]
    for x in N:
        x["k_npa"] = x["npa_at"].strftime(fmt)
    for p in rec:
        p["k"] = p["paid_at"].strftime(fmt)
    keys = sorted({x["k_npa"] for x in N} | {p["k"] for p in rec})
    rows, stock_n, stock_amt = [], 0.0, 0.0
    for k in keys:
        g = [x for x in N if x["k_npa"] == k]
        rr = [p for p in rec if p["k"] == k]
        stock_n += len(g)
        stock_amt += B.ssum(g, "npa_payable")
        rows.append({"period": k, "new_npa": len(g), "payable": B.ssum(g, "npa_payable"),
                     "npa_prin": B.ssum(g, "npa_prin"), "npa_int": B.ssum(g, "npa_int"), "npa_pen": B.ssum(g, "npa_pen"),
                     "recovered_n": len({p["loan_id"] for p in rr}), "recovered": B.ssum(rr, "amount"),
                     "rec_prin": B.ssum(rr, "p_prin"), "rec_int": B.ssum(rr, "p_int"), "rec_pen": B.ssum(rr, "p_pen"),
                     "stock_n": stock_n, "stock_payable": stock_amt})
    kl = len(fmt.replace("%Y", "yyyy").replace("%m", "mm").replace("%d", "dd"))   # ISO key length 10 / 7 / 4
    rows = [r_ for r_ in rows if f["d0"][:kl] <= r_["period"] <= f["d1"][:kl]][::-1]
    new_in = [x for x in N if B.in_range(x["npa_at"], f["d0"], f["d1"])]
    by_l = []
    lenders = sorted({x["lender"] for x in N if x["lender"] is not None})
    for ln, g in [(ln, [x for x in N if x["lender"] == ln]) for ln in lenders] + [("Overall", N)]:
        disb = L if ln == "Overall" else [x for x in L if x["lender"] == ln]
        by_l.append({"name": ln if ln == "Overall" else I.lender_name(ln), "npa": len(g), "npa_pct": _r(len(g), len(disb)),
                     "payable": B.ssum(g, "npa_payable"), "recovered": B.ssum(g, "npa_recovered"),
                     "rec_prin": B.ssum(g, "rec_prin"), "rec_int": B.ssum(g, "rec_int"), "rec_pen": B.ssum(g, "rec_pen"),
                     "os_prin": B.ssum(g, "os_prin"), "os_int": B.ssum(g, "os_int"), "os_pen": B.ssum(g, "os_pen"),
                     "os_total": B.ssum(g, "os_prin") + B.ssum(g, "os_int") + B.ssum(g, "os_pen"),
                     "net_loss": B.ssum(g, "npa_payable") - B.ssum(g, "npa_recovered"),
                     "book": B.ssum(disb, "principal_amount"),
                     "npa_book_pct": _r(B.ssum(g, "principal_amount"), B.ssum(disb, "principal_amount"))})
    soon = [x for x in L if x["balance"] > 0.5 and x["npa_at"] > now and x["due_at"] < now]
    detail_all = _detail_rows(N, rep)
    first = PG.paged_rows(detail_all, DETAIL_SPEC, PG.PageReq())
    first_due = min((x["due_at"] for x in L), default=None)
    kpis = [kpi(f"NPA accounts ({npa_days}+ days past due)", len(N),
                note=f"{_r(len(N), len(L)) or 0:.2f}% of {len(L):,} disbursed loans · {asof}", group="NPA"),
            kpi("Payable to lenders (principal + interest due)", B.ssum(N, "npa_payable"), "inr",
                "default amount QuickMoney pays"),
            kpi("Recovered after NPA", B.ssum(N, "npa_recovered"), "inr",
                f"principal {I.inr(B.ssum(N, 'rec_prin'))} · interest {I.inr(B.ssum(N, 'rec_int'))} · "
                f"penal {I.inr(B.ssum(N, 'rec_pen'))} · {sum(1 for x in N if x['npa_recovered'] > 0)} accounts"),
            kpi("Net NPA loss", B.ssum(N, "npa_payable") - B.ssum(N, "npa_recovered"), "inr", "payable − recovered"),
            kpi("NPA outstanding — principal", B.ssum(N, "os_prin"), "inr", "still unpaid by the customer",
                group="NPA outstanding " + ("now" if asof == "as of now" else asof)),
            kpi("NPA outstanding — interest", B.ssum(N, "os_int"), "inr"),
            kpi("NPA outstanding — penal charges", B.ssum(N, "os_pen"), "inr", "charges applied − charges paid"),
            kpi("NPA outstanding — total", B.ssum(N, "os_prin") + B.ssum(N, "os_int") + B.ssum(N, "os_pen"), "inr"),
            kpi("Turning NPA soon", len(soon),
                note=f"overdue now, cross {npa_days} DPD later · ₹{B.ssum(soon, 'balance')/1e5:,.2f} L", group="Pipeline"),
            kpi("…within 7 days", sum(1 for x in soon if x["npa_at"] <= now + timedelta(days=7))),
            kpi("…within 30 days", sum(1 for x in soon if x["npa_at"] <= now + timedelta(days=30))),
            kpi("New NPA in period", len(new_in),
                note=f"{f['d0']} to {f['d1']} · ₹{B.ssum(new_in, 'npa_payable')/1e5:,.2f} L payable"),
            kpi("Earliest possible NPA date",
                (first_due + timedelta(days=npa_days)).strftime("%d %b %Y") if first_due else None, "text",
                "first EMI date + NPA days")]
    sections = [
        table(f"NPA {grain} — new NPA, amount payable to lender, recovery ({f['d0']} to {f['d1']})",
              [col("period", {"daily": "Date", "monthly": "Month", "yearly": "Year"}.get(grain, "Period"), "text"),
               col("new_npa", "New NPA accounts"), col("payable", "Payable to lender ₹", "inr"),
               col("npa_prin", "…principal ₹", "inr"), col("npa_int", "…interest ₹", "inr"),
               col("npa_pen", "Penal due ₹", "inr"), col("recovered_n", "Accounts with recovery"),
               col("recovered", "Recovered ₹", "inr"), col("rec_prin", "Recovered principal ₹", "inr"),
               col("rec_int", "Recovered interest ₹", "inr"), col("rec_pen", "Recovered penal ₹", "inr"),
               col("stock_n", "NPA accounts (cumulative)"), col("stock_payable", "Payable (cumulative) ₹", "inr")],
              rows, empty=f"No NPA yet: no loan is {npa_days}+ days past its due date (first EMI dates are mid-October).",
              note=f"An account becomes NPA when it is still not fully paid {npa_days} days after its EMI date (change "
                   "the days above). Payable to lender = principal + interest still due on that day (your rule) — the "
                   "default QuickMoney pays. Recovered = repayments received from the customer after the NPA date. Every "
                   "payment is split interest first, then principal, then penal charges (same order as the Loan MIS); "
                   "outstanding = each part still unpaid."),
        table("NPA by lender",
              [col("name", "Lender", "text"), col("npa", "NPA accounts"), col("npa_pct", "% of loans", "pct"),
               col("payable", "Payable ₹", "inr"), col("recovered", "Recovered ₹", "inr"),
               col("rec_prin", "Rec. principal ₹", "inr"), col("rec_int", "Rec. interest ₹", "inr"),
               col("rec_pen", "Rec. penal ₹", "inr"), col("os_prin", "O/s principal ₹", "inr"),
               col("os_int", "O/s interest ₹", "inr"), col("os_pen", "O/s penal ₹", "inr"),
               col("os_total", "O/s total ₹", "inr"), col("net_loss", "Net loss ₹", "inr"),
               col("npa_book_pct", "NPA % of disbursed ₹", "pct")], by_l),
        I.paged_table("NPA accounts — detail with repayments", DETAIL_COLS, first, DETAIL_ID, DETAIL_SPEC,
                      empty="No NPA accounts yet.",
                      note="All NPA accounts, newest NPA date first — page or scroll."),
    ]
    return {"npa_days": npa_days, "grain": grain, "kpis": kpis, "sections": sections, "needs": needs(kpis)}
