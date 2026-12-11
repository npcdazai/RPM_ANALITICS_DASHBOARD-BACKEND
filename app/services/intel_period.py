"""Period comparison pages (daily / monthly / quarterly / yearly) —
Mis_portal_manish/intel/metrics.py:944-1108 (KPI_LIST, _delta, _followup,
page_period).

Every measure is the portal's event-basis agg() over analytics.journey_facts.
All the ranges a page needs (current, comparison, history) are aggregated in
ONE statement: `multi_agg` repeats the agg() select list once per range with
range-specific bound parameters over a single scan of the union window.

"now" is the request time in IST (the portal uses its data build time, at
most 15 minutes earlier).
"""
from __future__ import annotations

import calendar
import re
from datetime import date, datetime, timedelta, timezone

from app.core.database import run_query
from app.services import _intel_rules as R
from app.services._sql import intel as I

IST = timezone(timedelta(hours=5, minutes=30))

# metrics.py:945-952
KPI_LIST = [("signups", "Signups", "int"), ("leads_per_day", "Avg leads / day", "int"), ("af_paid", "AF payments", "int"),
            ("af_amount", "AF collections ₹", "inr"), ("avg_af", "Avg AF paid ₹", "inr"), ("eligible_af", "Partner-eligible AF", "int"),
            ("late_af", "Late partner AF", "int"), ("partner_share", "Partner AF share ₹", "inr"), ("af_retained", "AF retained ₹", "inr"),
            ("submitted", "Sent to lender", "int"), ("approved", "Lender approvals", "int"), ("lender_rejected", "Lender rejections", "int"),
            ("screening_exit", "QM screening exits", "int"), ("disbursed", "Disbursals", "int"), ("principal", "Lender principal ₹", "inr"),
            ("avg_ticket", "ATS ₹", "inr"), ("ats_new", "ATS fresh ₹", "inr"), ("ats_repeat", "ATS repeat ₹", "inr"),
            ("af_to_disb_period", "AF paid → disbursed %", "pct"), ("qm_commission", "QM commission ₹", "inr"), ("revenue", "Revenue ₹", "inr"),
            ("whatsapp_cost", "WhatsApp cost ₹", "inr"), ("contribution", "Direct contribution ₹", "inr")]


# ── date helpers (pandas offsets reimplemented) ──────────────────────────────

def now_ist() -> datetime:
    return datetime.now(IST)


def data_now() -> datetime:
    """The portal's `now = d["built_at"]` (metrics.py:978): the journey-facts
    build time in IST, not the wall clock. Default day / month / quarter /
    year and follow-up maturity are anchored to the data, so a rollup that is
    behind (or a request just after IST midnight) does not default the page
    to a day with no data yet and show all-zero KPIs. Request time when the
    watermark is unknown."""
    try:
        r = run_query("SELECT last_success_at FROM analytics.rollup_watermarks WHERE source = 'journey_facts'")
        t = r[0]["last_success_at"] if r else None
    except Exception:  # noqa: BLE001
        t = None
    if t is None:
        return now_ist()
    t = t.replace(tzinfo=timezone.utc) if t.tzinfo is None else t
    return min(t.astimezone(IST), now_ist())


def add_months(d: date, n: int) -> date:
    """pd.DateOffset(months=n): day clamped to the target month's length."""
    y, m = divmod(d.month - 1 + n, 12)
    y, m = d.year + y, m + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def add_years(d: date, n: int) -> date:
    return add_months(d, 12 * n)


def month_start(d: date) -> date:
    return d.replace(day=1)


def month_end(d: date) -> date:
    return d.replace(day=calendar.monthrange(d.year, d.month)[1])


def fy_quarter(d: date) -> tuple[date, date, int, int]:
    """Financial-year quarter (Q-MAR) of `d`: (start, end, quarter no., qyear)
    where qyear is the FY end year (pandas Period('Q-MAR').qyear)."""
    fy_start_year = d.year if d.month >= 4 else d.year - 1
    qn = (d.month - 4) % 12 // 3 + 1
    sm = add_months(date(fy_start_year, 4, 1), 3 * (qn - 1))
    return sm, month_end(add_months(sm, 2)), qn, fy_start_year + 1


def qlab(start: date) -> str:
    s, e, qn, qy = fy_quarter(start)
    return f"Q{qn} FY{str(qy - 1)[2:]}-{str(qy)[2:]} ({s.strftime('%b')}–{e.strftime('%b %Y')})"


def delta(cur, prev):
    """_delta (metrics.py:955)."""
    if cur is None or prev is None:
        return None, None
    ab = cur - prev
    rel = None if prev <= 0 else 100.0 * ab / prev
    return ab, rel


def fmt_range(p: tuple[date, date]) -> str:
    return p[0].strftime("%d %b %Y") + ("" if p[0] == p[1] else " – " + p[1].strftime("%d %b %Y"))


# ── multi-range agg ──────────────────────────────────────────────────────────

_ALIAS = re.compile(r"\bAS (\w+)")


TOTAL = object()   # key of the overall row when multi_agg(..., with_total=True)


def multi_agg(f: dict, rules: dict, ranges: list[tuple[date, date]], *, group: str | None = None,
              lender_filter: bool = True, channel_filter: bool = True, with_total: bool = False) -> dict:
    """Event-basis agg rows for several [d0, d1] ranges in one scan.

    Returns {group_value: [row_for_range_0, row_for_range_1, ...]} (group
    None → key None). Rows are raw aggregate rows for I.finish_agg. Empty
    ranges (end < start) aggregate to zero.

    `with_total` (with `group`): also return the ungrouped total under key
    TOTAL from the SAME scan — GROUP BY GROUPING SETS ((group), ()) — instead
    of a second identical statement without GROUP BY. Same aggregate
    expressions over the same rows, so the values are identical (a NULL
    group value and the total row are told apart by GROUPING())."""
    if not ranges:
        return {}
    lo = min(r[0] for r in ranges)
    hi = max(r[1] for r in ranges)
    b = I.Binder({"d0": lo.isoformat(), "d1": max(hi, lo).isoformat()})
    sel = []
    for i, (a, z) in enumerate(ranges):
        b.params[f"ra{i}"], b.params[f"rz{i}"] = a.isoformat(), z.isoformat()
        s = I.agg_select("event").replace("%(d0)s", f"%(ra{i})s").replace("%(d1)s", f"%(rz{i})s")
        sel.append(_ALIAS.sub(lambda m, i=i: f"AS r{i}__{m.group(1)}", s))
    cte = I.enriched_cte(f, rules, b, lender_filter=lender_filter, channel_filter=channel_filter,
                         where=I.window_sql("event"))
    total = bool(group and with_total)
    gsel = f"{group} AS _key, " if group else ""
    if total:
        gsel += f"GROUPING({group}) AS _total, "
        gby = f" GROUP BY GROUPING SETS (({group}), ())"
    else:
        gby = " GROUP BY 1" if group else ""
    rows = run_query(f"WITH {cte} SELECT {gsel}{', '.join(sel)} FROM _e{gby}", b.params)
    out = {}
    for row in rows:
        per = [{} for _ in ranges]
        for k, v in row.items():
            if k.startswith("r") and "__" in k:
                idx, name = k[1:].split("__", 1)
                per[int(idx)][name] = v
        if total and row.get("_total"):
            out[TOTAL] = per
        else:
            out[row.get("_key") if group else None] = per
    if total and TOTAL not in out:          # no rows at all: same as an empty ungrouped agg
        out[TOTAL] = [{} for _ in ranges]
    return out


def finish(row: dict | None, rng: tuple[date, date], rules=None, wa: float = 0.0) -> dict:
    return I.finish_agg(row or {}, rng[0].isoformat(), rng[1].isoformat(), rules, wa)


def wa_cost_for(cost_rows: list[dict], rng: tuple[date, date]) -> float:
    total = 0.0
    for c in cost_rows:
        d = c["date"] if isinstance(c["date"], date) else date.fromisoformat(str(c["date"])[:10])
        if rng[0] <= d <= rng[1]:
            total += float(c["cost"] or 0)
    return total


def first_signup_day(f: dict) -> date | None:
    b = I.Binder()
    row = run_query(f"SELECT MIN(f.signup_at)::date AS d FROM {I.FACTS} f WHERE {I.filters_sql(f, b)}", b.params)
    return row[0]["d"] if row else None


def followup(f: dict, d0: date, d1: date, now: datetime, w: int) -> list[tuple]:
    """_followup (metrics.py:963-971): conversion within w days of journeys
    that have had w days to mature."""
    b = I.Binder({"d0": d0.isoformat(), "d1": d1.isoformat(), "now": now, "w": int(w)})
    win = "make_interval(days => %(w)s)"
    row = run_query(f"""
        SELECT
          COUNT(*) FILTER (WHERE {I.in_range('signup_at')} AND signup_at + {win} <= %(now)s) AS ns,
          COUNT(*) FILTER (WHERE {I.in_range('signup_at')} AND signup_at + {win} <= %(now)s
                             AND af_paid AND af_at <= signup_at + {win}) AS n1,
          COUNT(*) FILTER (WHERE {I.in_range('af_at')} AND af_at + {win} <= %(now)s) AS na,
          COUNT(*) FILTER (WHERE {I.in_range('af_at')} AND af_at + {win} <= %(now)s
                             AND disbursed AND disbursed_at <= af_at + {win}) AS n2,
          COUNT(*) FILTER (WHERE {I.in_range('submitted_at')} AND submitted_at + {win} <= %(now)s) AS nb,
          COUNT(*) FILTER (WHERE {I.in_range('submitted_at')} AND submitted_at + {win} <= %(now)s
                             AND disbursed AND disbursed_at <= submitted_at + {win}) AS n3
        FROM {I.FACTS} f WHERE {I.filters_sql(f, b)}""", b.params)[0]
    return [(f"Signup → AF within {w} d", I.r(row["n1"], row["ns"]), int(row["ns"])),
            (f"AF → disbursal within {w} d", I.r(row["n2"], row["na"]), int(row["na"])),
            (f"Sent → disbursal within {w} d", I.r(row["n3"], row["nb"]), int(row["nb"]))]


def _daily_event_aggregate(
    f: dict, rules: dict, ranges: list[tuple[date, date]], *, group: str | None = None,
    lender_filter: bool = True, channel_filter: bool = True,
) -> dict[tuple[str | None, date], dict]:
    """Sargable daily event rollup for the DoD / WoW page.

    Keep each event's date predicate in its own UNION branch so PostgreSQL can
    use the corresponding event-date index. A single OR across every timestamp
    in journey_facts made even a two-day comparison take over a minute.
    """
    if not ranges:
        return {}
    if group not in (None, "channel", "campaign_family", "lender"):
        raise ValueError("unsupported daily group")

    lo = min(start for start, _ in ranges)
    hi = max(end for _, end in ranges)
    b = I.Binder({"d0": lo.isoformat(), "d1": hi.isoformat()})
    where_filters = I.filters_sql(f, b, "f", lender=lender_filter, channel=channel_filter)
    group_expr = f"f.{group}" if group else "NULL::text"
    direct_param = b([str(x) for x in (rules.get("direct_channels") or [])] or ["__none__"])
    is_direct = f"(f.utm_source = ANY({direct_param}::text[]) OR f.channel = ANY({direct_param}::text[]))"
    share, share_window = I._share_exprs(rules, b, "f")
    af_lag = "(f.af_at - f.signup_at)"
    af_window = f"make_interval(secs => {share_window} * 86400)"
    af_eligible = f"(NOT {is_direct} AND {af_lag} <= {af_window})"
    af_late = f"(NOT {is_direct} AND NOT COALESCE({af_lag} <= {af_window}, FALSE))"
    partner_share = f"CASE WHEN {af_eligible} THEN ROUND(COALESCE(f.af_amount, 0) * ({share}), 2) ELSE 0 END"
    client_share, _settle_days = I._lender_exprs(rules, b, "f")
    gst = b(1 + float(rules.get("gst_pct", 18.0)) / 100.0)
    qm_commission = f"ROUND((COALESCE(f.processing_fee, 0) - COALESCE(f.principal_amount, 0) * ({client_share})) / {gst}, 2)"

    metric_types = {
        "signups": "bigint", "af_paid": "bigint", "af_amount": "numeric",
        "eligible_af": "bigint", "late_af": "bigint", "partner_share": "numeric",
        "af_retained": "numeric", "submitted": "bigint", "approved": "bigint",
        "lender_rejected": "bigint", "screening_exit": "bigint", "disbursed": "bigint",
        "new_disb": "bigint", "repeat_disb": "bigint", "principal": "numeric",
        "new_amt": "numeric", "repeat_amt": "numeric", "pf": "numeric",
        "qm_commission": "numeric",
    }

    def branch(day_col: str, condition: str, values: dict[str, str]) -> str:
        select = [f"{group_expr} AS _group", f"{day_col}::date AS day"]
        for key, sql_type in metric_types.items():
            select.append(f"{values.get(key, f'0::{sql_type}')} AS {key}")
        return (f"SELECT {', '.join(select)} FROM {I.FACTS} f "
                f"WHERE {where_filters} AND ({condition}) GROUP BY 1, 2")

    branches = [
        branch("f.signup_at", I.in_range("f.signup_at"), {"signups": "COUNT(*)"}),
        branch("f.af_at", f"f.af_paid AND {I.in_range('f.af_at')}", {
            "af_paid": "COUNT(*)", "af_amount": "COALESCE(SUM(f.af_amount), 0)",
            "eligible_af": f"COUNT(*) FILTER (WHERE {af_eligible})",
            "late_af": f"COUNT(*) FILTER (WHERE {af_late})",
            "partner_share": f"COALESCE(SUM({partner_share}), 0)",
            "af_retained": f"COALESCE(SUM(COALESCE(f.af_amount, 0) - ({partner_share})), 0)",
        }),
        branch("f.submitted_at", f"f.submitted AND {I.in_range('f.submitted_at')}", {"submitted": "COUNT(*)"}),
        branch("f.approved_at", f"f.approved AND {I.in_range('f.approved_at')}", {"approved": "COUNT(*)"}),
        branch("COALESCE(f.lender_rejected_at, f.last_activity_at)",
               f"f.lender_rejected AND {I.in_range('COALESCE(f.lender_rejected_at, f.last_activity_at)')}",
               {"lender_rejected": "COUNT(*)"}),
        branch("f.last_activity_at", f"f.screening_exit AND {I.in_range('f.last_activity_at')}",
               {"screening_exit": "COUNT(*)"}),
        branch("f.disbursed_at", f"f.disbursed AND {I.in_range('f.disbursed_at')}", {
            "disbursed": "COUNT(*)",
            "new_disb": "COUNT(*) FILTER (WHERE NOT COALESCE(f.repeat_loan, FALSE))",
            "repeat_disb": "COUNT(*) FILTER (WHERE COALESCE(f.repeat_loan, FALSE))",
            "principal": "COALESCE(SUM(f.principal_amount), 0)",
            "new_amt": "COALESCE(SUM(f.principal_amount) FILTER (WHERE NOT COALESCE(f.repeat_loan, FALSE)), 0)",
            "repeat_amt": "COALESCE(SUM(f.principal_amount) FILTER (WHERE COALESCE(f.repeat_loan, FALSE)), 0)",
            "pf": "COALESCE(SUM(f.processing_fee), 0)",
            "qm_commission": f"COALESCE(SUM({qm_commission}), 0)",
        }),
    ]
    sums = []
    for key, sql_type in metric_types.items():
        agg = f"SUM({key})"
        sums.append(f"COALESCE({agg}, 0)::bigint AS {key}" if sql_type == "bigint"
                    else f"COALESCE({agg}, 0) AS {key}")
    rows = run_query(
        f"WITH _events AS ({' UNION ALL '.join(branches)}) "
        f"SELECT _group, day, {', '.join(sums)} FROM _events GROUP BY _group, day ORDER BY _group, day",
        b.params,
    )
    return {(row["_group"], row["day"]): row for row in rows}

def followup_pair(f: dict, cur: tuple[date, date], prev: tuple[date, date], now: datetime, w: int):
    """Compute both daily comparison follow-up rows in one indexed scan."""
    b = I.Binder({"now": now, "w": int(w)})
    ranges = {}
    for tag, (start, end) in (("c", cur), ("p", prev)):
        b.params[f"{tag}0"], b.params[f"{tag}1"] = start.isoformat(), end.isoformat()
        ranges[tag] = lambda col, tag=tag: (
            f"({col} >= %({tag}0)s::date AND {col} < (%({tag}1)s::date + 1))"
        )

    def metrics(tag: str) -> str:
        r = ranges[tag]
        win = "make_interval(days => %(w)s)"
        return ", ".join((
            f"COUNT(*) FILTER (WHERE {r('f.signup_at')} AND f.signup_at + {win} <= %(now)s) AS {tag}_ns",
            f"COUNT(*) FILTER (WHERE {r('f.signup_at')} AND f.signup_at + {win} <= %(now)s AND f.af_paid AND f.af_at <= f.signup_at + {win}) AS {tag}_n1",
            f"COUNT(*) FILTER (WHERE {r('f.af_at')} AND f.af_at + {win} <= %(now)s) AS {tag}_na",
            f"COUNT(*) FILTER (WHERE {r('f.af_at')} AND f.af_at + {win} <= %(now)s AND f.disbursed AND f.disbursed_at <= f.af_at + {win}) AS {tag}_n2",
            f"COUNT(*) FILTER (WHERE {r('f.submitted_at')} AND f.submitted_at + {win} <= %(now)s) AS {tag}_nb",
            f"COUNT(*) FILTER (WHERE {r('f.submitted_at')} AND f.submitted_at + {win} <= %(now)s AND f.disbursed AND f.disbursed_at <= f.submitted_at + {win}) AS {tag}_n3",
        ))

    relevant = []
    for tag in ("c", "p"):
        r = ranges[tag]
        relevant.extend((r("f.signup_at"), f"(f.af_paid AND {r('f.af_at')})",
                         f"(f.submitted AND {r('f.submitted_at')})"))
    filters = I.filters_sql(f, b, "f")
    row = run_query(
        f"SELECT {metrics('c')}, {metrics('p')} FROM {I.FACTS} f "
        f"WHERE {filters} AND ({' OR '.join(relevant)})", b.params,
    )[0]

    def unpack(tag: str) -> list[tuple]:
        return [
            (f"Signup → AF within {w} d", I.r(row[f"{tag}_n1"], row[f"{tag}_ns"]), int(row[f"{tag}_ns"])),
            (f"AF → disbursal within {w} d", I.r(row[f"{tag}_n2"], row[f"{tag}_na"]), int(row[f"{tag}_na"])),
            (f"Sent → disbursal within {w} d", I.r(row[f"{tag}_n3"], row[f"{tag}_nb"]), int(row[f"{tag}_nb"])),
        ]

    return unpack("c"), unpack("p")

def _best_day(f: dict, day: date, by: str) -> tuple[date, int] | None:
    col_ = {"disbursed": "disbursed_at", "af_paid": "af_at", "signups": "signup_at"}.get(by, "disbursed_at")
    b = I.Binder({"day": day.isoformat()})
    extra = " AND f.disbursed" if by == "disbursed" else ""
    rows = run_query(f"""
        SELECT f.{col_}::date AS d, COUNT(*) AS n FROM {I.FACTS} f
        WHERE {I.filters_sql(f, b)} AND f.{col_} IS NOT NULL AND f.{col_} < %(day)s::date{extra}
        GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT 1""", b.params)
    return (rows[0]["d"], int(rows[0]["n"])) if rows else None


# ── the page ─────────────────────────────────────────────────────────────────

def page_period(f: dict, grain: str) -> dict:
    rules = R.current()
    now = data_now()
    today = now.date()
    last = today - timedelta(days=1) if f.get("complete_only") else today
    first_day = first_signup_day(f) or today
    mode = f.get("mode")

    if grain == "daily":
        day = date.fromisoformat(f["day"]) if f.get("day") else last
        cur = (day, day)
        cmp_ = f.get("cmp") or "dod"
        if cmp_ == "wow":
            pday, label = day - timedelta(days=7), "same weekday last week"
        elif cmp_ == "mom":
            pday, label = add_months(day, -1), "same date last month"
        elif cmp_ == "best":
            by = f.get("best_by") or "disbursed"
            best = _best_day(f, day, by)
            pday = best[0] if best else day - timedelta(days=1)
            label = (f"best day so far by {by.replace('_', ' ')} "
                     f"({pday.strftime('%a %d %b %Y')}: {best[1] if best else 0:,})")
        else:
            pday, label = day - timedelta(days=1), "previous day"
        prev = (pday, pday)
        hist_n = int(f.get("hist") or 14)
        hist = [(x, x, x.strftime("%a %d %b"))
                for x in (day - timedelta(days=hist_n - 1 - i) for i in range(hist_n))]
    elif grain == "monthly":
        m = month_start(date.fromisoformat(f["month"] + "-01") if f.get("month") else last)
        start, pstart = m, add_months(m, -1)
        mend, pend = month_end(m), month_end(pstart)
        if mode == "full" and mend < today:
            cur, prev = (start, mend), (pstart, pend)
        else:
            n = min((min(last, mend) - start).days + 1, pend.day)
            cur = (start, start + timedelta(days=n - 1))
            prev = (pstart, pstart + timedelta(days=n - 1))
        hist = []
        for k in range(11, -1, -1):
            mm = add_months(m, -k)
            hist.append((mm, min(month_end(mm), last), mm.strftime("%b %Y")))
        label = "previous month (matched days)" if cur[1] - cur[0] == prev[1] - prev[0] else "previous month (full)"
    elif grain == "quarterly":
        qd = date.fromisoformat(f["quarter"]) if f.get("quarter") else last
        start, end, _, _ = fy_quarter(qd)
        pstart, pend, _, _ = fy_quarter(add_months(start, -3))
        if mode == "full" and end < today:
            cur, prev = (start, end), (pstart, pend)
        else:
            n = min((min(last, end) - start).days + 1, (pend - pstart).days + 1)
            cur = (start, start + timedelta(days=n - 1))
            prev = (pstart, pstart + timedelta(days=n - 1))
        hist = []
        for k in range(7, -1, -1):
            qs, qe, _, _ = fy_quarter(add_months(start, -3 * k))
            hist.append((qs, min(qe, last), qlab(qs)))
        label = f"previous quarter, {qlab(pstart)}" + (
            " (matched days)" if cur[1] - cur[0] == prev[1] - prev[0] and mode != "full" else "")
    else:
        fy = f.get("year_type", "fy")
        y = int(f.get("year") or (last.year if fy == "cy" or last.month >= 4 else last.year - 1))
        start = date(y, 4, 1) if fy == "fy" else date(y, 1, 1)
        end = add_years(start, 1) - timedelta(days=1)
        cur = (start, end) if mode == "full" and end < today else (start, min(end, last))
        prev = (add_years(cur[0], -1), add_years(cur[1], -1))
        hist = []
        ms = start
        while ms <= end:
            if ms <= last:
                hist.append((ms, min(month_end(ms), last), ms.strftime("%b %Y")))
            ms = add_months(ms, 1)
        label = "same period last year"

    cost_rows = I.campaign_cost_rows(min(prev[0], cur[0]).isoformat(), max(cur[1], prev[1]).isoformat())
    hist_used = [h for h in hist if h[1] >= first_day]
    ranges = [cur, prev] + [(s, e) for s, e, _ in hist_used]
    if grain == "daily":
        daily_ranges = [cur, prev] + [(start, end) for start, end, _ in hist_used]
        daily_rows = _daily_event_aggregate(f, rules, daily_ranges)
        history_rows = {day: row for (key, day), row in daily_rows.items() if key is None}
        raw = [history_rows.get(cur[0], {}), history_rows.get(prev[0], {})]
    else:
        raw = multi_agg(f, rules, ranges).get(None) or [{} for _ in ranges]
        history_rows = {start: row for (start, _, _), row in zip(hist_used, raw[2:])}
    A = finish(raw[0], cur, rules, wa_cost_for(cost_rows, cur))
    B = finish(raw[1], prev, rules, wa_cost_for(cost_rows, prev))
    has_prev = prev[1] >= first_day

    led = []
    for k, lab, fmt in KPI_LIST:
        ab, rel = delta(A.get(k), B.get(k) if has_prev else None)
        led.append({"metric": lab, "cur": A.get(k), "prev": B.get(k) if has_prev else None,
                    "abs": ab, "rel": rel, "fmt": fmt})
    w = int(f.get("follow") or 7)
    if grain == "daily":
        fa, fb = followup_pair(f, cur, prev, now, w)
    else:
        fa, fb = followup(f, cur[0], cur[1], now, w), followup(f, prev[0], prev[1], now, w)
    for (lab, ra, na), (_, rb, nb) in zip(fa, fb):
        led.append({"metric": lab + " (pp)", "cur": ra, "prev": rb,
                    "abs": None if ra is None or rb is None else ra - rb, "rel": None,
                    "fmt": "pct", "note": f"{na:,} vs {nb:,} matured"})

    H = []
    for s, e, lab in hist_used:
        row = history_rows.get(s, {})
        # the portal's hist agg passes the whole campaign-cost frame, filtered to the range
        x = finish(row, (s, e), rules, wa_cost_for(cost_rows, (s, e)))
        H.append({"period": lab, "signups": x["signups"], "af_paid": x["af_paid"], "af_amount": x["af_amount"],
                  "disbursed": x["disbursed"], "principal": x["principal"], "ats": x["avg_ticket"],
                  "af_disb": x["af_to_disb_period"], "qm_commission": x["qm_commission"],
                  "contribution": x["contribution"]})

    dim = I.dim_col(f)
    ch = []
    if grain == "daily":
        ch_rows = _daily_event_aggregate(f, rules, [cur, prev], group=dim)
        ch_by_name: dict[str, dict[date, dict]] = {}
        for (name, event_day), row in ch_rows.items():
            if name is not None:
                ch_by_name.setdefault(name, {})[event_day] = row
        for name, by_day in sorted(ch_by_name.items(), key=lambda item: str(item[0])):
            a = finish(by_day.get(cur[0], {}), cur)
            b = finish(by_day.get(prev[0], {}), prev)
            if a["signups"] or b["signups"]:
                ch.append({"name": name, "signups": a["signups"], "signups_prev": b["signups"],
                           "af_paid": a["af_paid"], "af_prev": b["af_paid"],
                           "disbursed": a["disbursed"], "disb_prev": b["disbursed"]})
    else:
        for nm, (ra, rb) in sorted(((k, v) for k, v in multi_agg(f, rules, [cur, prev], group=f"{dim}").items()
                                    if k is not None), key=lambda kv: kv[0]):
            a, b = finish(ra, cur), finish(rb, prev)
            if a["signups"] or b["signups"]:
                ch.append({"name": nm, "signups": a["signups"], "signups_prev": b["signups"], "af_paid": a["af_paid"],
                           "af_prev": b["af_paid"], "disbursed": a["disbursed"], "disb_prev": b["disbursed"]})

    # every lender of the channel-sliced data + Overall; lender slicer ignored
    bq = I.Binder()
    lenders = sorted(x["lender"] for x in run_query(
        f"SELECT DISTINCT f.lender FROM {I.FACTS} f WHERE f.lender IS NOT NULL AND "
        f"{I.filters_sql(f, bq, 'f', lender=False)}", bq.params))
    if grain == "daily":
        lender_rows = _daily_event_aggregate(f, rules, [cur, prev], group="lender", lender_filter=False)
        by_l = {lender: [lender_rows.get((lender, cur[0]), {}), lender_rows.get((lender, prev[0]), {})]
                for lender in lenders}
        overall_rows = _daily_event_aggregate(f, rules, [cur, prev], lender_filter=False)
        ov = [overall_rows.get((None, cur[0]), {}), overall_rows.get((None, prev[0]), {})]
    else:
        # per-lender rows and the overall row from one scan (was two identical scans)
        by_l = multi_agg(f, rules, [cur, prev], group="lender", lender_filter=False, with_total=True)
        ov = by_l.pop(TOTAL, None) or [{}, {}]
    lend = []
    for name, (ra, rb) in [(I.lender_name(L), by_l.get(L, [{}, {}])) for L in lenders] + [("Overall", ov)]:
        a, b = finish(ra, cur), finish(rb, prev)
        lend.append({"name": name, "af_paid": a["af_paid"], "af_prev": b["af_paid"], "submitted": a["submitted"],
                     "sub_prev": b["submitted"], "disbursed": a["disbursed"], "disb_prev": b["disbursed"],
                     "principal": a["principal"], "ats": a["avg_ticket"], "ats_prev": b["avg_ticket"],
                     "af_disb": a["af_to_disb_period"], "af_disb_prev": b["af_to_disb_period"],
                     "commission": a["qm_commission"], "com_prev": b["qm_commission"]})

    note = "" if has_prev else ("No QuickMoney data in the comparison range (data starts "
                                + first_day.strftime("%d %b %Y") + ").")
    dim_label = f.get("dim_label", "Channel")
    col = I.col
    return {
        # the day actually shown (default = data day), so the page bar's date
        # picker shows it instead of the browser's today
        **({"day": cur[0].isoformat()} if grain == "daily" else {}),
        "range": {"current": fmt_range(cur), "prior": fmt_range(prev), "label": label},
        "kpis": [
            # E1 (11-Dec-2026): "Signups" as in the MIS portal (1 signup = 1 journey started in the period)
            I.kpi("Signups", A["signups"],
                  note=(f"prior {B['signups']:,} · " if has_prev else "")
                  + f"{A['leads_per_day']:,.0f} signups a day (signup = journey started)"),
            I.kpi("AF payments", A["af_paid"], note=f"prior {B['af_paid']:,}" if has_prev else ""),
            I.kpi("Disbursals", A["disbursed"], note=f"prior {B['disbursed']:,}" if has_prev else ""),
            I.kpi("Direct contribution", A["contribution"], "inr", f"prior ₹{B['contribution']:,.0f}" if has_prev else ""),
            I.kpi("ATS", A["avg_ticket"], "inr",
                  (f"prior {I.inr(B['avg_ticket'])}" if has_prev and B["avg_ticket"] else "")
                  + f" · fresh {I.inr(A['ats_new']) if A['ats_new'] else '—'} | repeat "
                    f"{I.inr(A['ats_repeat']) if A['ats_repeat'] else '—'}"),
            I.kpi("AF paid → disbursed %", A["af_to_disb_period"], "pct",
                  (f"prior {B['af_to_disb_period'] or 0:.1f}%" if has_prev else "")
                  + " · disbursals ÷ AF payments, same period")],
        "sections": [
            I.chart("lines", "History", "period",
                    [["signups", "Signups"], ["af_paid", "AF paid"], ["disbursed", "Disbursed"]], H),
            I.table(f"KPI comparison — {fmt_range(cur)} vs {fmt_range(prev)} ({label})",
                    [col("metric", "Metric", "text"), col("cur", "Current", "auto"), col("prev", "Comparison", "auto"),
                     col("abs", "Change", "auto"), col("rel", "Change %", "pct"), col("note", "", "text")],
                    led, note=note, delta=True),
            I.table("History ledger (event dates)",
                    [col("period", "Period", "text"), col("signups", "Signups"), col("af_paid", "AF paid"),
                     col("af_amount", "AF ₹", "inr"), col("disbursed", "Disbursed"), col("principal", "Disbursed ₹", "inr"),
                     col("ats", "ATS ₹", "inr"), col("af_disb", "AF→disb. %", "pct"),
                     col("qm_commission", "QM commission ₹", "inr"), col("contribution", "Contribution ₹", "inr")],
                    H[::-1]),
            I.table(f"By {dim_label}",
                    [col("name", dim_label, "text"), col("signups", "Signups"), col("signups_prev", "prior"),
                     col("af_paid", "AF paid"), col("af_prev", "prior"), col("disbursed", "Disbursed"),
                     col("disb_prev", "prior")],
                    sorted(ch, key=lambda r_: -r_["signups"]), link="channel"),
            I.table("By lender — " + " | ".join(r_["name"] for r_ in lend),
                    [col("name", "Lender", "text"), col("af_paid", "AF paid"), col("af_prev", "prior"),
                     col("submitted", "Sent"), col("sub_prev", "prior"), col("disbursed", "Disbursed"),
                     col("disb_prev", "prior"), col("principal", "Disbursed ₹", "inr"), col("ats", "ATS ₹", "inr"),
                     col("ats_prev", "prior ₹", "inr"), col("af_disb", "AF→disb. %", "pct"),
                     col("af_disb_prev", "prior %", "pct"), col("commission", "QM commission ₹", "inr"),
                     col("com_prev", "prior ₹", "inr")], lend,
                    note="Overall includes journeys with no lender assigned yet. The lender slicer does not apply to this table."),
        ],
    }
