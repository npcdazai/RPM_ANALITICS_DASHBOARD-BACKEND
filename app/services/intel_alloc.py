"""Collection allocation — Mis_portal_manish/intel/ops.py:595-699 (page_alloc,
_alloc_log), unmapped_csv (518) + ops_needs (metrics.py:1755-1760).

"Who is working each case — internal team or agency — and how fast do they recover?"
Page param: grain (daily | monthly). NPA days from the rules (as in the portal).
"""
from __future__ import annotations

import csv
import io
import statistics
from datetime import datetime, timedelta

from app.repositories import intel_alloc as repo
from app.services import _intel_rules as R
from app.services import _paging as PG
from app.services._sql import intel as I
from app.services import intel_book_common as B

_r, col, kpi, table = I.r, I.col, I.kpi, I.table
_MAX = datetime.max


# ── Upload log (paged in SQL) ────────────────────────────────────────────────
LOG_ID = "upload_log"
LOG_COLS = [col("uploaded_at", "When", "text"), col("kind", "What", "text"), col("month", "Month", "text"),
            col("rows", "Rows"), col("uploaded_by", "By", "text"), col("note", "Result", "text")]
LOG_SPEC = PG.TableSpec(
    sortable={"uploaded_at": "x._id", "kind": "x.kind", "month": "x.month", "rows": "x.rows",
              "uploaded_by": "x.uploaded_by"},
    default_sort="uploaded_at", default_dir="desc", tiebreak="x._id",
    search=("x.kind", "x.month", "x.uploaded_by", "x.note"))


def log_page(f: dict, req: PG.PageReq) -> dict:
    """qcm.intel_upload_log, newest first (portal: ORDER BY id DESC LIMIT 30)."""
    base = ("SELECT id AS _id, to_char(uploaded_at, 'YYYY-MM-DD HH24:MI') AS uploaded_at, kind, month, "
            "COALESCE(rows, 0)::int AS rows, uploaded_by, note FROM qcm.intel_upload_log")
    try:
        return PG.paged_query(base, {}, LOG_SPEC, req)
    except Exception:  # noqa: BLE001 — table missing (migration 012 not applied) = nothing uploaded
        return PG.envelope([], 0, req)


def _alloc_log() -> dict:
    return I.paged_table("Upload log", LOG_COLS, log_page({}, PG.PageReq()), LOG_ID, LOG_SPEC,
                         empty="Nothing uploaded yet.")


# ── Allocation history (server-side paged, computed list) ───────────────────
HISTORY_ID = "alloc_history"
HISTORY_COLS = [col("loan", "Loan", "text"), col("type", "Type", "text"), col("agency", "Agency", "text"),
                col("agent", "Agent", "text"), col("from", "From", "text"), col("to", "Until", "text"),
                col("bal", "Due at allocation ₹", "inr"), col("resolved", "Resolved", "text"),
                col("tat", "TAT", "days"), col("by", "Uploaded by", "text"), col("batch", "Batch", "text")]
HISTORY_SPEC = PG.TableSpec(
    sortable={"portal_order": "_seq", "loan": "loan", "type": "type", "agency": "agency", "agent": "agent",
              "from": "from", "to": "to", "bal": "bal", "resolved": "resolved", "tat": "tat", "by": "by",
              "batch": "batch"},
    default_sort="portal_order", default_dir="asc", tiebreak="_seq ASC",
    search=("loan", "type", "agency", "agent", "by", "batch"))


def _enrich(A: list[dict], L: list[dict], rep: list[dict]) -> list[dict]:
    """Allocation rows on loans of the (filtered) book, with balance at
    allocation, resolution and TAT (ops.py allocation logic)."""
    Lk = {x["loan_number"]: x for x in L}
    paid_by_loan: dict = {}
    for p in rep:
        paid_by_loan.setdefault(p["loan_id"], []).append(p)
    AA = []
    for a in A:
        if a["loan_number"] not in Lk:
            continue
        a = dict(a, valid_from=B.naive(a["valid_from"]), valid_to=B.naive(a["valid_to"]))
        x = Lk[a["loan_number"]]
        before = sum(p["amount"] for p in paid_by_loan.get(x["loan_id"], []) if p["paid_at"] < a["valid_from"])
        a["bal_at_alloc"] = max(0.0, float(x["repay_amount"]) - float(before))
        a["fully_paid_at"] = x["fully_paid_at"]
        end = a["valid_to"] or _MAX
        fp = a["fully_paid_at"]
        a["resolved"] = fp is not None and fp >= a["valid_from"] and fp < end
        a["tat_days"] = (fp - a["valid_from"]).total_seconds() / 86400 if a["resolved"] else None
        a["team"] = "Internal team" if a["alloc_type"] == "Self" else "External agency"
        AA.append(a)
    return AA


def _history_rows(A: list[dict]) -> list[dict]:
    """Every allocation row in the portal's display order: sorted by
    (loan_number, valid_from) and shown reversed (loan number desc, newest
    first). `_seq` = position in that order (default sort / tiebreak)."""
    hist = sorted(A, key=lambda a: (a["loan_number"], a["valid_from"]))[::-1]
    return I.clean([{"_id": a["id"], "_seq": i, "loan": a["loan_number"], "type": a["alloc_type"],
                     "agency": a["agency_name"], "agent": a["agent_name"], "from": a["valid_from"],
                     "to": a["valid_to"], "bal": a["bal_at_alloc"], "resolved": "Yes" if a["resolved"] else "No",
                     "tat": a["tat_days"], "by": a["uploaded_by"], "batch": a["batch_id"]}
                    for i, a in enumerate(hist)])


def history_page(f: dict, req: PG.PageReq) -> dict:
    from app.services import intel_tables

    def build():
        rules = R.current()
        L = B.loans(f, int(rules.get("npa_days") or 90))
        rep = B.payments([x["loan_id"] for x in L])
        return _history_rows(_enrich(repo.allocations(), L, rep))
    return PG.paged_rows(intel_tables.cached_rows("alloc", HISTORY_ID, f, build), HISTORY_SPEC, req)


def needs(A: list) -> list[dict]:
    n = []
    if not A:
        n.append(I.need("Allocation file", "no case has been assigned to the internal team or an agency",
                        "download the format or the unmapped cases, fill it and upload"))
    n.append(I.need("Agency payouts", "agency cost / commission is not part of the overview",
                    "share agency commercials to add cost per recovery"))
    return n


def known_loan_numbers() -> set[str]:
    """Loan numbers of disbursed journeys (upload validation, ops.py:541)."""
    from app.core.database import run_query
    rows = run_query(f"SELECT DISTINCT loan_number FROM {I.FACTS} WHERE disbursed AND loan_number IS NOT NULL")
    return {r["loan_number"] for r in rows}


def unmapped_csv(within_days: int = 0) -> tuple[str, int]:
    """Unpaid loans due (or due within N days) with no active allocation (ops.py:518-529)."""
    rules = R.current()
    L = B.loans(None, int(rules.get("npa_days") or 90))
    now = B.now_ist()
    mapped = {a["loan_number"] for a in repo.allocations(True)}
    lim = B.day0(now) + timedelta(days=int(within_days) + 1)
    need = [x for x in L if x["balance"] > 0.5 and x["due_at"] <= lim and x["loan_number"] not in mapped]
    need.sort(key=lambda x: (x["dpd"], round(x["balance"], 2)), reverse=True)
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["loan_number", "allocation_type", "agency_name", "agent_name", "allocation_date", "customer_id",
                "lender", "emi_date", "dpd", "outstanding", "channel"])
    for x in need:
        w.writerow([x["loan_number"], "", "", "", now.strftime("%Y-%m-%d"), x["customer_id"], I.lender_name(x["lender"]),
                    x["due_at"].strftime("%Y-%m-%d"), x["dpd"], round(x["balance"], 2), x["channel"]])
    return "﻿" + buf.getvalue(), len(need)


def page(f: dict) -> dict:
    rules = R.current()
    L = B.loans(f, int(rules.get("npa_days") or 90))
    rep = B.payments([x["loan_id"] for x in L])
    # I1 (11-Dec-2026): cases needing collection as of the end of the selected range; the
    # internal-vs-agency period table shows only periods inside the range
    now = B.as_of_time(f)
    L_now, _ = B.as_of(L, rep, now)
    A = repo.allocations()
    grain = f.get("grain") or "daily"
    need = [x for x in L_now if x["balance"] > 0.5 and x["due_at"] <= now]
    act = [a for a in A if a["valid_to"] is None]
    mapped = {a["loan_number"] for a in act}
    self_set = {a["loan_number"] for a in act if a["alloc_type"] == "Self"}
    agency_set = {a["loan_number"] for a in act if a["alloc_type"] == "Agency"}
    kp = [kpi("Cases needing collection", len(need),
              note=f"due or overdue, unpaid, {B.as_of_label(f)} · ₹{B.ssum(need, 'balance')/1e5:,.2f} L",
              group="Allocation"),
          kpi("Allocated now", sum(1 for x in need if x["loan_number"] in mapped),
              note=f"Self {sum(1 for x in need if x['loan_number'] in self_set) if act else 0} · "
                   f"Agency {sum(1 for x in need if x['loan_number'] in agency_set) if act else 0}"),
          kpi("Unmapped (not allocated)", sum(1 for x in need if x["loan_number"] not in mapped),
              note="download, fill and re-upload"),
          kpi("Allocation changes logged", (len(A) - len(act)) if A else 0, note="re-allocations kept as history")]
    if not A:
        return {"grain": grain, "kpis": kp, "needs": needs(A), "sections": [
            table("Collection allocation", [col("x", "", "text")], [],
                  empty="No allocations uploaded yet. Download the format (or the unmapped cases), fill allocation_type "
                        "(Self / Agency / Unassign), agency_name and agent_name, and upload it."),
            _alloc_log()]}
    A = _enrich(A, L, rep)
    # collections credited to whoever held the case on the payment date
    by_ln: dict = {}
    for a in A:
        by_ln.setdefault(a["loan_number"], []).append(a)
    loan_num = {x["loan_id"]: x["loan_number"] for x in L}
    P = []
    for p in rep:
        ln = loan_num.get(p["loan_id"])
        for a in by_ln.get(ln, []):
            if a["valid_from"] <= p["paid_at"] < (a["valid_to"] or _MAX):
                P.append({**p, "loan_number": ln, "alloc_id": a["id"], "team": a["team"]})
    kf = (lambda d: d.strftime("%Y-%m-%d")) if grain == "daily" else (lambda d: d.strftime("%Y-%m"))
    for a in A:
        a["k"] = kf(a["valid_from"])
        a["k_res"] = kf(a["fully_paid_at"] or datetime(1970, 1, 1))
    for p in P:
        p["k"] = kf(p["paid_at"])
    mean = lambda v: (sum(v) / len(v)) if v else None  # noqa: E731
    rows = []
    kl = 10 if grain == "daily" else 7
    for k in sorted((k_ for k_ in {a["k"] for a in A} | {p["k"] for p in P}
                     if f["d0"][:kl] <= k_ <= f["d1"][:kl]), reverse=True):
        r = {"period": k}
        for team, tag in (("Internal team", "in"), ("External agency", "ex")):
            a_ = [a for a in A if a["k"] == k and a["team"] == team]
            p_ = [p for p in P if p["k"] == k and p["team"] == team]
            res_ = [a for a in A if a["team"] == team and a["resolved"] and a["k_res"] == k]
            r.update({f"{tag}_alloc": len(a_), f"{tag}_alloc_amt": B.ssum(a_, "bal_at_alloc"),
                      f"{tag}_paid": len({p["loan_number"] for p in p_}), f"{tag}_amt": B.ssum(p_, "amount"),
                      f"{tag}_resolved": len(res_), f"{tag}_tat": mean([a["tat_days"] for a in res_])})
        rows.append(r)
    team_rows = []
    teams = sorted({a["team"] for a in A})
    for team, g in [(t, [a for a in A if a["team"] == t]) for t in teams] + [("Overall", A)]:
        p_ = P if team == "Overall" else [p for p in P if p["team"] == team]
        tats = [a["tat_days"] for a in g if a["resolved"]]
        nres = sum(1 for a in g if a["resolved"])
        team_rows.append({"name": team, "cases": len({a["loan_number"] for a in g}), "alloc_amt": B.ssum(g, "bal_at_alloc"),
                          "resolved": nres, "res_pct": _r(nres, len(g)), "collected": B.ssum(p_, "amount"),
                          "coll_pct": _r(B.ssum(p_, "amount"), B.ssum(g, "bal_at_alloc")),
                          "tat": mean(tats), "tat_med": statistics.median(tats) if tats else None})
    agent_rows = []
    groups: dict = {}
    for a in A:
        groups.setdefault((a["alloc_type"], a["agency_name"] or "—", a["agent_name"] or "—"), []).append(a)
    for (typ, ag, agent) in sorted(groups):
        g = groups[(typ, ag, agent)]
        ids = {a["id"] for a in g}
        p_ = [p for p in P if p["alloc_id"] in ids]
        nres = sum(1 for a in g if a["resolved"])
        agent_rows.append({"type": typ, "agency": ag, "agent": agent, "cases": len(g),
                           "active": sum(1 for a in g if a["valid_to"] is None), "alloc_amt": B.ssum(g, "bal_at_alloc"),
                           "resolved": nres, "res_pct": _r(nres, len(g)), "collected": B.ssum(p_, "amount"),
                           "tat": mean([a["tat_days"] for a in g if a["resolved"]])})
    hist_first = PG.paged_rows(_history_rows(A), HISTORY_SPEC, PG.PageReq())

    def tc(tag, nm):
        return [col(f"{tag}_alloc", f"{nm}: cases allocated"), col(f"{tag}_alloc_amt", f"{nm}: amount allocated ₹", "inr"),
                col(f"{tag}_paid", f"{nm}: cases paid"), col(f"{tag}_amt", f"{nm}: collected ₹", "inr"),
                col(f"{tag}_resolved", f"{nm}: fully resolved"), col(f"{tag}_tat", f"{nm}: avg TAT", "days")]

    return {"grain": grain, "kpis": kp, "needs": needs(A),
            "sections": [
                table("Internal team vs external agency — overall",
                      [col("name", "Team", "text"), col("cases", "Cases"), col("alloc_amt", "Amount allocated ₹", "inr"),
                       col("resolved", "Fully resolved"), col("res_pct", "Resolution %", "pct"),
                       col("collected", "Collected ₹", "inr"), col("coll_pct", "Collected % of allocated", "pct"),
                       col("tat", "Avg TAT (days)", "days"), col("tat_med", "Median TAT", "days")], team_rows,
                      note="TAT = days from allocation to the case being fully paid. A payment is credited to whoever "
                           "held the case on the payment date, so re-allocations never double count."),
                table(f"Internal vs agency — {grain} ({f['d0']} to {f['d1']})",
                      [col("period", "Date" if grain == "daily" else "Month", "text")] + tc("in", "Internal") + tc("ex", "Agency"),
                      rows),
                table("By agency / agent",
                      [col("type", "Type", "text"), col("agency", "Agency", "text"), col("agent", "Agent", "text"),
                       col("cases", "Cases"), col("active", "Active now"), col("alloc_amt", "Allocated ₹", "inr"),
                       col("resolved", "Resolved"), col("res_pct", "Resolution %", "pct"),
                       col("collected", "Collected ₹", "inr"), col("tat", "Avg TAT", "days")],
                      sorted(agent_rows, key=lambda r: -r["cases"])),
                I.paged_table("Allocation history", HISTORY_COLS, hist_first, HISTORY_ID, HISTORY_SPEC,
                              note="Every allocation row, in the portal's order (loan number, newest first). "
                                   "Sort any column; page or scroll."),
                _alloc_log()]}
