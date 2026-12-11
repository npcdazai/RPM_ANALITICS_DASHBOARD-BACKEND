"""Funnel & turnaround — Mis_portal_manish/intel/metrics.py page_funnel (470-592)
plus its wrapper (1563-1569: rejection_breakup 1501, restarted_funnel 1542).

"Where do journeys stop, and how long do successful steps take?"

Signup cohort only (journeys whose signup is in [d0, d1]); global slicers apply.
Counts / sums / percentiles are aggregated in SQL over analytics.journey_facts;
the reason grouping (screening_groups regex, value counts) runs in Python over
grouped counts so it matches the portal's pandas string logic exactly.

Known, unavoidable difference: when two reasons / steps have the same count,
the portal's `value_counts()` keeps them in the order they first appear in its
data frame (undefined SQL row order); here ties are ordered by label.
"""
from __future__ import annotations

import re

from app.core.database import run_query
from app.services._sql import intel as I

# E2 (11-Dec-2026): "Ready for disbursal" between lender approval and disbursal. Reached = at the
# disbursement step now (RFD, I.rfd_sql) or disbursed; stages stay monotonic (each ORs the later ones).
STAGES = [x for x in I.STAGES if x[0] != "disbursed"] + [("rfd", "Ready for disbursal"), ("disbursed", "Disbursed")]
_REACH_KEYS = [k for k, _ in STAGES if k != "signup"]   # af_paid … disbursed
REJ_ORDER = ["Internal (system checks)", "Manual (credit team)", "Lender"]
_FINTREE = "FINTREE FINANCE PRIVATE LIMITED"
_RULOANS = "RULOANS FINANCIAL SERVICES P LTD"

# metrics.py:648-660 — first match wins.
SCREEN_GROUPS = [
    ("500: Email verification failed: Request limit exceeded", r"request limit exceeded"),
    ("PAN service down (source down / unavailable)", r"source down|service unavailable"),
    ("PAN–name mismatch", r"pan name mismatch"),
    ("Invalid PAN", r"invalid pan"),
    ("PAN verification failed", r"pan verification failed"),
    ("Email check failed", r"email (?:check|validation) failed|same email"),
    ("Age outside 21–58", r"\bage\b"),
    ("Fraud / suspected fraud", r"fraud"),
    ("Negative pincode / location", r"pinc|pinci|location|address missing"),
    ("Selfie issue", r"selfie|slefie"),
    ("Profile mismatch", r"pro[a-z]{0,3}f[a-z]{0,3}|profil|name gender|doesnt look|reject profile"),
]
_SCREEN_RX = [(lab, re.compile(rx)) for lab, rx in SCREEN_GROUPS]


# ── reason helpers (pandas semantics on grouped counts) ─────────────────────

def _strip(s) -> str:
    return "" if s is None else str(s).strip()


def screening_groups(counts: dict) -> list[tuple]:
    """{raw reason or None: n} -> [(group label, n, of which lender-flag n)],
    sorted by count desc, ties by label (groupby order) — metrics.py:663-680."""
    grp: dict[str, list[int]] = {}
    for raw_reason, n in counts.items():
        raw = _strip(raw_reason)
        low = raw.lower()
        label = "Other"
        for lab, rx in _SCREEN_RX:
            if rx.search(low):
                label = lab
                break
        if raw == "":
            label = "(no reason recorded)"
        g = grp.setdefault(label, [0, 0])
        g[0] += n
        if "rejection flag passed" in low:
            g[1] += n
    out = [(lab, v[0], v[1]) for lab, v in sorted(grp.items())]
    return sorted(out, key=lambda x: -x[1])


def _value_counts(counts: dict, total: int, top: int = 12, other: bool = False) -> list[dict]:
    items = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    out = [{"label": k, "n": int(v), "pct": I.r(int(v), total)} for k, v in items[:top]]
    if other and len(items) > top:
        rest = sum(v for _, v in items[top:])
        out.append({"label": f"{len(items) - top} other", "n": int(rest), "pct": I.r(int(rest), total)})
    return out


def _lender_reason_key(lrr, jrr) -> str:
    """Lender's own reason; bare 'Rejected' / blank -> journey reason (metrics.py:538-539)."""
    lr = None if (lrr is None or _strip(lrr).lower() in ("", "rejected")) else lrr
    key = lr if lr is not None else (jrr if jrr is not None else lrr)
    return key


def _add(d: dict, k, n):
    d[k] = d.get(k, 0) + n


# ── SQL ──────────────────────────────────────────────────────────────────────

def _reach_expr(k: str) -> str:
    later = _REACH_KEYS[_REACH_KEYS.index(k):]
    return "(" + " OR ".join(f"COALESCE(c.{x}, FALSE)" for x in later) + ")"


def _cohort_cte(f: dict, b: I.Binder) -> str:
    return f"""
    _c AS (
        SELECT f.*, COALESCE(f.repeat_cust, FALSE) AS rc, COALESCE(f.restarted, FALSE) AS rs,
               {I.rfd_sql('f')} AS rfd,
               CASE WHEN f.disbursed THEN f.disbursed_at END AS disb_at
        FROM {I.FACTS} f
        WHERE {I.filters_sql(f, b)} AND {I.in_range('f.signup_at')}
    )"""


def _stage_expr() -> str:
    """np.select order of metrics.py:523-526."""
    return """CASE WHEN c.disbursed THEN 'Disbursed'
                   WHEN c.rfd THEN 'Ready for disbursal (RFD)'
                   WHEN c.approved THEN 'Approved, not disbursed'
                   WHEN c.lender_rejected THEN 'Lender rejected'
                   WHEN c.submitted THEN 'With lender (underwriting)'
                   WHEN c.screening_exit THEN 'QuickMoney screening exit'
                   WHEN c.app_done THEN 'Application in progress'
                   WHEN c.af_paid THEN 'AF paid, KYC in progress'
                   WHEN FLOOR(EXTRACT(EPOCH FROM now() - c.signup_at) / 86400) > 30 THEN 'AF window expired'
                   ELSE 'Awaiting AF' END"""


def _segment_counts(f: dict) -> list[dict]:
    """One row per (rc, rs, lender) with reach counts and KPI inputs."""
    b = I.Binder(I.base_params(f))
    reach = ",\n".join(f"COUNT(*) FILTER (WHERE {_reach_expr(k)}) AS r_{k}" for k in _REACH_KEYS)
    return run_query(f"""
        WITH {_cohort_cte(f, b)}
        SELECT c.rc, c.rs, c.lender, COUNT(*) AS n, {reach},
               COUNT(*) FILTER (WHERE c.af_paid) AS af,
               COUNT(*) FILTER (WHERE c.disbursed) AS dis,
               COUNT(*) FILTER (WHERE c.disbursed AND c.af_paid) AS af_dis,
               COALESCE(SUM(c.principal_amount) FILTER (WHERE c.disbursed), 0) AS prin_sum,
               COUNT(c.principal_amount) FILTER (WHERE c.disbursed) AS prin_n
        FROM _c c GROUP BY 1, 2, 3""", b.params)


_TAT_STEPS = [("Signup → AF paid", "c.af_at - c.signup_at"),
              ("AF paid → disbursed", "c.disb_at - c.af_at"),
              ("Signup → disbursed", "c.disb_at - c.signup_at")]
_TAT_SEGS = [("fresh", "Fresh", "NOT c.rc"), ("repeat", "Repeat", "c.rc"), ("all", "Overall", "TRUE")]


def _turnaround(f: dict) -> list[dict]:
    b = I.Binder(I.base_params(f))
    parts, names = [], []
    for si, (step, ex) in enumerate(_TAT_STEPS):
        x = f"(EXTRACT(EPOCH FROM {ex}) / 86400.0)"
        for gi, (_, lab, cond) in enumerate(_TAT_SEGS):
            p = f"t{si}{gi}"
            flt = f"FILTER (WHERE {cond} AND {x} IS NOT NULL)"
            parts.append(f"COUNT(*) {flt} AS {p}_n, AVG({x}) {flt} AS {p}_avg, "
                         f"percentile_cont(0.25) WITHIN GROUP (ORDER BY {x}) {flt} AS {p}_p25, "
                         f"percentile_cont(0.5) WITHIN GROUP (ORDER BY {x}) {flt} AS {p}_p50, "
                         f"percentile_cont(0.75) WITHIN GROUP (ORDER BY {x}) {flt} AS {p}_p75")
            names.append((p, step, lab))
    row = run_query(f"WITH {_cohort_cte(f, b)} SELECT {', '.join(parts)} FROM _c c", b.params)[0]
    fl = lambda v: None if v is None else float(v)  # noqa: E731
    return [{"step": step, "seg": lab, "n": int(row[f"{p}_n"] or 0), "avg": fl(row[f"{p}_avg"]),
             "p25": fl(row[f"{p}_p25"]), "p50": fl(row[f"{p}_p50"]), "p75": fl(row[f"{p}_p75"])}
            for p, step, lab in names]


def _stages(f: dict) -> tuple[list[dict], list[dict]]:
    """('Where journeys are now' rows, detail rows for tooltips + step table)."""
    b = I.Binder(I.base_params(f))
    age = "EXTRACT(EPOCH FROM now() - COALESCE(c.last_activity_at, c.signup_at)) / 86400.0"
    cte = f"WITH {_cohort_cte(f, b)}, _s AS (SELECT c.*, {_stage_expr()} AS stage, {age} AS stage_age FROM _c c)"
    agg = run_query(f"""{cte}
        SELECT stage, COUNT(*) AS n, percentile_cont(0.5) WITHIN GROUP (ORDER BY stage_age) AS median_age,
               MAX(stage_age) AS oldest
        FROM _s GROUP BY 1""", b.params)
    detail = run_query(f"""{cte}
        SELECT stage, current_step, journey_rejection_reason AS jrr, lender_rejection_reason AS lrr,
               COUNT(*) AS n
        FROM _s GROUP BY 1, 2, 3, 4""", b.params)
    return agg, detail


def _rejections(f: dict) -> tuple[list[dict], list[dict]]:
    b = I.Binder(I.base_params(f))
    cte = f"WITH {_cohort_cte(f, b)}"
    rows = run_query(f"""{cte}
        SELECT c.rej_category AS cat, c.lender, c.journey_rejection_reason AS jrr,
               c.lender_rejection_reason AS lrr, COUNT(*) AS n,
               COUNT(*) FILTER (WHERE c.af_paid) AS af_paid,
               COALESCE(SUM(c.af_amount), 0) AS af_amount
        FROM _c c WHERE c.rej_category IS NOT NULL GROUP BY 1, 2, 3, 4""", b.params)
    daily = run_query(f"""{cte}
        SELECT c.signup_at::date AS day, c.rej_category AS cat, COUNT(*) AS n
        FROM _c c WHERE c.rej_category IS NOT NULL GROUP BY 1, 2""", b.params)
    return rows, daily


# ── page ─────────────────────────────────────────────────────────────────────

def _funnel_rows(segs: list[tuple[str, dict]]) -> list[dict]:
    """segs: [(name, {"n": int, "r_<k>": int})] -> portal _funnel_rows (1482-1495)."""
    rows = []
    for k, lab in STAGES:
        row = {"stage": lab}
        for nm, g in segs:
            row[f"{nm}_n"] = g["n"] if k == "signup" else g[f"r_{k}"]
        rows.append(row)
    for nm, g in segs:
        prev = g["n"]
        for row in rows:
            row[f"{nm}_pct"], row[f"{nm}_prev"] = I.r(row[f"{nm}_n"], g["n"]), I.r(row[f"{nm}_n"], prev)
            prev = row[f"{nm}_n"]
    return rows


def _sum(rows: list[dict], cond) -> dict:
    keys = ["n", "af", "dis", "af_dis", "prin_sum", "prin_n"] + [f"r_{k}" for k in _REACH_KEYS]
    out = {k: 0 for k in keys}
    for row in rows:
        if cond(row):
            for k in keys:
                out[k] += float(row[k] or 0) if k == "prin_sum" else int(row[k] or 0)
    return out


def _rejection_sections(rows: list[dict], daily: list[dict], n: int) -> list[dict]:
    nr = sum(int(x["n"]) for x in rows)
    out_rows = []
    for cat in REJ_ORDER:
        g = [x for x in rows if x["cat"] == cat]
        gn = sum(int(x["n"]) for x in g)
        counts: dict = {}
        if cat == "Lender":
            for x in g:
                key = _lender_reason_key(x["lrr"], x["jrr"])
                _add(counts, (str(key) if key is not None else "(no reason recorded)")[:80], int(x["n"]))
            items = _value_counts(counts, gn)
        elif cat.startswith("Internal"):
            for x in g:
                _add(counts, x["jrr"], int(x["n"]))
            items = [{"label": lab, "n": cnt, "pct": I.r(cnt, gn)} for lab, cnt, _ in screening_groups(counts)]
        else:
            for x in g:
                key = x["jrr"] if x["jrr"] is not None else "(no reason recorded)"
                _add(counts, str(key).strip()[:80], int(x["n"]))
            items = _value_counts(counts, gn)
        r = {"cat": cat, "n": gn, "pct_cohort": I.r(gn, n), "pct_rej": I.r(gn, nr),
             "af_paid": sum(int(x["af_paid"]) for x in g), "af_amount": sum(float(x["af_amount"] or 0) for x in g),
             "_tip": {"title": f"{cat}: reasons", "items": items} if gn else None}
        for L in (_FINTREE, _RULOANS):
            r[I.lender_name(L)] = sum(int(x["n"]) for x in g if x["lender"] == L)
        out_rows.append(r)
    total = {"cat": "Total rejected", "n": nr, "pct_cohort": I.r(nr, n), "pct_rej": 100.0 if nr else None,
             "af_paid": sum(int(x["af_paid"]) for x in rows), "af_amount": sum(float(x["af_amount"] or 0) for x in rows),
             "Fintree": sum(int(x["n"]) for x in rows if x["lender"] == _FINTREE),
             "Ruloans": sum(int(x["n"]) for x in rows if x["lender"] == _RULOANS)}
    by_day: dict = {}
    for x in daily:
        d = by_day.setdefault(x["day"], {"total": 0})
        d["total"] += int(x["n"])
        d[x["cat"]] = d.get(x["cat"], 0) + int(x["n"])
    drows = []
    for day in sorted(by_day, reverse=True):
        d = by_day[day]
        drows.append({"date": day.strftime("%a %d %b"), "total": d["total"],
                      **{cat: d.get(cat, 0) for cat in REJ_ORDER}})
    return [I.table("Rejection breakup — Internal (system) | Manual (credit team) | Lender",
                    [I.col("cat", "Rejected by", "text"), I.col("n", "Journeys"), I.col("pct_cohort", "% of signups", "pct"),
                     I.col("pct_rej", "% of rejections", "pct"), I.col("Fintree", "Fintree"), I.col("Ruloans", "Ruloans"),
                     I.col("af_paid", "Had paid AF"), I.col("af_amount", "AF ₹ paid", "inr")], out_rows,
                    total=I.clean([total])[0],
                    note="Internal = automatic system checks (PAN, age, email, pincode … at PAN/eKYC). Manual = rejected by the credit team at "
                         "the credit queue (Profile mismatch, Fraud, Negative pincode …). Lender = rejected by Fintree / Ruloans. "
                         "Hover a row for its reasons. 'Had paid AF' = rejected after paying the assessment fee."),
            I.table("Rejections by signup day", [I.col("date", "Signup day", "text"), I.col("total", "Rejected")] +
                    [I.col(c_, c_) for c_ in REJ_ORDER], drows)]


def _tip(stage: str, detail: list[dict], gn: int) -> dict:
    """Hover breakdown for one 'Where journeys are now' row (metrics.py:528-548)."""
    counts: dict = {}
    if stage == "QuickMoney screening exit":
        for x in detail:
            _add(counts, x["jrr"], int(x["n"]))
        items = [{"label": lab + (f"  (incl. {nf:,} via FINTREE/RULOANS FI flag)" if nf else ""), "n": cnt, "pct": I.r(cnt, gn)}
                 for lab, cnt, nf in screening_groups(counts)]
        return {"title": "QuickMoney screening exit: main reasons", "items": items}
    if stage == "Lender rejected":
        for x in detail:
            key = _lender_reason_key(x["lrr"], x["jrr"])
            key = "(no reason recorded)" if key is None else key
            _add(counts, str(key).strip()[:80], int(x["n"]))
        title = "Rejection reasons"
    else:
        for x in detail:
            step = x["current_step"]
            _add(counts, "(no step)" if step is None else step.replace("_", " ").title(), int(x["n"]))
        title = "Current app step"
    return {"title": f"{stage}: {title}", "items": _value_counts(counts, gn, other=True)}


def page(f: dict) -> dict:
    seg_rows = _segment_counts(f)
    allr = _sum(seg_rows, lambda x: True)
    fr = _sum(seg_rows, lambda x: not x["rc"])
    rp = _sum(seg_rows, lambda x: x["rc"])
    rs = _sum(seg_rows, lambda x: x["rs"])
    n = allr["n"]

    rows = _funnel_rows([("fresh", fr), ("repeat", rp), ("all", allr)])
    for row in rows:
        row["reached"] = row["all_n"]

    tat = _turnaround(f)

    lenders = sorted({x["lender"] for x in seg_rows if x["lender"] is not None})
    per_l = {L: _sum(seg_rows, lambda x, L=L: x["lender"] == L) for L in lenders}
    lrows = []
    for k, lab in STAGES:
        row = {"stage": lab}
        for L in lenders:
            row[I.lender_name(L)] = per_l[L]["n"] if k == "signup" else per_l[L][f"r_{k}"]
        row["Overall"] = n if k == "signup" else allr[f"r_{k}"]
        lrows.append(row)
    lnames = [I.lender_name(x) for x in lenders] + ["Overall"]
    for L in lnames:
        base = lrows[1][L] if len(lrows) > 1 else 0
        for row in lrows:
            row[L + "_af"] = I.r(row[L], base) if row["stage"] not in ("Signup",) else None

    st_agg, detail = _stages(f)
    st = []
    for x in st_agg:
        d = [y for y in detail if y["stage"] == x["stage"]]
        st.append({"stage": x["stage"], "n": int(x["n"]), "share": I.r(int(x["n"]), n),
                   "median_age": float(x["median_age"]), "oldest": float(x["oldest"]),
                   "_tip": _tip(x["stage"], d, int(x["n"]))})
    st = sorted(sorted(st, key=lambda r_: r_["stage"]), key=lambda r_: -r_["n"])
    steps: dict = {}
    for y in detail:
        _add(steps, y["current_step"] if y["current_step"] is not None else "(none)", int(y["n"]))
    step_rows = [{"step": k, "n": v} for k, v in sorted(steps.items(), key=lambda kv: (-kv[1], kv[0]))]

    rej_rows, rej_daily = _rejections(f)

    afd = lambda g: I.r(g["af_dis"], g["af"])  # noqa: E731
    med = lambda step, seg: next((t["p50"] for t in tat if t["step"] == step and t["seg"] == seg), None)  # noqa: E731
    pct_ = lambda v: "—" if v is None else f"{v:.1f}%"  # noqa: E731
    days_ = lambda v: "—" if v is None else f"{v:.1f} d"  # noqa: E731
    ats = lambda g: g["prin_sum"] / g["prin_n"] if g["prin_n"] else None  # noqa: E731

    kpis = [I.kpi("Cohort signups", n, note=f"fresh {fr['n']:,} · repeat {rp['n']:,}", group="Overall"),
            I.kpi("Ready for disbursal (RFD)", allr["r_rfd"] - allr["r_disbursed"],
                  note="cohort journeys at the disbursement step now, AF paid, loan not yet disbursed"),
            I.kpi("Signup → AF", I.r(allr["af"], n), "pct",
                  f"fresh {pct_(I.r(fr['af'], fr['n']))} · repeat {pct_(I.r(rp['af'], rp['n']))}"),
            I.kpi("AF paid → disbursed", afd(allr), "pct", f"fresh {pct_(afd(fr))} · repeat {pct_(afd(rp))}"),
            I.kpi("Signup → disbursed", I.r(allr["dis"], n), "pct",
                  f"fresh {pct_(I.r(fr['dis'], fr['n']))} · repeat {pct_(I.r(rp['dis'], rp['n']))}"),
            I.kpi("Median signup → AF", med("Signup → AF paid", "Overall"), "days",
                  f"fresh {days_(med('Signup → AF paid', 'Fresh'))} · repeat {days_(med('Signup → AF paid', 'Repeat'))}",
                  group="Turnaround (median)"),
            I.kpi("Median AF → disbursal", med("AF paid → disbursed", "Overall"), "days",
                  f"fresh {days_(med('AF paid → disbursed', 'Fresh'))} · repeat {days_(med('AF paid → disbursed', 'Repeat'))}"),
            I.kpi("Median signup → disbursal", med("Signup → disbursed", "Overall"), "days",
                  f"fresh {days_(med('Signup → disbursed', 'Fresh'))} · repeat {days_(med('Signup → disbursed', 'Repeat'))}"),
            I.kpi("ATS", ats(allr), "inr",
                  f"fresh {I.inr(ats(fr)) if fr['dis'] else '—'} · repeat {I.inr(ats(rp)) if rp['dis'] else '—'}")]

    restart_rows = _funnel_rows([("first", fr), ("restart", rs), ("all", allr)])
    sections = [
        {"type": "bars", "title": "Reached-stage funnel (signup cohort, overall)", "x": "stage", "y": "reached",
         "rows": rows},
        *_rejection_sections(rej_rows, rej_daily, n),
        I.table(f"Restarted journeys — repaid a loan, then started again ({rs['n']:,} journeys)",
                [I.col("stage", "Stage", "text"), I.col("restart_n", "Restarted"), I.col("restart_pct", "% of restarted", "pct"),
                 I.col("restart_prev", "% of previous stage", "pct"), I.col("first_n", "First-time (fresh)"),
                 I.col("first_pct", "Fresh % of signups", "pct"),
                 I.col("all_n", "Overall"), I.col("all_pct", "Overall % of signups", "pct")], restart_rows,
                note="Restarted = the customer (mobile number) had already repaid and closed a loan before this journey started. "
                     "Compare their funnel with first-time customers."),
        I.table("Funnel — Fresh | Repeat | Overall",
                [I.col("stage", "Stage", "text"),
                 I.col("fresh_n", "Fresh"), I.col("fresh_pct", "Fresh % of signups", "pct"), I.col("fresh_prev", "Fresh % of prev.", "pct"),
                 I.col("repeat_n", "Repeat"), I.col("repeat_pct", "Repeat % of signups", "pct"), I.col("repeat_prev", "Repeat % of prev.", "pct"),
                 I.col("all_n", "Overall"), I.col("all_pct", "Overall % of signups", "pct"), I.col("all_prev", "Overall % of prev.", "pct")],
                rows, note="Fresh = customer had no disbursed loan when this journey started; Repeat = already had one "
                           "(customer = mobile number, same rule as the Loan MIS). A stage counts everyone who reached it "
                           "or any later stage, so each stage is ≤ the one before."),
        I.table("Funnel by lender — " + " | ".join(lnames),
                [I.col("stage", "Stage", "text")] +
                [x for L in lnames for x in (I.col(L, L), I.col(L + "_af", f"{L} % of AF paid", "pct"))], lrows,
                note="Lender = the lender the journey was routed to. Journeys without a lender yet are only in Overall, so the lender "
                     "columns start lower at Signup; read lender columns from AF paid down."),
        I.table("Turnaround of successful journeys — Fresh | Repeat | Overall",
                [I.col("step", "Step", "text"), I.col("seg", "Customers", "text"), I.col("n", "Journeys"),
                 I.col("avg", "Average", "days"), I.col("p25", "P25", "days"), I.col("p50", "Median", "days"),
                 I.col("p75", "P75", "days")], tat),
        I.table("Where journeys are now",
                [I.col("stage", "Current stage", "text"), I.col("n", "Journeys"), I.col("share", "% of cohort", "pct"),
                 I.col("median_age", "Median days in stage", "days"), I.col("oldest", "Oldest", "days")], st),
        I.table("Journey step (app) detail", [I.col("step", "current_step", "text"), I.col("n", "Journeys")], step_rows),
    ]
    return {"kpis": kpis, "sections": sections}
