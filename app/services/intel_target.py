"""Target vs Actual performance — Mis_portal_manish/intel/metrics.py:1251-1393
(target_plan, page_target) folded with the day-wise-target wrapper
(metrics.py:1575-1616) and ops.py:291-356 (daily_targets, monthly_from_rules,
target_template_csv, upload_targets).

"How much of the month's target is achieved — overall and day by day?"
Actuals are event-date counts from analytics.journey_facts; targets come
from the rules (monthly inputs) and qcm.intel_daily_targets (uploads).
"""
from __future__ import annotations

import calendar
import csv
import io
import math
from datetime import date, datetime, timedelta
from decimal import Decimal

from app.core.database import run_query
from app.repositories import intel_targets as repo
from app.services import _intel_rules as R
from app.services._sql import intel as I
from app.services.intel_period import now_ist

TARGET_METRICS = repo.TARGET_METRICS
_INPUT_KEYS = ("disb_amount", "ats", "af_to_disb_pct", "signup_to_af_pct")


def target_plan(t: dict, days_in_month: int) -> dict:
    """The target sheet chain (metrics.py:1252): amount / ATS -> count -> per
    day -> / AF→disb -> AF/day -> / signup→AF -> signups/day."""
    cnt = t["disb_amount"] / t["ats"]
    daily_disb = cnt / days_in_month
    daily_af = daily_disb / (t["af_to_disb_pct"] / 100)
    daily_sig = daily_af / (t["signup_to_af_pct"] / 100)
    return {"disb_amount": t["disb_amount"], "ats": t["ats"], "disb_count": cnt, "daily_disb": daily_disb,
            "daily_disb_amount": t["disb_amount"] / days_in_month, "af_to_disb_pct": t["af_to_disb_pct"],
            "daily_af": daily_af, "signup_to_af_pct": t["signup_to_af_pct"], "daily_signups": daily_sig}


def month_days(month: str) -> list[date]:
    y, m = int(month[:4]), int(month[5:7])
    return [date(y, m, d) for d in range(1, calendar.monthrange(y, m)[1] + 1)]


def monthly_from_rules(rules: dict, month: str) -> dict:
    """ops.monthly_from_rules (ops.py:304)."""
    t = (rules.get("targets") or {}).get(month) or {}
    if not t:
        return {}
    days = len(month_days(month))
    T = target_plan(t, days) if all(k in t for k in _INPUT_KEYS) else {}
    return {"signups": T.get("daily_signups", 0) * days, "af": T.get("daily_af", 0) * days,
            "disb_count": T.get("disb_count", 0), "disb_amount": t.get("disb_amount", 0),
            "coll_amount": float(t.get("coll_amount") or 0)}


def daily_targets(month: str, monthly: dict) -> dict:
    """ops.daily_targets (ops.py:291): {day: {metric: value, _uploaded}};
    uploaded values win, else the monthly value ÷ days."""
    days = month_days(month)
    try:
        up = repo.fetch_range(days[0], days[-1])
    except Exception:  # noqa: BLE001 — table missing = nothing uploaded
        up = []
    have = {(r["day"], r["metric"]): float(r["value"]) for r in up}
    out = {}
    for dd in days:
        out[dd] = {k: have.get((dd, k), (monthly.get(k) or 0) / len(days)) for k, _ in TARGET_METRICS}
        out[dd]["_uploaded"] = any((dd, k) in have for k, _ in TARGET_METRICS)
    return out


def _counts(f: dict, lo: date, hi: date) -> dict[date, dict]:
    """Per IST day in [lo, hi]: signups, AF payments, disbursals, disbursed ₹
    (event dates, global slicers) — metrics.py:1288-1291 / 1309-1310.

    Three range scans, one per event column, so each uses its own index
    (journey_facts_signup_idx / _af_idx / _disb_idx, migration 013). A shared
    `WITH x AS (SELECT * …)` referenced three times is materialised by
    Postgres, i.e. a full copy of the filtered facts table on every call.
    `af_paid` is `af_at IS NOT NULL` (journeys.py), so it changes no row and
    lets the partial AF index match."""
    b = I.Binder({"d0": lo.isoformat(), "d1": hi.isoformat()})
    rows = run_query(f"""
        SELECT 's' AS k, f.signup_at::date AS d, COUNT(*) AS n, 0::numeric AS amt FROM {I.FACTS} f
         WHERE {I.filters_sql(f, b)} AND {I.in_range('f.signup_at')} GROUP BY 2
        UNION ALL
        SELECT 'a', f.af_at::date, COUNT(*), 0 FROM {I.FACTS} f
         WHERE {I.filters_sql(f, b)} AND f.af_paid AND {I.in_range('f.af_at')} GROUP BY 2
        UNION ALL
        SELECT 'd', f.disbursed_at::date, COUNT(*), COALESCE(SUM(f.principal_amount), 0) FROM {I.FACTS} f
         WHERE {I.filters_sql(f, b)} AND f.disbursed AND {I.in_range('f.disbursed_at')} GROUP BY 2""", b.params)
    out: dict[date, dict] = {}
    for r_ in rows:
        o = out.setdefault(r_["d"], {"s": 0, "a": 0, "d": 0, "amt": 0.0})
        o[r_["k"]] = int(r_["n"])
        if r_["k"] == "d":
            o["amt"] = float(r_["amt"] or 0)
    return out


def _mtd_groups(f: dict, key: str, start: date, last: date) -> list[dict]:
    """Disbursals in [start, last] grouped by `key` (NULL keys dropped, as a
    pandas groupby does), plus AF payments per lender for the lender table."""
    b = I.Binder({"d0": start.isoformat(), "d1": last.isoformat()})
    rows = run_query(f"""
        SELECT f.{key} AS k, COUNT(*) AS disb, COALESCE(SUM(f.principal_amount), 0) AS amt,
               AVG(f.principal_amount) AS ats
        FROM {I.FACTS} f
        WHERE {I.filters_sql(f, b)} AND f.disbursed AND {I.in_range('f.disbursed_at')}
          AND f.{key} IS NOT NULL
        GROUP BY 1""", b.params)
    return sorted(rows, key=lambda r_: r_["k"])


def _af_by_lender(f: dict, start: date, last: date) -> dict:
    b = I.Binder({"d0": start.isoformat(), "d1": last.isoformat()})
    rows = run_query(f"""
        SELECT f.lender AS k, COUNT(*) AS n FROM {I.FACTS} f
        WHERE {I.filters_sql(f, b)} AND f.af_paid AND {I.in_range('f.af_at')} AND f.lender IS NOT NULL
        GROUP BY 1""", b.params)
    return {r_["k"]: int(r_["n"]) for r_ in rows}


def _need(item, why, how):
    return {"item": item, "why": why, "how": how}


def _col(key, label, fmt="int"):
    """Portal column spec (metrics.py:49): [key, label, fmt]. The React table
    (SectionTable) and the Excel export (export_jobs.py:92) read both shapes."""
    return [key, label, fmt]


def _kpi(label, value, fmt="int", note=""):
    """Portal kpi() (metrics.py:53): {label, value, fmt, note}, value NOT rounded
    (only NaN → None). The shared I.kpi rounds to 2 dp and adds `pending`."""
    if isinstance(value, Decimal):
        value = float(value)
    if isinstance(value, float) and math.isnan(value):
        value = None
    return {"label": label, "value": value, "fmt": fmt, "note": note}


def _as_of() -> datetime:
    """Data time for the 'as of' title: the journey-facts refresh (the portal
    shows its data build time); request time when unknown."""
    try:
        r = run_query("SELECT last_success_at FROM analytics.rollup_watermarks WHERE source = 'journey_facts'")
        if r and r[0]["last_success_at"]:
            return r[0]["last_success_at"]
    except Exception:  # noqa: BLE001
        pass
    return now_ist()


def _complete(t) -> bool:
    return bool(t) and all((t.get(k) or 0) > 0 for k in _INPUT_KEYS)


def effective_target(rules: dict, month: str) -> tuple[dict | None, str | None]:
    """The month's saved target, or — when the month has none (or only a
    collection amount) — a DEFAULT so the page still explains itself: the
    latest earlier month with a complete target, else the latest later one.
    Returns (target inputs, default_from month or None). The month's own
    collection amount, if saved, is kept on top of the default.
    Display-only: nothing is saved."""
    targets = rules.get("targets") or {}
    own = targets.get(month) or {}
    if _complete(own):
        return own, None
    done = sorted(m for m, t in targets.items() if _complete(t))
    if not done:
        return None, None
    earlier = [m for m in done if m < month]
    src = earlier[-1] if earlier else done[0]
    t = {k: targets[src][k] for k in _INPUT_KEYS}
    if targets[src].get("segments"):
        t["segments"] = [dict(x) for x in targets[src]["segments"]]
    if own.get("coll_amount"):
        t["coll_amount"] = own["coll_amount"]
    return t, src


# ── Lender × fresh/repeat targets (11-Dec-2026) ──────────────────────────────

def _segment_actuals(f: dict, start: date, last: date, today: date) -> dict:
    """{(lender, 'fresh'|'repeat'): {cnt, amt, af, cnt_full, amt_full, af_full}}
    for the month to date. Fresh / repeat = the overview's split: a disbursal
    is repeat when the customer had an earlier disbursed loan (repeat_loan,
    loan_seq > 1); an AF payment is repeat when the customer had a disbursed
    loan before paying it (repeat_af). `*_full` = completed days only
    (before today), for pace / run rate."""
    b = I.Binder({"d0": start.isoformat(), "d1": last.isoformat(), "today": today.isoformat()})
    rows = run_query(f"""
        SELECT 'd' AS k, f.lender, COALESCE(f.repeat_loan, FALSE) AS rep,
               (f.disbursed_at < %(today)s::date) AS full_day,
               COUNT(*) AS n, COALESCE(SUM(f.principal_amount), 0) AS amt
        FROM {I.FACTS} f
        WHERE {I.filters_sql(f, b)} AND f.disbursed AND {I.in_range('f.disbursed_at')}
        GROUP BY 2, 3, 4
        UNION ALL
        SELECT 'a', f.lender, COALESCE(f.repeat_af, FALSE), (f.af_at < %(today)s::date), COUNT(*), 0
        FROM {I.FACTS} f
        WHERE {I.filters_sql(f, b)} AND f.af_paid AND {I.in_range('f.af_at')}
        GROUP BY 2, 3, 4""", b.params)
    out: dict = {}
    for r_ in rows:
        o = out.setdefault((r_["lender"], "repeat" if r_["rep"] else "fresh"),
                           {"cnt": 0, "amt": 0.0, "af": 0, "cnt_full": 0, "amt_full": 0.0, "af_full": 0})
        n, amt = int(r_["n"]), float(r_["amt"] or 0)
        if r_["k"] == "d":
            o["cnt"] += n
            o["amt"] += amt
            if r_["full_day"]:
                o["cnt_full"] += n
                o["amt_full"] += amt
        else:
            o["af"] += n
            if r_["full_day"]:
                o["af_full"] += n
    return out


def _seg_metrics(row: dict, tgt: dict, act: dict, dim: int, nfull: int, rem_days: int) -> dict:
    """target / actual / achieved % / vs pace % / needed per remaining day /
    projected month end, per metric (same formulas as the overall table:
    pace and run rate on completed days, need = (target − completed) ÷
    remaining days incl. today)."""
    r = I.r
    for key, a_key in (("cnt", "disb_count"), ("amt", "disb_amount"), ("af", "af")):
        t = tgt.get(a_key)
        a, a_full = act[key], act[f"{key}_full"]
        row[f"t_{key}"] = t
        row[f"a_{key}"] = a
        row[f"ach_{key}"] = r(a, t) if t else None
        row[f"pace_{key}"] = r(a_full, t / dim * nfull) if t and nfull else None
        row[f"need_{key}"] = (max(0.0, t - a_full) / rem_days) if t is not None and rem_days else None
        row[f"proj_{key}"] = (a_full + a_full / nfull * (dim - nfull)) if nfull else None
    return row


def segment_table(f: dict, t: dict, start: date, last: date, today: date, dim: int, nfull: int,
                  rem_days: int) -> tuple[list[dict], dict]:
    """Rows per lender × customer type (targets ∪ actuals) and the total row.
    The total's targets / actuals / needed / projected are the SUM of the rows
    (a lender × type with actuals but no target is listed so the parts add
    up to the month's actuals); its % columns are recomputed from the sums."""
    segs = t.get("segments") or []
    act = _segment_actuals(f, start, last, today)
    tg = {(R.canonical_lender(x["lender"]), x["ctype"]): x for x in segs}
    zero = {"cnt": 0, "amt": 0.0, "af": 0, "cnt_full": 0, "amt_full": 0.0, "af_full": 0}
    keys = sorted(set(tg) | set(act), key=lambda k: (k[0] is None, str(k[0]), k[1]))
    rows = []
    for k in keys:
        row = {"lender": I.lender_name(k[0]), "ctype": k[1].capitalize(), "has_target": k in tg}
        rows.append(_seg_metrics(row, tg.get(k, {}), act.get(k, zero), dim, nfull, rem_days))
    tot = {"lender": "Total", "ctype": "", "total": True}
    for key in ("cnt", "amt", "af"):
        for pre in ("t_", "a_", "need_", "proj_"):
            vals = [x[pre + key] for x in rows if x[pre + key] is not None]
            tot[pre + key] = sum(vals) if vals else None
        full = sum(act.get(k, zero)[f"{key}_full"] for k in keys)
        tt = tot["t_" + key]
        tot["ach_" + key] = I.r(tot["a_" + key], tt) if tt else None
        tot["pace_" + key] = I.r(full, tt / dim * nfull) if tt and nfull else None
    return rows, tot


SEGMENT_COLS = [("lender", "Lender", "text"), ("ctype", "Customer", "text"),
                ("t_cnt", "Target disb."), ("a_cnt", "MTD disb."), ("ach_cnt", "Ach %", "pct"),
                ("pace_cnt", "vs pace %", "pct"), ("need_cnt", "Needed / day", "auto"), ("proj_cnt", "Projected"),
                ("t_amt", "Target ₹", "inr"), ("a_amt", "MTD ₹", "inr"), ("ach_amt", "Ach %", "pct"),
                ("pace_amt", "vs pace %", "pct"), ("need_amt", "Needed ₹ / day", "inr"), ("proj_amt", "Projected ₹", "inr"),
                ("t_af", "Target AF"), ("a_af", "MTD AF"), ("ach_af", "Ach %", "pct"), ("pace_af", "vs pace %", "pct"),
                ("need_af", "Needed AF / day", "auto"), ("proj_af", "Projected AF")]


def default_note_seg(default_from: str | None) -> str:
    return " (default target — not saved for this month)" if default_from else ""


def page(f: dict) -> dict:
    rules = R.current()
    now = now_ist()
    today = now.date()
    month = (f.get("month") or today.strftime("%Y-%m"))[:7]
    days_list = month_days(month)
    start, end = days_list[0], days_list[-1]
    dim = len(days_list)
    m_label = start.strftime("%B %Y")
    t, default_from = effective_target(rules, month)
    col, r = _col, I.r
    if default_from:
        # every downstream use of the rules (monthly split for day-wise targets) sees the default
        rules = {**rules, "targets": {**(rules.get("targets") or {}), month: t}}
        d_label = date.fromisoformat(default_from + "-01").strftime("%B %Y")

    if not t:
        return {"month": month, "has_target": False, "kpis": [],
                "sections": [I.table(f"No target set for {m_label}", [col("x", "", "text")], [],
                                     empty="Enter the month's target above and press Save target.")],
                "needs": [_need("Monthly target", "the page has nothing to compare against",
                                "enter Target ₹, ATS and the two ratios above and Save, or upload a day-wise target file")]}

    T = target_plan(t, dim)
    last = min(today, end)
    e3 = min(today, end + timedelta(days=1)) - timedelta(days=1)
    s3 = min(today, end + timedelta(days=1)) - timedelta(days=3)
    lo, hi = min(start, s3), max(last, e3, start)
    C = _counts(f, lo, hi)

    days, cum_amt, cum_cnt = [], 0.0, 0.0
    for i, day in enumerate(days_list):
        is_future, is_today = day > today, day == today
        tgt_amt_cum = T["daily_disb_amount"] * (i + 1)
        row = {"date": day.strftime("%a %d %b"), "t_signups": T["daily_signups"], "t_af": T["daily_af"],
               "t_disb": T["daily_disb"], "t_amt": T["daily_disb_amount"], "t_cum_amt": tgt_amt_cum}
        if not is_future:
            c = C.get(day, {"s": 0, "a": 0, "d": 0, "amt": 0.0})
            sg, af, dc, amt = c["s"], c["a"], c["d"], c["amt"]
            cum_amt += amt
            cum_cnt += dc
            row.update({"signups": sg, "signups_ach": r(sg, T["daily_signups"]), "af": af, "af_ach": r(af, T["daily_af"]),
                        "disb": dc, "disb_ach": r(dc, T["daily_disb"]), "amt": amt,
                        "amt_ach": r(amt, T["daily_disb_amount"]), "ats": amt / dc if dc else None,
                        "af_to_disb": r(dc, af), "signup_to_af": r(af, sg), "cum_amt": cum_amt,
                        "cum_ach": r(cum_amt, tgt_amt_cum),
                        "status": ("running" if is_today else "met" if amt >= T["daily_disb_amount"] else "short")})
        else:
            row["status"] = "upcoming"
        days.append(row)

    done = [x for x in days if x["status"] != "upcoming"]
    A = {"amt": sum(x["amt"] for x in done), "cnt": sum(x["disb"] for x in done),
         "af": sum(x["af"] for x in done), "sig": sum(x["signups"] for x in done)}
    full = [x for x in done if x["status"] != "running"]
    nf = max(len(full), 1)
    c3 = {"disb": 0, "af": 0, "signups": 0}
    d_ = s3
    while d_ <= e3:
        c = C.get(d_)
        if c:
            c3["disb"] += c["d"]
            c3["af"] += c["a"]
            c3["signups"] += c["s"]
        d_ += timedelta(days=1)
    r3 = lambda a, b: r(c3[a], c3[b])  # noqa: E731
    ats = A["amt"] / A["cnt"] if A["cnt"] else None
    rem_days = dim if today < start else 0 if today > end else (end - today).days + 1
    full_amt = sum(x["amt"] for x in full)
    left_amt = max(0.0, T["disb_amount"] - full_amt)
    need_amt_day = left_amt / rem_days if rem_days else None
    need_cnt_day = (need_amt_day / (ats or T["ats"])) if need_amt_day is not None else None
    run_rate = (full_amt / len(full)) if full else None
    projected = (full_amt + (run_rate or 0) * (dim - len(full))) if full else None
    pace = T["daily_disb_amount"] * len(full)
    full_disb = sum(x["disb"] for x in full)
    full_af = sum(x["af"] for x in full)
    full_sig = sum(x["signups"] for x in full)
    overall = [
        {"metric": "MTD disbursal amount ₹", "target": T["disb_amount"], "actual": A["amt"],
         "ach": r(A["amt"], T["disb_amount"]), "pace": r(full_amt, pace), "need": need_amt_day, "fmt": "inr"},
        {"metric": "ATS ₹", "target": T["ats"], "actual": ats, "ach": r(ats or 0, T["ats"]) if ats else None,
         "pace": None, "need": None, "fmt": "inr"},
        {"metric": "MTD disbursal count", "target": T["disb_count"], "actual": A["cnt"],
         "ach": r(A["cnt"], T["disb_count"]), "pace": r(full_disb, T["daily_disb"] * len(full)),
         "need": need_cnt_day, "fmt": "int"},
        {"metric": "Daily disbursal count (avg)", "target": T["daily_disb"],
         "actual": full_disb / nf if full else None,
         "ach": r(full_disb / nf, T["daily_disb"]) if full else None, "pace": None, "need": need_cnt_day, "fmt": "int"},
        {"metric": "AF → disbursal ratio % (last 3 days)", "target": T["af_to_disb_pct"], "actual": r3("disb", "af"),
         "ach": None, "pace": None, "need": None, "fmt": "pct", "note": f"MTD {r(A['cnt'], A['af']) or 0:.2f}%"},
        {"metric": "Daily AF (avg)", "target": T["daily_af"], "actual": full_af / nf if full else None,
         "ach": r(full_af / nf, T["daily_af"]) if full else None, "pace": None,
         "need": (need_cnt_day / ((r3("disb", "af") or T["af_to_disb_pct"]) / 100)) if need_cnt_day else None,
         "fmt": "int"},
        {"metric": "Signup → AF ratio % (last 3 days)", "target": T["signup_to_af_pct"], "actual": r3("af", "signups"),
         "ach": None, "pace": None, "need": None, "fmt": "pct", "note": f"MTD {r(A['af'], A['sig']) or 0:.2f}%"},
        {"metric": "Daily signups (avg)", "target": T["daily_signups"], "actual": full_sig / nf if full else None,
         "ach": r(full_sig / nf, T["daily_signups"]) if full else None, "pace": None, "need": None, "fmt": "int"},
    ]
    for x in overall:
        if x["fmt"] == "pct" and x["actual"] is not None:
            x["ach"] = None
            x["gap_pp"] = x["actual"] - x["target"]

    af_l = _af_by_lender(f, start, last)
    by_l = []
    for g in _mtd_groups(f, "lender", start, last):
        amt = float(g["amt"] or 0)
        by_l.append({"name": I.lender_name(g["k"]), "disb": int(g["disb"]), "amt": amt, "share": r(amt, A["amt"]),
                     "ats": float(g["ats"]) if g["ats"] is not None else None, "af": af_l.get(g["k"], 0),
                     "af_disb": r(int(g["disb"]), af_l.get(g["k"], 0))})
    by_l.append({"name": "Overall", "disb": A["cnt"], "amt": A["amt"], "share": 100.0 if A["amt"] else None,
                 "ats": ats, "af": A["af"], "af_disb": r(A["cnt"], A["af"])})
    by_c = []
    for g in _mtd_groups(f, I.dim_col(f), start, last):
        amt = float(g["amt"] or 0)
        by_c.append({"name": g["k"], "disb": int(g["disb"]), "amt": amt, "share": r(amt, A["amt"]),
                     "ats": float(g["ats"]) if g["ats"] is not None else None})

    seg_section = None
    if t.get("segments"):
        seg_rows, seg_tot = segment_table(f, t, start, last, today, dim, len(full), rem_days)
        seg_section = I.table(
            f"Lender × fresh / repeat — {m_label} target vs actual{default_note_seg(default_from)}",
            [col(*c) for c in SEGMENT_COLS], seg_rows, total=I.clean([seg_tot])[0],
            note="Fresh / repeat = the overview's split: a disbursal is repeat when the customer already had a "
                 "disbursed loan (loan sequence > 1); an AF payment is repeat when the customer had a disbursed loan "
                 "before paying it. Rows without a target show actuals only, so the parts add up to the month's "
                 "actuals. Totals = sum of the rows (needed / day = sum of each row's shortfall); the overall target "
                 "above = the sum of these targets. Pace and projection use completed days (today is still running).")

    # The chart is built before the day-wise override, exactly like the portal
    # (its base page draws it; the wrapper only edits the daily table afterwards).
    chart = [{"day": x["date"][4:], "target": x["t_cum_amt"] / 1e5,
              "actual": (x["cum_amt"] / 1e5) if x.get("cum_amt") is not None else None} for x in days]

    # ── day-wise targets (wrapper, metrics.py:1575-1616)
    daily_cols = [col("date", "Day", "text"), col("status", "Status", "status"),
                  col("signups", "Journeys started"), col("t_signups", "Target"), col("signups_ach", "Ach %", "pct"),
                  col("af", "AF paid"), col("t_af", "Target"), col("af_ach", "Ach %", "pct"),
                  col("disb", "Disbursed"), col("t_disb", "Target"), col("disb_ach", "Ach %", "pct"),
                  col("amt", "Disb ₹", "inr"), col("t_amt", "Target ₹", "inr"), col("amt_ach", "Ach %", "pct"),
                  col("ats", "ATS ₹", "inr"), col("af_to_disb", "AF→disb %", "pct"),
                  col("signup_to_af", "Signup→AF %", "pct"),
                  col("cum_amt", "Cumulative ₹", "inr"), col("t_cum_amt", "Cumulative target ₹", "inr"),
                  col("cum_ach", "Cum. ach %", "pct")]
    daily_note = ("Event dates (IST): signups, AF payments and disbursals counted on the day they happened. "
                  "Disb ₹ = loan amount disbursed.")
    # The portal's wrapper edits the daily table AFTER the base page has run
    # _clean() on it (metrics.py:1387 → 1590-1611): overridden targets stay
    # unrounded and the met/short re-check uses the cleaned (2 dp) actuals.
    # Same order here: clean the rows first, then apply the uploads.
    days = I.clean(days)
    DT = daily_targets(month, monthly_from_rules(rules, month))
    if DT and any(v["_uploaded"] for v in DT.values()):
        dmap = {k.strftime("%a %d %b"): v for k, v in DT.items()}
        cum_t = cum_a = 0.0
        for x in days:
            v = dmap.get(x["date"])
            if not v:
                continue
            x["t_signups"], x["t_af"], x["t_disb"], x["t_amt"] = v["signups"], v["af"], v["disb_count"], v["disb_amount"]
            cum_t += v["disb_amount"]
            x["t_cum_amt"] = cum_t
            x["src"] = "uploaded" if v["_uploaded"] else "monthly ÷ days"
            if x.get("amt") is not None:
                cum_a += x["amt"]
                x["signups_ach"], x["af_ach"] = r(x["signups"], v["signups"]), r(x["af"], v["af"])
                x["disb_ach"], x["amt_ach"] = r(x["disb"], v["disb_count"]), r(x["amt"], v["disb_amount"])
                x["cum_ach"] = r(cum_a, cum_t)
                if x.get("status") in ("met", "short"):
                    x["status"] = "met" if x["amt"] >= v["disb_amount"] else "short"
        daily_cols = daily_cols + [col("src", "Target source", "text")]
        daily_note += " Day-wise targets: uploaded file where present, else the monthly target split equally."

    lacs = lambda v: f"₹{v / 1e5:,.2f} L"  # noqa: E731
    needs = []
    if default_from:
        needs.append(_need(f"{m_label} target",
                           f"no target is saved for {m_label}, so {d_label}'s target is shown as a default",
                           "check the values above and press Save target to keep them (or change them) for this month"))
    if not (rules.get("targets") or {}).get(month, {}).get("coll_amount"):
        needs.append(_need("Monthly collection target", "collection target vs actual (Servicing & collections) stays empty",
                           "enter 'Collection ₹' above and Save, or upload day-wise targets with the coll_amount column"))
    as_of = _as_of()
    default_note = f" (default: {d_label}'s target — not saved for {m_label})" if default_from else ""
    return {
        "month": month, "has_target": True, "target_inputs": t, "plan": T,
        "target_segments": t.get("segments") or [],
        "target_default": ({"from": default_from, "label": d_label} if default_from else None),
        "kpis": [
            _kpi("MTD disbursed", A["amt"], "inr",
                  f"{r(A['amt'], T['disb_amount']) or 0:.1f}% of {lacs(T['disb_amount'])} target"),
            _kpi("vs pace to date", r(full_amt, pace), "pct",
                  f"{len(full)} full days: {lacs(full_amt)} vs {lacs(pace)} expected"),
            _kpi("Needed per remaining day", need_amt_day, "inr", f"≈ {need_cnt_day or 0:,.0f} loans/day for {rem_days} days"),
            _kpi("Projected month end", projected, "inr",
                  f"at current run rate {lacs(run_rate or 0)}/day → {r(projected or 0, T['disb_amount']) or 0:.0f}% of target"),
            _kpi("MTD disbursals", A["cnt"], note=f"target {T['disb_count']:,.0f}"),
            _kpi("MTD AF payments", A["af"], note=f"target {T['daily_af'] * dim:,.0f} for the month"),
            _kpi("MTD signups", A["sig"], note=f"target {T['daily_signups'] * dim:,.0f} for the month"),
            _kpi("ATS MTD", ats, "inr", f"target ₹{T['ats']:,.0f}")],
        "sections": [
            I.table(f"Overall — {m_label} target vs actual (as of {as_of.strftime('%d %b %H:%M')}){default_note}",
                    [col("metric", "Metric", "text"), col("target", "Target", "auto"), col("actual", "Actual", "auto"),
                     col("ach", "Achieved %", "pct"), col("pace", "vs pace to date %", "pct"), col("gap_pp", "Gap (pp)", "pp"),
                     col("need", "Needed / remaining day", "auto"), col("note", "", "text")], overall,
                    note="Target chain = your sheet: amount ÷ ATS = count; ÷ days in month = daily disbursals; ÷ AF→disb % = "
                         "daily AF; ÷ signup→AF % = daily signups. Ratios on actuals = same-day events over the last 3 complete "
                         "days (disbursals ÷ AF payments; AF payments ÷ signups). 'vs pace' compares completed days only; "
                         "today is still running."),
            {"type": "lines", "title": "Cumulative disbursal ₹ (lakh): actual vs target", "x": "day",   # metrics.py:1378
             "series": [["target", "Target (cumulative)"], ["actual", "Actual (cumulative)"]], "rows": I.clean(chart)},
            {**I.table("Daily — target vs actual", daily_cols, [], ach=True, note=daily_note), "rows": days},
            *([seg_section] if seg_section else []),
            I.table("MTD by lender — " + " | ".join(x["name"] for x in by_l),
                    [col("name", "Lender", "text"), col("af", "AF paid"), col("disb", "Disbursed"),
                     col("af_disb", "AF→disb. %", "pct"), col("amt", "Amount ₹", "inr"),
                     col("share", "% of MTD ₹", "pct"), col("ats", "ATS ₹", "inr")], by_l),
            I.table(f"MTD disbursals by {f.get('dim_label', 'Channel')}",
                    [col("name", f.get("dim_label", "Channel"), "text"), col("disb", "Disbursed"),
                     col("amt", "Amount ₹", "inr"), col("share", "% of MTD ₹", "pct"), col("ats", "ATS ₹", "inr")],
                    sorted(by_c, key=lambda x: -x["amt"]), link="channel"),
        ],
        "needs": needs,
    }


# ── template / upload / clear (ops.py:314-356) ───────────────────────────────

def template_csv(month: str) -> tuple[str, str]:
    rules = R.current()
    t, default_from = effective_target(rules, month)
    if default_from:   # same default as the page shows (display only)
        rules = {**rules, "targets": {**(rules.get("targets") or {}), month: t}}
    DT = daily_targets(month, monthly_from_rules(rules, month))
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(["date"] + [k for k, _ in TARGET_METRICS])
    for dd, v in DT.items():
        w.writerow([dd.strftime("%Y-%m-%d")] + [round(v[k], 2) for k, _ in TARGET_METRICS])
    return "﻿" + buf.getvalue(), f"QM_daily_targets_{date.fromisoformat(month + '-01').strftime('%b%Y')}.csv"


def _parse_date(s: str) -> date | None:
    s = (s or "").strip()
    if not s:
        return None
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        pass
    for fmt in ("%m/%d/%Y", "%d %b %Y", "%d-%b-%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def _read_head_rows(data: bytes) -> tuple[list[str], list[dict]]:
    """CSV (utf-8 / BOM) or .xlsx (first sheet) → (headers, rows of strings),
    headers lower-cased and trimmed (ops._read_table + upload_targets:328)."""
    if data[:2] == b"PK":
        from openpyxl import load_workbook
        ws = load_workbook(io.BytesIO(data), read_only=True, data_only=True).worksheets[0]
        it = ws.iter_rows(values_only=True)
        head = [str(h or "").strip().lower() for h in next(it, [])]
        rows = []
        for vals in it:
            rows.append({h: ("" if v is None else (v.date().isoformat() if isinstance(v, datetime) else str(v)))
                         for h, v in zip(head, vals)})
        return head, rows
    txt = data.decode("utf-8-sig", errors="replace")
    rd = csv.DictReader(io.StringIO(txt))
    rows = [{(k or "").strip().lower(): (v or "") for k, v in row.items()} for row in rd]
    return [(h or "").strip().lower() for h in (rd.fieldnames or [])], rows


def read_table(data: bytes) -> list[dict]:
    return _read_head_rows(data)[1]


def upload(data: bytes, who: str | None) -> dict:
    """ops.upload_targets: upsert every non-blank metric cell; bad dates skipped.
    Same checks, same order as the portal: no 'date' column → that message;
    a 'date' column with no parseable date (incl. a header-only file) →
    'no valid dates found'."""
    head, rows = _read_head_rows(data)
    if "date" not in head:
        raise ValueError("first column must be 'date' (YYYY-MM-DD) — download the format to see it")
    parsed = [(_parse_date(r_.get("date")), r_) for r_ in rows]
    bad = sum(1 for d, _ in parsed if d is None)
    good = [(d, r_) for d, r_ in parsed if d is not None]
    if not good:
        raise ValueError("no valid dates found")
    values = []
    for d, r_ in good:
        for k, _ in TARGET_METRICS:
            v = str(r_.get(k, "")).strip()
            if v and v.lower() != "nan":
                values.append((d, k, float(v)))
    dmin, dmax = min(d for d, _ in good), max(d for d, _ in good)
    n = repo.upsert(values, who, dmin.strftime("%Y-%m"), f"{bad} rows with bad dates skipped")
    return {"days": len({d for d, _ in good}), "values": n, "bad_dates": bad,
            "from": dmin.strftime("%d %b %Y"), "to": dmax.strftime("%d %b %Y")}


def clear(month: str) -> int:
    days = month_days(month)
    return repo.clear(days[0], days[-1])
