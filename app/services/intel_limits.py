"""Lender limits — Mis_portal_manish/intel/ops.py:791-850 (page_limits) + ops_needs (metrics.py:1765-1767).

"How much of each lender's limit is left for disbursal?"
Available = Limit − (AUM − NPA); AUM = principal outstanding on disbursed loans.
The loan book is NOT sliced by channel / lender (as in the portal). Param: npa_days.
"""
from __future__ import annotations

from datetime import timedelta

from app.services import _intel_rules as R
from app.services._sql import intel as I
from app.services import intel_book_common as B

_r, col, kpi, table = I.r, I.col, I.kpi, I.table


def needs(rules) -> list[dict]:
    if not rules.get("lender_limits"):
        return [I.need("Limit allocated per lender", "available limit cannot be calculated",
                       "enter each lender's limit in the form above and Save")]
    return []


def page(f: dict) -> dict:
    rules = R.current()
    npa_days = B.npa_days_of(f, rules)
    L = B.loans(None, npa_days)
    rep = B.payments([x["loan_id"] for x in L])
    now = B.now_ist()
    today = B.day0(now)
    lim = {x["lender"]: x for x in (rules.get("lender_limits") or [])}
    pays: dict = {}
    for p in rep:
        pays.setdefault(p["loan_id"], []).append(p)
    rows, hist = [], []
    days = [today - timedelta(days=29 - i) for i in range(30)]
    for ln in sorted({x["lender"] for x in L if x["lender"] is not None}):
        g = [x for x in L if x["lender"] == ln]
        aum = B.ssum(g, "principal_os")
        npa = B.ssum([x for x in g if x["is_npa"]], "principal_os")
        limit = float(lim.get(ln, {}).get("limit") or 0)
        used = aum - npa
        last7 = [x for x in g if x["disbursed_at"] is not None
                 and today - timedelta(days=7) <= x["disbursed_at"] < today]
        pace = B.ssum(last7, "principal_amount") / 7
        rows.append({"name": I.lender_name(ln), "lender": ln, "limit": limit or None, "aum": aum, "npa": npa, "used": used,
                     "available": (limit - used) if limit else None, "util": _r(used, limit) if limit else None,
                     "today": B.ssum([x for x in g if x["disbursed_at"] is not None
                                      and today <= x["disbursed_at"] < today + timedelta(days=1)], "principal_amount"),
                     "pace": pace, "runway": ((limit - used) / pace) if limit and pace else None,
                     "since": lim.get(ln, {}).get("effective_from")})
        for dd in days:
            e = dd + timedelta(days=1)
            aum_d = npa_d = 0.0
            for x in g:
                if x["disbursed_at"] is None or not x["disbursed_at"] < e or x["principal_amount"] is None:
                    continue
                paid = sum(p["amount"] for p in pays.get(x["loan_id"], []) if p["paid_at"] < e)
                prin = max(x["principal_amount"] - max(paid - (x["interest_amount"] or 0), 0), 0)
                if x["loan_status"] == "closed" and x["closed_at"] is not None and x["closed_at"] < e:
                    prin = 0.0
                aum_d += prin
                if x["npa_at"] < e and x["is_npa"]:
                    npa_d += prin
            hist.append({"date": dd.strftime("%d %b"), "lender": I.lender_name(ln), "aum": aum_d, "used": aum_d - npa_d,
                         "available": (limit - (aum_d - npa_d)) if limit else None})
    T = {"name": "Total", "limit": sum(r["limit"] or 0 for r in rows) or None, "aum": sum(r["aum"] for r in rows),
         "npa": sum(r["npa"] for r in rows), "used": sum(r["used"] for r in rows),
         "today": sum(r["today"] for r in rows), "pace": sum(r["pace"] for r in rows)}
    T["available"] = (T["limit"] - T["used"]) if T["limit"] else None
    T["util"] = _r(T["used"], T["limit"]) if T["limit"] else None
    pivot: dict = {}
    for h in hist:
        p = pivot.setdefault(h["date"], {"date": h["date"]})
        p[h["lender"] + "_avail"] = h["available"]
        p[h["lender"] + "_used"] = h["used"]
    names = [r["name"] for r in rows]
    return {"limits": [{"lender": r["lender"], "name": r["name"], "limit": r["limit"], "since": r["since"]} for r in rows],
            "kpis": [kpi("Total limit allocated", T["limit"], "inr", "enter per lender above", group="Lender limits"),
                     kpi("Utilised = AUM − NPA", T["used"], "inr", f"AUM {I.inr(T['aum'])} · NPA {I.inr(T['npa'])}"),
                     kpi("Available for disbursal", T["available"], "inr",
                         f"{T['util'] or 0:.1f}% utilised" if T["limit"] else "set limits to see"),
                     kpi("Disbursal pace (7-day avg / day)", T["pace"], "inr", f"today so far {I.inr(T['today'])}")],
            "sections": [
                table("Limit by lender",
                      [col("name", "Lender", "text"), col("limit", "Limit allocated ₹", "inr"),
                       col("aum", "AUM (principal o/s) ₹", "inr"), col("npa", "NPA principal ₹", "inr"),
                       col("used", "Utilised ₹ (AUM − NPA)", "inr"), col("available", "Available ₹", "inr"),
                       col("util", "Utilisation %", "pct"), col("today", "Disbursed today ₹", "inr"),
                       col("pace", "Avg / day (7d) ₹", "inr"), col("runway", "Days of limit left", "days"),
                       col("since", "Limit since", "text")], rows, total=I.clean([T])[0],
                      note="Available = Limit − (AUM − NPA) (your rule): AUM = principal still outstanding on disbursed "
                           "loans (repayments go to interest first, then principal); NPA accounts are settled by "
                           "QuickMoney so they stop using the lender's limit; recoveries reduce AUM automatically. "
                           "Days left = available ÷ last-7-day average disbursal."),
                I.chart("lines", "Available limit — last 30 days (₹)", "date",
                        [[n + "_avail", n + " available"] for n in names], list(pivot.values())),
                table("Daily utilisation — last 30 days", [col("date", "Date", "text")] +
                      [c for n in names for c in (col(n + "_used", f"{n} utilised ₹", "inr"),
                                                  col(n + "_avail", f"{n} available ₹", "inr"))],
                      list(pivot.values())[::-1])],
            "needs": needs(rules)}
