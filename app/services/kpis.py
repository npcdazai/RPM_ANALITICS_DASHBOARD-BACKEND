"""KPI explorer: Overview cards (summary) -> KPI detail -> drill-down.

Every KPI is one base measure (repositories/kpis.py) or the ratio of two.
Values compare the selected range with the previous range of the same length
(e.g. 1-30 Nov vs 2-31 Oct). Headline + trend come from the exact daily
rollups when no filter/drill is applied; otherwise, and for all breakdowns,
from analytics.journey_facts.
"""
from __future__ import annotations

import math
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from fastapi import HTTPException

from app.repositories import kpis as repo

_IST = timezone(timedelta(hours=5, minutes=30))
MAX_RANGE_DAYS = 400
SPARK_MIN_DAYS = 14


@dataclass(frozen=True)
class Kpi:
    key: str
    label: str
    unit: str                    # count | inr | pct
    num: str                     # base measure
    den: str | None = None       # ratio KPIs: value = num / den (x100 for pct)
    better: str = "up"           # up | down: which direction is good
    description: str = ""
    related: tuple[str, ...] = field(default_factory=tuple)

    @property
    def measures(self) -> tuple[str, ...]:
        return (self.num, self.den) if self.den else (self.num,)

    @property
    def has_breakdowns(self) -> bool:
        return all(m in repo.JF_MEASURES for m in self.measures)


KPIS: dict[str, Kpi] = {k.key: k for k in (
    Kpi("signups", "Sign Ups", "count", "signups",
        description="Journeys started (the MIS signup: one per application journey).",
        related=("fee_conversion", "fees", "rejection_rate")),
    Kpi("profiles", "Profiles Created", "count", "profiles",
        description="KYC profiles created.",
        related=("signups", "fees")),
    Kpi("fees", "Fees Paid", "count", "fees",
        description="Completed assessment-fee payments.",
        related=("fee_amount", "fee_conversion", "signups")),
    Kpi("fee_amount", "Fee Revenue", "inr", "fee_amount",
        description="Amount collected from assessment fees.",
        related=("fees", "fee_conversion")),
    Kpi("fee_conversion", "Fee Conversion", "pct", "fee_cohort", "journeys",
        description="Share of journeys started in the period that went on to pay the fee. "
                    "The latest days keep rising as users pay later.",
        related=("fees", "signups", "rejection_rate")),
    Kpi("disbursals", "Disbursals", "count", "disbursals",
        description="Loans disbursed (completed disbursements).",
        related=("disbursed_amount", "avg_ticket", "fees")),
    Kpi("disbursed_amount", "Amount Disbursed", "inr", "disbursed_amount",
        description="Principal disbursed.",
        related=("disbursals", "avg_ticket", "collections")),
    Kpi("avg_ticket", "Average Loan Size", "inr", "disbursed_amount", "disbursals",
        description="Amount disbursed per loan.",
        related=("disbursed_amount", "disbursals")),
    Kpi("repayments", "Repayments", "count", "repayments",
        description="Completed loan repayments.",
        related=("collections", "disbursals")),
    Kpi("collections", "Amount Collected", "inr", "collections",
        description="Amount received from loan repayments.",
        related=("repayments", "disbursed_amount")),
    Kpi("rejection_rate", "Rejection Rate", "pct", "rejected", "journeys", better="down",
        description="Share of journeys started in the period that were rejected.",
        related=("signups", "fee_conversion")),
)}


# ── periods ─────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Period:
    d0: date
    d1: date

    @property
    def days(self) -> int:
        return (self.d1 - self.d0).days + 1

    @property
    def prev(self) -> "Period":
        return Period(self.d0 - timedelta(days=self.days), self.d0 - timedelta(days=1))

    def dates(self) -> list[date]:
        return [self.d0 + timedelta(days=i) for i in range(self.days)]

    def as_dict(self) -> dict:
        return {"from": self.d0.isoformat(), "to": self.d1.isoformat(), "days": self.days}


def today_ist() -> date:
    return datetime.now(_IST).date()


def make_period(date_from: str | None, date_to: str | None) -> Period:
    d1 = date.fromisoformat(date_to) if date_to else today_ist()
    d0 = date.fromisoformat(date_from) if date_from else d1 - timedelta(days=29)
    if (d1 - d0).days + 1 > MAX_RANGE_DAYS:
        raise HTTPException(400, f"Date range is limited to {MAX_RANGE_DAYS} days")
    return Period(d0, d1)


def get_kpi(key: str) -> Kpi:
    k = KPIS.get(key)
    if not k:
        raise HTTPException(404, f"Unknown KPI '{key}'")
    return k


# ── maths ───────────────────────────────────────────────────────────────────
def _value(kpi: Kpi, num: float, den: float | None) -> float | None:
    if not kpi.den:
        return num
    if not den:
        return None
    return num / den * (100 if kpi.unit == "pct" else 1)


def _change(kpi: Kpi, cur: float | None, prev: float | None) -> dict:
    """change_pct: relative change. For pct KPIs also change_pp (points)."""
    out = {"change_pct": None, "change_pp": None}
    if cur is None or prev is None:
        return out
    if kpi.unit == "pct":
        out["change_pp"] = round(cur - prev, 2)
    if prev:
        out["change_pct"] = round((cur - prev) / abs(prev) * 100, 1)
    return out


def _status(kpi: Kpi, change: dict, target_pct: float | None) -> str:
    """good | warn | bad | neutral (green / amber / red / grey)."""
    if target_pct is not None:
        return "good" if target_pct >= 100 else "warn" if target_pct >= 90 else "bad"
    delta, good_at, bad_at = change["change_pct"], 2.0, -5.0
    if kpi.unit == "pct":
        delta, good_at, bad_at = change["change_pp"], 0.5, -1.0
    if delta is None:
        return "neutral"
    signed = delta if kpi.better == "up" else -delta
    return "good" if signed >= good_at else "bad" if signed <= bad_at else "warn"


def fmt(kpi: Kpi, v: float | None) -> str:
    if v is None:
        return "n/a"
    if kpi.unit == "pct":
        return f"{v:.1f}%"
    if kpi.unit == "inr":
        a = abs(v)
        if a >= 1e7:
            return f"₹{v / 1e7:.2f} Cr"
        if a >= 1e5:
            return f"₹{v / 1e5:.2f} L"
        return f"₹{_indian(round(v))}"
    return _indian(round(v))


def _indian(n: int) -> str:
    s = str(abs(int(n)))
    if len(s) > 3:
        head, tail = s[:-3], s[-3:]
        parts = []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        if head:
            parts.insert(0, head)
        s = ",".join(parts) + "," + tail
    return ("-" if n < 0 else "") + s


def _parallel(jobs: dict) -> dict:
    if not jobs:
        return {}
    with ThreadPoolExecutor(max_workers=min(4, len(jobs)), thread_name_prefix="kpi-q") as ex:
        futs = {k: ex.submit(fn) for k, fn in jobs.items()}
        return {k: f.result() for k, f in futs.items()}


# ── data assembly ───────────────────────────────────────────────────────────
def _daily_from_rollup(measures: set[str], lo: date, hi: date) -> dict[str, dict[date, float]] | None:
    """Daily values of the measures that have a rollup (others are left out
    for the caller to fill from journey_facts). None = rollups not ready."""
    # N8 (11-Dec-2026): one source. Every measure journey_facts has comes from journey_facts, filtered
    # or not, so a slice always adds up to the total (the rollups counted signups as core_users rows
    # and fees/disbursals by table, the slices by journey). Only measures with no journey-level
    # equivalent (profiles) still read the rollup.
    measures = {m for m in measures if m in repo.ROLLUP_MEASURES and m not in repo.JF_MEASURES}
    if not measures:
        return {}
    metrics = {repo.ROLLUP_MEASURES[m][0] for m in measures}
    raw = repo.fetch_rollup_daily(metrics, lo.isoformat(), hi.isoformat())
    if raw is None:
        return None
    out: dict[str, dict[date, float]] = {m: {} for m in measures}
    for m in measures:
        metric, col = repo.ROLLUP_MEASURES[m]
        for (met, day), vals in raw.items():
            if met == metric:
                out[m][day] = float(vals[col] or 0)
    return out


def _series(kpi: Kpi, daily: dict[str, dict[date, float]], days: list[date]) -> list[float | None]:
    num = daily[kpi.num]
    den = daily.get(kpi.den) if kpi.den else None
    return [_value(kpi, num.get(d, 0.0), den.get(d, 0.0) if den is not None else None) for d in days]


def _total(kpi: Kpi, daily: dict[str, dict[date, float]], days: list[date]) -> float | None:
    num = sum(daily[kpi.num].get(d, 0.0) for d in days)
    den = sum(daily[kpi.den].get(d, 0.0) for d in days) if kpi.den else None
    return _value(kpi, num, den)


def _target(kpi: Kpi, period: Period, value: float | None, targets: dict) -> dict | None:
    metric = repo.TARGET_METRIC.get(kpi.key)
    t = targets.get(metric) if metric else None
    if not t or not t["value"] or value is None:
        return None
    return {"value": t["value"], "days": t["days"], "pct": round(value / t["value"] * 100, 1)}


def _filters_active(filters: dict) -> bool:
    return any(filters.values())


def summary(date_from: str | None, date_to: str | None, filters: dict) -> dict:
    period = make_period(date_from, date_to)
    spark_from = min(period.d0, period.d1 - timedelta(days=SPARK_MIN_DAYS - 1))
    lo = min(period.prev.d0, spark_from)
    measures = {m for k in KPIS.values() for m in k.measures}
    daily = None if _filters_active(filters) else _daily_from_rollup(measures, lo, period.d1)
    if daily is None:
        daily = {}
    source = "journeys"   # N8: headline and slices from journey_facts (profiles: rollup)
    # measures without a rollup (or all of them when filtered) from journey_facts
    jf_measures = sorted(m for m in measures if m in repo.JF_MEASURES and m not in daily)
    res = _parallel({m: (lambda m=m: repo.fetch_jf(m, lo.isoformat(), period.d1.isoformat(),
                                                    period.d0.isoformat(), filters, dims=False))
                     for m in jf_measures})
    daily.update({m: {r["d"]: r["v"] for r in rows if r["kind"] == "day"} for m, rows in res.items()})
    targets = {} if _filters_active(filters) else repo.fetch_targets(period.d0.isoformat(), period.d1.isoformat())

    cur_days, prev_days = period.dates(), period.prev.dates()
    spark_days = Period(spark_from, period.d1).dates()
    cards = []
    for kpi in KPIS.values():
        meta = _meta(kpi)
        if not all(m in daily for m in kpi.measures):
            cards.append({**meta, "available": False})
            continue
        value, prev = _total(kpi, daily, cur_days), _total(kpi, daily, prev_days)
        change = _change(kpi, value, prev)
        target = _target(kpi, period, value, targets)
        cards.append({**meta, "available": True, "value": value, "prev": prev, **change,
                      "target": target, "status": _status(kpi, change, target and target["pct"]),
                      "spark": [{"d": d.isoformat(), "v": v} for d, v in
                                zip(spark_days, _series(kpi, daily, spark_days))]})
    return {"period": period.as_dict(), "prev_period": period.prev.as_dict(), "source": source,
            "filters": filters, "kpis": cards}


def _meta(kpi: Kpi) -> dict:
    return {"key": kpi.key, "label": kpi.label, "unit": kpi.unit, "better": kpi.better,
            "description": kpi.description, "has_breakdowns": kpi.has_breakdowns}


def _combine(kpi: Kpi, res: dict[str, list[dict]], kind: str) -> list[dict]:
    """Rows of one kind ('total', 'day', a dim key, 'rows') with num/den merged."""
    def idx(rows):
        out = {}
        for r in rows:
            if r["kind"] != kind:
                continue
            key = (r.get("cur"), r.get("d"), tuple(r.get(k) for k in repo.DIMS))
            out[key] = r
        return out
    num, den = idx(res[kpi.num]), idx(res[kpi.den]) if kpi.den else None
    keys = set(num) | (set(den) if den is not None else set())
    out = []
    for key in keys:
        n = num.get(key)
        d = den.get(key) if den is not None else None
        base = n or d
        nv = n["v"] if n else 0.0
        dv = d["v"] if d else (None if den is None else 0.0)
        out.append({**{k: base.get(k) for k in ("cur", "d", "key", *repo.DIMS)},
                    "num": nv, "den": dv, "value": _value(kpi, nv, dv)})
    return out


def detail(key: str, date_from: str | None, date_to: str | None, filters: dict,
           drill: tuple[str, str] | None = None) -> dict:
    kpi = get_kpi(key)
    period = make_period(date_from, date_to)
    prev = period.prev
    cur_days, prev_days = period.dates(), prev.dates()
    lo, hi, cur_from = prev.d0.isoformat(), period.d1.isoformat(), period.d0.isoformat()

    jobs = {}
    if kpi.has_breakdowns:
        for m in kpi.measures:
            jobs[m] = (lambda m=m: repo.fetch_jf(m, lo, hi, cur_from, filters, drill, dims=True, rows=drill is not None))
    if drill is not None and not kpi.has_breakdowns:
        raise HTTPException(400, f"{kpi.label} has no breakdowns to drill into")
    # Profiles have no journey-level equivalent: always the rollup, unfiltered
    # (the page says so).
    ignores_filters = not kpi.has_breakdowns and _filters_active(filters)
    use_rollup = (not _filters_active(filters) and drill is None) or not kpi.has_breakdowns
    if use_rollup:
        jobs["_rollup"] = lambda: _daily_from_rollup(set(kpi.measures), prev.d0, period.d1)
        jobs["_targets"] = lambda: repo.fetch_targets(period.d0.isoformat(), period.d1.isoformat())
    res = _parallel(jobs)

    daily = res.get("_rollup")
    source = "journeys" if kpi.has_breakdowns else "rollup"   # N8: one source per KPI
    if daily is None:
        if not kpi.has_breakdowns:
            raise HTTPException(503, "This KPI needs the daily rollups, which are not available right now")
        source, daily = "journeys", {}
    for m in kpi.measures:   # measures with no rollup (fee_cohort) come from journey_facts
        if m not in daily:
            daily[m] = {r["d"]: r["v"] for r in res[m] if r["kind"] == "day"}

    value, prev_value = _total(kpi, daily, cur_days), _total(kpi, daily, prev_days)
    change = _change(kpi, value, prev_value)
    target = _target(kpi, period, value, res.get("_targets") or {})
    cur_series, prev_series = _series(kpi, daily, cur_days), _series(kpi, daily, prev_days)
    series = [{"d": d.isoformat(), "v": v, "prev_d": pd.isoformat(), "prev_v": pv}
              for d, v, pd, pv in zip(cur_days, cur_series, prev_days, prev_series)]

    breakdowns, coverage, rows = {}, None, None
    if kpi.has_breakdowns:
        for dim in repo.DIMS:
            if drill and dim == drill[0]:
                continue
            items = {}
            for r in _combine(kpi, res, dim):
                it = items.setdefault(r["key"], {"value": r["key"], "cur": None, "prev": None,
                                                 "num": 0.0, "den": None, "prev_num": 0.0})
                if r["cur"]:
                    it.update(cur=r["value"], num=r["num"], den=r["den"])
                else:
                    it.update(prev=r["value"], prev_num=r["num"])
            total_num = sum(i["num"] for i in items.values()) or 0
            out = []
            for it in items.values():
                ch = _change(kpi, it["cur"], it["prev"])
                out.append({"value": it["value"], "v": it["cur"], "prev": it["prev"],
                            "num": it["num"], "den": it["den"], **ch,
                            "share": round(it["num"] / total_num * 100, 1) if total_num and not kpi.den else None,
                            "delta": (it["num"] - it["prev_num"]) if not kpi.den else None})
            out.sort(key=lambda x: (x["num"] if not kpi.den else (x["den"] or 0)), reverse=True)
            breakdowns[dim] = out
        tot = {r["cur"]: r for r in _combine(kpi, res, "total")}
        jf_value = tot.get(True, {}).get("value")
        if source == "rollup" and value and jf_value is not None and not kpi.den:
            coverage = round(jf_value / value * 100, 1)
        if drill is not None:
            rows = sorted(
                ({"d": r["d"].isoformat(), **{k: r[k] for k in repo.ROW_DIMS},
                  "num": r["num"], "den": r["den"], "value": r["value"]}
                 for r in _combine(kpi, res, "rows") if r["d"] and r["d"] >= period.d0),
                key=lambda r: (r["d"], r["num"]), reverse=True)[:5000]

    insights = _insights(kpi, period, value, prev_value, change, target, series, breakdowns, coverage)
    if ignores_filters:
        insights.insert(0, {"tone": "neutral", "text": f"Filters don't apply to {kpi.label.lower()}: profile "
                            "records aren't linked to channel, region or segment. Showing all profiles."})
    return {**_meta(kpi), "period": period.as_dict(), "prev_period": prev.as_dict(), "source": source,
            "filters": filters, "drill": ({"dim": drill[0], "dim_label": repo.DIMS[drill[0]][0], "value": drill[1]}
                                          if drill else None),
            "value": value, "prev": prev_value, **change, "target": target,
            "status": _status(kpi, change, target and target["pct"]),
            "series": series, "breakdowns": breakdowns,
            "dims": [{"key": k, "label": lbl} for k, (lbl, _) in repo.DIMS.items() if k in breakdowns],
            "coverage": coverage, "insights": insights, "rows": rows,
            "related": [{"key": r, "label": KPIS[r].label, "unit": KPIS[r].unit} for r in kpi.related]}


# ── auto insights ───────────────────────────────────────────────────────────
def _insights(kpi: Kpi, period: Period, value, prev, change, target, series, breakdowns, coverage) -> list[dict]:
    out: list[dict] = []
    label = kpi.label.lower() if kpi.unit != "pct" else kpi.label.lower()
    n = period.days
    # 1. headline change
    if value is not None and prev is not None:
        if kpi.unit == "pct" and change["change_pp"] is not None:
            pp = change["change_pp"]
            word = "up" if pp > 0 else "down" if pp < 0 else "flat"
            good = (pp > 0) == (kpi.better == "up") if pp else None
            out.append({"tone": _tone(good), "text": f"{kpi.label} is {fmt(kpi, value)}, {word} "
                        f"{abs(pp):.1f} pts vs the previous {n} days ({fmt(kpi, prev)})."})
        elif change["change_pct"] is not None:
            c = change["change_pct"]
            word = "up" if c > 0 else "down" if c < 0 else "flat"
            good = (c > 0) == (kpi.better == "up") if c else None
            out.append({"tone": _tone(good), "text": f"{kpi.label} {word} {abs(c):.1f}% vs the previous "
                        f"{n} days: {fmt(kpi, value)} vs {fmt(kpi, prev)}."})
    # 2. target
    if target:
        pct = target["pct"]
        out.append({"tone": _tone(True if pct >= 100 else False if pct < 90 else None),
                    "text": f"At {target['pct']:.0f}% of target ({fmt(kpi, target['value'])} for "
                            f"{target['days']} day{'s' if target['days'] != 1 else ''})."})
    # 3. spikes / drops / gaps (today is partial, so it is left out)
    today = today_ist().isoformat()
    pts = [(p["d"], p["v"]) for p in series if p["v"] is not None and p["d"] != today]
    if len(pts) >= 7:
        vals = [v for _, v in pts]
        mean = sum(vals) / len(vals)
        sd = math.sqrt(sum((v - mean) ** 2 for v in vals) / len(vals))
        if sd > 0 and mean > 0:
            outliers = sorted(((abs(v - mean) / sd, d, v) for d, v in pts if abs(v - mean) / sd >= 2.5),
                              reverse=True)[:2]
            for _, d, v in outliers:
                kind = "Spike" if v > mean else "Drop"
                ratio = f"{v / mean:.1f}x" if v > mean else f"{v / mean * 100:.0f}% of"
                good = (v > mean) == (kpi.better == "up")
                out.append({"tone": _tone(good), "text": f"{kind} on {_dshort(d)}: {fmt(kpi, v)}, "
                            f"{ratio} the daily average of {fmt(kpi, mean)}."})
        if kpi.unit == "count" and mean >= 20:
            zeros = [d for d, v in pts if v == 0]
            if zeros:
                out.append({"tone": "bad", "text": f"No {label} recorded on {', '.join(_dshort(d) for d in zeros[:4])}"
                            f"{' and more' if len(zeros) > 4 else ''}. Check for a data gap."})
    if series and series[-1]["d"] == today:
        out.append({"tone": "neutral", "text": "Today is still in progress, so the last day reads low."})
    # 4. drivers
    if breakdowns:
        out.extend(_drivers(kpi, breakdowns))
    # 5. coverage
    if coverage is not None and abs(coverage - 100) > 3:
        out.append({"tone": "neutral", "text": f"Breakdowns use journey records, which add up to {coverage:.1f}% "
                    "of the headline total."})
    return out


def _drivers(kpi: Kpi, breakdowns: dict) -> list[dict]:
    out = []
    labels = {k: lbl for k, (lbl, _) in repo.DIMS.items()}
    named = {dim: [it for it in items if it["value"] not in repo.PLACEHOLDERS]
             for dim, items in breakdowns.items()}
    if not kpi.den:
        best = None   # the single item with the largest absolute change, across dimensions
        for dim, items in named.items():
            for it in items:
                if it["delta"] is not None and (best is None or abs(it["delta"]) > abs(best[1]["delta"])):
                    best = (dim, it)
        if best and best[1]["delta"]:
            dim, it = best
            good = (it["delta"] > 0) == (kpi.better == "up")
            sign = "+" if it["delta"] > 0 else "-"
            out.append({"tone": _tone(good), "dim": dim, "item": it["value"],
                        "text": f"Biggest mover: {labels[dim]} '{it['value']}' ({sign}{fmt(kpi, abs(it['delta']))} "
                                f"vs previous period)."})
        for dim in ("channel", "lender"):   # concentration in the main commercial dimensions
            top = (named.get(dim) or [None])[0]
            if top and top["share"] and top["share"] >= 60:
                out.append({"tone": "neutral", "dim": dim, "item": top["value"],
                            "text": f"{labels[dim]} '{top['value']}' makes up {top['share']:.0f}% of "
                                    f"{kpi.label.lower()}."})
                break
    else:
        # rate change among items with a meaningful base: >= 1% of the volume and >= 100
        total_den = sum(it["den"] or 0 for it in next(iter(breakdowns.values()), []))
        min_den = max(100.0, total_den * 0.01)
        worst = best = None
        for dim, items in named.items():
            for it in items:
                if (it["den"] or 0) < min_den:
                    continue
                pp = it["change_pp"] if kpi.unit == "pct" else it["change_pct"]
                if pp is None:
                    continue
                signed = pp if kpi.better == "up" else -pp
                if best is None or signed > best[0]:
                    best = (signed, dim, it, pp)
                if worst is None or signed < worst[0]:
                    worst = (signed, dim, it, pp)
        unit = " pts" if kpi.unit == "pct" else "%"
        for rec, good in ((worst, False), (best, True)):
            if rec and rec[0] and (rec[0] < 0) != good:
                _, dim, it, pp = rec
                out.append({"tone": _tone(good), "dim": dim, "item": it["value"],
                            "text": f"{'Weakest' if not good else 'Strongest'}: {labels[dim]} '{it['value']}' at "
                                    f"{fmt(kpi, it['v'])} ({'+' if pp > 0 else ''}{pp:.1f}{unit})."})
    return out


def _tone(good: bool | None) -> str:
    return "neutral" if good is None else "good" if good else "bad"


def _dshort(iso: str) -> str:
    d = date.fromisoformat(iso)
    return f"{d.day} {d.strftime('%b')}"


def filter_options(date_from: str | None, date_to: str | None) -> dict:
    period = make_period(date_from, date_to)
    lo = min(period.d0, period.d1 - timedelta(days=89))
    opts = repo.fetch_filter_options(lo.isoformat(), period.d1.isoformat())
    return {"region": opts["region"], "channel": opts["channel"],
            "segment": [{"value": "New customer"}, {"value": "Repeat customer"}],
            "kpis": [_meta(k) for k in KPIS.values()],
            "dims": [{"key": k, "label": lbl} for k, (lbl, _) in repo.DIMS.items()]}
