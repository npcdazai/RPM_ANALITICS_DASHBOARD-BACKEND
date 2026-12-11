"""Servicing & collections — Mis_portal_manish/intel/ops.py:153-290 (page_collections)
+ collection_target_sections (ops.py:358-394) + ops_needs (metrics.py:1743-1749).

"What is due, collected and overdue — and how did customers repay?"
Page params: buckets (ageing upper limits), npa_days, month (collection target).
"""
from __future__ import annotations

from datetime import datetime, timedelta

from app.services import _intel_rules as R
from app.services._sql import intel as I
from app.services import intel_book_common as B

_r, col, kpi, table, clean = I.r, I.col, I.kpi, I.table, I.clean
_FINTREE = "FINTREE FINANCE PRIVATE LIMITED"
_RULOANS = "RULOANS FINANCIAL SERVICES P LTD"


def parse_buckets(s) -> list[int]:
    """ops.py:144-150."""
    try:
        edges = sorted({int(x) for x in str(s or "").replace(" ", "").split(",") if x != ""})
        edges = [e for e in edges if e > 0]
    except ValueError:
        edges = []
    return edges or [7, 15, 30, 60, 90]


def _groupby(rows, key, dropna=True):
    out: dict = {}
    for r in rows:
        k = r.get(key)
        if k is None and dropna:
            continue
        out.setdefault(k, []).append(r)
    return dict(sorted(out.items(), key=lambda kv: kv[0]))


def collection_target_sections(rules, f, L, rep, now) -> list[dict]:
    month = (f.get("month") or now.strftime("%Y-%m"))[:7]
    m0 = datetime.fromisoformat(month + "-01")
    monthly = B.monthly_from_rules(rules, month)
    DT = B.daily_targets(month, monthly)
    if not any(v["coll_amount"] for v in DT.values()):
        return [table(f"Collection target — {m0.strftime('%B %Y')}", [col("x", "", "text")], [],
                      empty="No collection target yet: enter a monthly collection ₹ above (split equally per day) "
                            "or upload day-wise targets.")]
    today = B.day0(now)
    due_by_day: dict = {}
    for x in L:
        if x["due_at"] is not None and x.get("repay_amount") is not None:
            due_by_day[B.day0(x["due_at"])] = due_by_day.get(B.day0(x["due_at"]), 0.0) + x["repay_amount"]
    paid_by_day: dict = {}
    for p in rep:
        paid_by_day[B.day0(p["paid_at"])] = paid_by_day.get(B.day0(p["paid_at"]), 0.0) + p["amount"]
    rows, cum_t, cum_a = [], 0.0, 0.0
    for dd, v in DT.items():
        cum_t += v["coll_amount"]
        r = {"date": dd.strftime("%a %d %b"), "t": v["coll_amount"], "t_cum": cum_t,
             "src": "uploaded" if v["_uploaded"] else "monthly ÷ days"}
        r["due"] = float(due_by_day.get(dd, 0.0))
        if dd <= today:
            a = float(paid_by_day.get(dd, 0.0))
            cum_a += a
            r.update({"actual": a, "ach": _r(a, v["coll_amount"]), "cum_actual": cum_a, "cum_ach": _r(cum_a, cum_t),
                      "status": "running" if dd == today else ("met" if a >= v["coll_amount"] else "short")})
        else:
            r["status"] = "upcoming"
        rows.append(r)
    tot_t = sum(v["coll_amount"] for v in DT.values())
    done_t = sum(r["t"] for r in rows if r["status"] != "upcoming")
    return [table(f"Collection target vs actual — {m0.strftime('%B %Y')}: ₹{cum_a/1e5:,.2f} L collected of "
                  f"₹{tot_t/1e5:,.2f} L ({_r(cum_a, tot_t) or 0:.1f}%), {_r(cum_a, done_t) or 0:.0f}% of pace to date",
                  [col("date", "Day", "text"), col("status", "Status", "status"), col("due", "EMI due that day ₹", "inr"),
                   col("actual", "Collected ₹", "inr"), col("t", "Target ₹", "inr"), col("ach", "Ach %", "pct"),
                   col("cum_actual", "Cumulative ₹", "inr"), col("t_cum", "Cumulative target ₹", "inr"),
                   col("cum_ach", "Cum. ach %", "pct"), col("src", "Target source", "text")], rows, ach=True,
                  note="Collected = repayments received that day (all lenders, payment date). Target per day = your "
                       "uploaded day-wise file where present, otherwise the monthly collection target split equally.")]


def needs(rules, n_overdue: int = 0) -> list[dict]:
    n = []
    if not n_overdue:   # 01-Dec-2026: only while no loan is past its due date
        n.append(I.need("Overdue data", "DPD buckets, NPA and agency work start once EMIs pass their due date (first EMIs mid-October)",
                        "nothing to do — fills in automatically"))
    if not any((t or {}).get("coll_amount") for t in (rules.get("targets") or {}).values()):
        n.append(I.need("Collection target", "collection target vs actual is empty",
                        "enter a monthly Collection ₹ above or upload day-wise targets"))
    n.append(I.need("NACH presentment results",
                    "almost every repayment shows as Manual: of 1,084 'successful' NACH presentments only 19 collected money "
                    "(lending_mandates.collected_amount is 0 for the rest)",
                    "if NACH debits are recorded elsewhere (lender file / Easebuzz), share that source"))
    return n


def page(f: dict) -> dict:
    rules = R.current()
    npa_days = B.npa_days_of(f, rules)
    L = B.loans(f, npa_days)
    rep = B.payments([x["loan_id"] for x in L])
    # E4 (11-Dec-2026): "now" = end of the selected range, so an older range shows the book as it stood then
    now = B.as_of_time(f)
    L, rep = B.as_of(L, rep, now)
    asof = B.as_of_label(f)
    edges = parse_buckets(f.get("buckets") or rules.get("ageing_buckets"))
    labels, lo = [], 1
    for e in edges:
        labels.append((lo, e, f"{lo}–{e} DPD"))
        lo = e + 1
    labels.append((lo, 10 ** 6, f"{lo}+ DPD"))

    def bucket(x):
        if x["balance"] <= 0.5:
            return "Paid"
        if x["due_at"] >= now:
            return "Not yet due"
        if x["dpd"] == 0:
            return "Due today"
        for a, b, lab in labels:
            if a <= x["dpd"] <= b:
                return lab
        return labels[-1][2]

    order = ["Paid", "Not yet due", "Due today"] + [x[2] for x in labels]
    for x in L:
        x["bucket"] = bucket(x)
    tot_os = B.ssum(L, "balance") or 1
    bk = []
    for b in order:
        g = [x for x in L if x["bucket"] == b]
        tip = None
        if g:
            items = []
            grp: dict = {}
            for x in g:
                grp.setdefault(x["lender"] if x["lender"] is not None else "(none)", []).append(x)
            for k in sorted(grp):
                items.append({"label": I.lender_name(k), "n": len(grp[k]), "pct": _r(len(grp[k]), len(g))})
            tip = {"title": f"{b}: by lender", "items": items}
        bk.append({"bucket": b, "loans": len(g), "due": B.ssum(g, "repay_amount"), "outstanding": B.ssum(g, "balance"),
                   "principal_os": B.ssum(g, "principal_os"),
                   "share": _r(B.ssum(g, "balance"), tot_os) if b != "Paid" else None, "_tip": tip})
    sel = [x for x in L if B.in_range(x["due_at"], f["d0"], f["d1"])]

    # fixed delinquency buckets
    live = [x for x in L if x["os_prin"] + x["os_int"] + x["os_pen"] > 0.5]
    aum = B.ssum(live, "os_prin") or 1.0

    def dq_row(name, g):
        r = {"bucket": name, "loans": len(g), "pct_loans": _r(len(g), len(live)), "os_prin": B.ssum(g, "os_prin"),
             "os_int": B.ssum(g, "os_int"), "os_pen": B.ssum(g, "os_pen"),
             "os_total": B.ssum(g, "os_prin") + B.ssum(g, "os_int") + B.ssum(g, "os_pen"),
             "pct_aum": _r(B.ssum(g, "os_prin"), aum)}
        for ln in (_FINTREE, _RULOANS):
            r[I.lender_name(ln)] = sum(1 for x in g if x["lender"] == ln)
        return r

    dq_rows = [dq_row("Current (not overdue)", [x for x in live if x["dpd"] < 1])]
    for nm, a_, b_ in (("0–30 DPD", 1, 30), ("31–60 DPD", 31, 60), ("61–90 DPD", 61, 90), ("90+ DPD", 91, 10 ** 6)):
        dq_rows.append(dq_row(nm, [x for x in live if a_ <= x["dpd"] <= b_]))
    dq_tot = dq_row("Total overdue (1+ DPD)", [x for x in live if x["dpd"] >= 1])
    dq_all = dq_row("Total live book", live)

    # repayment timing by payment date
    byid = {x["loan_id"]: x for x in L}
    rp = []
    for p in rep:
        x = byid.get(p["loan_id"])
        if x is None:
            continue
        pay_day, due_day = B.day0(p["paid_at"]), B.day0(x["due_at"])
        rp.append({**p, "pay_day": pay_day,
                   "timing": "early" if pay_day < due_day else ("same" if pay_day == due_day else "late")})
    rps = [p for p in rp if B.in_range(p["paid_at"], f["d0"], f["d1"])]
    tim = []
    for day in sorted({p["pay_day"] for p in rps}):
        g = [p for p in rps if p["pay_day"] == day]
        u = lambda m: len({p["loan_id"] for p in g if m(p)})  # noqa: E731
        a = lambda m: float(sum(p["amount"] for p in g if m(p)))  # noqa: E731
        early = lambda p: p["timing"] == "early"  # noqa: E731
        same = lambda p: p["timing"] == "same"  # noqa: E731
        late = lambda p: p["timing"] == "late"  # noqa: E731
        nach = lambda p: p["mode"] == "NACH"  # noqa: E731
        users = len({p["loan_id"] for p in g})
        tim.append({"date": day.strftime("%a %d %b %Y"), "users": users, "amount": float(sum(p["amount"] for p in g)),
                    "early": u(early), "early_amt": a(early), "same_nach": u(lambda p: same(p) and nach(p)),
                    "same_manual": u(lambda p: same(p) and not nach(p)), "same_amt": a(same),
                    "late": u(late), "late_amt": a(late), "nach": u(nach), "manual": u(lambda p: not nach(p)),
                    "ontime_pct": _r(u(early) + u(same), users)})
    tim = tim[::-1]
    T_t = {k: sum(r[k] for r in tim) for k in ("users", "amount", "early", "early_amt", "same_nach", "same_manual",
                                                "same_amt", "late", "late_amt", "nach", "manual")}
    T_t["date"] = "Total"
    T_t["ontime_pct"] = _r(T_t["early"] + T_t["same_nach"] + T_t["same_manual"], T_t["users"])

    # by due date
    dued = []
    for day in sorted({B.day0(x["due_at"]) for x in sel}):
        g = [x for x in sel if B.day0(x["due_at"]) == day]
        fp = [B.day0(x["fully_paid_at"]) if x["fully_paid_at"] is not None else None for x in g]
        dued.append({"date": day.strftime("%a %d %b %Y"), "loans": len(g), "due": B.ssum(g, "repay_amount"),
                     "early": sum(1 for v in fp if v is not None and v < day),
                     "same": sum(1 for v in fp if v is not None and v == day),
                     "late": sum(1 for v in fp if v is not None and v > day),
                     "unpaid": sum(1 for v in fp if v is None), "collected": B.ssum(g, "collected"),
                     "coll_pct": _r(B.ssum(g, "collected"), B.ssum(g, "repay_amount"))})
    by_l = []
    for ln, g in list(_groupby(L, "lender").items()) + [("Overall", L)]:
        by_l.append({"name": ln if ln == "Overall" else I.lender_name(ln), "loans": len(g),
                     "due": B.ssum(g, "repay_amount"), "collected": B.ssum(g, "collected"),
                     "coll_pct": _r(B.ssum(g, "collected"), B.ssum(g, "repay_amount")),
                     "outstanding": B.ssum(g, "balance"), "overdue": sum(1 for x in g if x["dpd"] > 0),
                     "npa": sum(1 for x in g if x["is_npa"])})
    od = [x for x in L if x["dpd"] > 0]
    tdone = len({p["loan_id"] for p in rp if p["timing"] in ("early", "same")})
    nyd = [x for x in L if x["due_at"] >= now]
    sections = [
        table(f"Ageing (all disbursed loans, {asof}) — your buckets: " + ", ".join(x[2] for x in labels),
              [col("bucket", "Bucket", "text"), col("loans", "Loans"), col("due", "Repayment due ₹", "inr"),
               col("outstanding", "Outstanding ₹", "inr"), col("principal_os", "Principal outstanding ₹", "inr"),
               col("share", "% of outstanding", "pct")], bk,
              note="Buckets come from the 'Ageing buckets' box above (upper limits in days, e.g. 7,15,30,60,90). "
                   "Single bullet repayment per loan; collections serviced for the lender are not QuickMoney income."),
        table(f"Delinquency — 0–30 / 31–60 / 61–90 / 90+ DPD (live loans, {asof})",
              [col("bucket", "Bucket", "text"), col("loans", "Loans"), col("pct_loans", "% of live loans", "pct"),
               col("os_prin", "O/s principal ₹", "inr"), col("os_int", "O/s interest ₹", "inr"),
               col("os_pen", "O/s penal ₹", "inr"), col("os_total", "O/s total ₹", "inr"),
               col("pct_aum", "% of AUM (principal)", "pct"), col("Fintree", "Fintree"), col("Ruloans", "Ruloans")],
              dq_rows + [dq_tot], total=clean([dq_all])[0],
              note="DPD = days past the EMI date for loans not fully paid. Outstanding split: payments go to interest "
                   "first, then principal, then penal charges. '0–30' = 1 to 30 days overdue; 'Current' = not yet due "
                   "or due today."),
        table("Repayments by day — early / on due date / after due date",
              [col("date", "Payment date", "text"), col("users", "Users paid"), col("amount", "Amount ₹", "inr"),
               col("early", "Early (before due)"), col("early_amt", "Early ₹", "inr"),
               col("same_nach", "On due date — NACH"), col("same_manual", "On due date — Manual"),
               col("same_amt", "On due date ₹", "inr"), col("late", "After due date"), col("late_amt", "Late ₹", "inr"),
               col("ontime_pct", "On time %", "pct"), col("nach", "Via NACH"), col("manual", "Via Manual")],
              tim, total=clean([T_t])[0],
              note="Date = the day the payment was received. Early = before the EMI date, On due date = on the EMI "
                   "date, After = later. Mode: NACH = collected by e-mandate presentment; Manual = paid by the "
                   "customer in the app (UPI/card/wallet via Easebuzz). Today almost every repayment is Manual — "
                   "NACH presentments have barely started."),
        table("Loans due in period — how they were repaid (by EMI date)",
              [col("date", "EMI date", "text"), col("loans", "Loans due"), col("due", "Due ₹", "inr"),
               col("early", "Paid early"), col("same", "Paid on due date"), col("late", "Paid late"),
               col("unpaid", "Not fully paid"), col("collected", "Collected ₹", "inr"),
               col("coll_pct", "Collection %", "pct")], dued[::-1]),
        table("By lender (all loans) — " + " | ".join(r["name"] for r in by_l),
              [col("name", "Lender", "text"), col("loans", "Loans"), col("due", "Due ₹", "inr"),
               col("collected", "Collected ₹", "inr"), col("coll_pct", "Collection %", "pct"),
               col("outstanding", "Outstanding ₹", "inr"), col("overdue", "Overdue"),
               col("npa", f"NPA ({npa_days}+ DPD)")], by_l),
    ]
    # targets' "today" = the last day of the range (as-of is the midnight after it)
    tnow = now if asof == "as of now" else now - timedelta(seconds=1)
    sections = collection_target_sections(rules, f, L, rep, tnow) + sections
    n_rp = len({p["loan_id"] for p in rp})
    return {"buckets": ",".join(map(str, edges)), "npa_days": npa_days,
            "kpis": [kpi("Loans due in period", len(sel), note=f"₹{B.ssum(sel, 'repay_amount')/1e5:,.2f} L scheduled",
                         group="Collections"),
                     kpi("Collected (to date)", B.ssum(sel, "collected"), "inr"),
                     kpi("Collection %", _r(B.ssum(sel, "collected"), B.ssum(sel, "repay_amount")), "pct"),
                     kpi("Paid on or before due date", _r(tdone, n_rp), "pct", "share of repaying users, all time"),
                     kpi("Overdue now" if asof == "as of now" else f"Overdue {asof}", len(od), note=f"₹{B.ssum(od, 'balance')/1e5:,.2f} L outstanding", group="Risk"),
                     kpi(f"NPA ({npa_days}+ days)", sum(1 for x in L if x["is_npa"]),
                         note=f"₹{B.ssum(L, 'npa_payable')/1e5:,.2f} L payable to lenders"),
                     kpi("Book not yet due", len(nyd), note=f"₹{B.ssum(nyd, 'repay_amount')/1e5:,.2f} L"),
                     kpi("Earliest upcoming due date",
                         min(x["due_at"] for x in nyd).strftime("%d %b %Y") if nyd else None, "text")],
            "sections": sections,
            "needs": needs(rules, len(od))}
