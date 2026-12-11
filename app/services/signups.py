"""Signups — Python logic. See docs/architecture/three-layer-refactor.md §5.

Scope boundary (hard):
  * All SQL is in app/repositories/signups.py; this module only orchestrates.
  * This is where `datetime.now()` derivations and `serialize_rows` live.
  * The two bare `except Exception: return []` swallows at the original
    `/by-source` and `/summary` sources block are preserved verbatim.

In-place mutation hazard (POR §5 trap 1):
  the summary endpoint mutates its monthly copy with `cumulative` and
  `mom_growth` keys. `/monthly` must still return a CLEAN copy. We call
  `_serialize(repo.fetch_monthly())` per call site so the two call sites
  never share a list. Do not refactor these into one shared variable.
"""
import datetime

from app.repositories import signups as repo
from app.utils.serializers import serialize_rows as _serialize
from app.utils.dates import now_ist, parse_range, today_ist


def monthly() -> list[dict]:
    """Backs /monthly. Clean copy — must not grow derived keys."""
    return _serialize(repo.fetch_monthly())


def daily() -> list[dict]:
    """Backs /daily."""
    return _serialize(repo.fetch_daily_90d())


def by_source() -> list[dict]:
    """Backs /by-source. Preserves the original bare-except swallow verbatim."""
    try:
        return _serialize(repo.fetch_sources_top10())
    except Exception:
        return []


def _matched_mom(daily_rows, today: datetime.date) -> tuple[int, int, datetime.date]:
    """(this month to `today`, last month over the same days, last-month 1st).

    11-Dec-2026 (N14): MoM growth compared month-to-date with the whole of
    last month, so it was always negative early in a month. Now both sides
    cover days 1..today.day (clamped to last month's length)."""
    first = today.replace(day=1)
    last_first = (first - datetime.timedelta(days=1)).replace(day=1)
    last_end = last_first + datetime.timedelta(days=min(today.day, (first - last_first).days) - 1)
    day = lambda r: r["day"] if isinstance(r["day"], datetime.date) else datetime.date.fromisoformat(str(r["day"])[:10])  # noqa: E731
    this_cnt = sum(int(r["cnt"]) for r in daily_rows if first <= day(r) <= today)
    last_cnt = sum(int(r["cnt"]) for r in daily_rows if last_first <= day(r) <= last_end)
    return this_cnt, last_cnt, last_first


def summary(date_from: str | None = None, date_to: str | None = None) -> dict:
    """Backs /summary. Owns the derived-key mutation on its own monthly list.

    11-Dec-2026: optional IST range (N12) for the daily chart and a
    `range_total`; default range = last 90 days. MoM growth compares the
    same days of both months (N14). Dates are IST (N11)."""
    d0, d1 = parse_range(date_from, date_to, default_days=91)
    today = today_ist()
    last_first = (today.replace(day=1) - datetime.timedelta(days=1)).replace(day=1)
    last_m = last_first.strftime("%Y-%m")

    # Monthly — single query, derive everything from it. Fresh _serialize()
    # output so mutations below never leak into /monthly's response.
    monthly_rows = _serialize(repo.fetch_monthly())

    total = 0
    cumulative = 0
    last_month_full = 0
    for i, row in enumerate(monthly_rows):
        total += row["cnt"]
        cumulative += row["cnt"]
        row["cumulative"] = cumulative
        if row["month"] == last_m:
            last_month_full = row["cnt"]
        if i > 0:
            prev = monthly_rows[i - 1]["cnt"]
            row["mom_growth"] = round((row["cnt"] - prev) / prev * 100, 1) if prev > 0 else 0.0
        else:
            row["mom_growth"] = None

    all_daily = repo.fetch_daily_since(min(d0, last_first))
    this_month_cnt, last_month_same_days, _ = _matched_mom(all_daily, today)
    mom_growth = ((this_month_cnt - last_month_same_days) / last_month_same_days * 100
                  if last_month_same_days > 0 else 0.0)
    day = lambda r: r["day"] if isinstance(r["day"], datetime.date) else datetime.date.fromisoformat(str(r["day"])[:10])  # noqa: E731
    daily_rows = [r for r in all_daily if d0 <= day(r) <= d1]

    # Sources — preserves the original bare-except swallow verbatim.
    try:
        sources = _serialize(repo.fetch_sources_top10())
        total_src = sum(s["cnt"] for s in sources) or 1
        for s in sources:
            s["share"] = round(s["cnt"] / total_src * 100, 1)
    except Exception:
        sources = []

    return {
        "total_signups": total,
        "this_month": this_month_cnt,
        "last_month": last_month_full,
        "last_month_same_days": last_month_same_days,
        "mom_growth": round(mom_growth, 1),
        "mom_note": f"1–{today.day} {today:%b} vs the same days of {last_first:%b}",
        "current_month_label": today.strftime("%B %Y"),
        "last_month_label": last_first.strftime("%B %Y"),
        "range": {"from": d0.isoformat(), "to": d1.isoformat()},
        "range_total": sum(int(r["cnt"]) for r in daily_rows),
        "monthly": monthly_rows,
        "daily": _serialize(daily_rows),
        "sources": sources,
    }


def kpis() -> dict:
    """Backs /kpis. The original comment claimed `run_query` caches the
    monthly query — it does not any more (caching moved to app/core/cache.py
    at the endpoint layer). POR §5 forbids bug fixes during the refactor, so
    behavior is kept identical: this re-executes the same SELECT per call."""
    monthly_rows = repo.fetch_monthly()
    total = sum(r["cnt"] for r in monthly_rows)
    now = now_ist()
    today = now.date()
    last_first = (today.replace(day=1) - datetime.timedelta(days=1)).replace(day=1)
    last_month_cnt = next((r["cnt"] for r in monthly_rows if r["month"] == last_first.strftime("%Y-%m")), 0)
    # MoM on matched days (N14): this month 1..today vs the same days of last month
    this_month_cnt, same_days, _ = _matched_mom(repo.fetch_daily_since(last_first), today)
    mom_growth = ((this_month_cnt - same_days) / same_days * 100) if same_days > 0 else 0.0

    return {
        "total_signups": total,
        "this_month": this_month_cnt,
        "last_month": last_month_cnt,
        "mom_growth": round(mom_growth, 1),
        "current_month_label": now.strftime("%B %Y"),
    }
