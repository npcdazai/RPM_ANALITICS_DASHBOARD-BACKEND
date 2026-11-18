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


def summary() -> dict:
    """Backs /summary. Owns the derived-key mutation on its own monthly list."""
    now = datetime.datetime.now()
    current_month = now.strftime("%Y-%m")
    if now.month == 1:
        last_m = f"{now.year - 1}-12"
        last_m_dt = datetime.date(now.year - 1, 12, 1)
    else:
        last_m = f"{now.year}-{now.month - 1:02d}"
        last_m_dt = datetime.date(now.year, now.month - 1, 1)

    # Monthly — single query, derive everything from it. Fresh _serialize()
    # output so mutations below never leak into /monthly's response.
    monthly_rows = _serialize(repo.fetch_monthly())

    total = 0
    this_month_cnt = 0
    last_month_cnt = 0
    cumulative = 0
    for i, row in enumerate(monthly_rows):
        total += row["cnt"]
        cumulative += row["cnt"]
        row["cumulative"] = cumulative
        if row["month"] == current_month:
            this_month_cnt = row["cnt"]
        if row["month"] == last_m:
            last_month_cnt = row["cnt"]
        if i > 0:
            prev = monthly_rows[i - 1]["cnt"]
            row["mom_growth"] = round((row["cnt"] - prev) / prev * 100, 1) if prev > 0 else 0.0
        else:
            row["mom_growth"] = None

    mom_growth = ((this_month_cnt - last_month_cnt) / last_month_cnt * 100) if last_month_cnt > 0 else 0.0

    # Daily — same as /daily, serialized here.
    daily_rows = repo.fetch_daily_90d()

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
        "last_month": last_month_cnt,
        "mom_growth": round(mom_growth, 1),
        "current_month_label": now.strftime("%B %Y"),
        "last_month_label": last_m_dt.strftime("%B %Y"),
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
    now = datetime.datetime.now()
    current_month = now.strftime("%Y-%m")
    this_month_cnt = next((r["cnt"] for r in monthly_rows if r["month"] == current_month), 0)
    if now.month == 1:
        last_m = f"{now.year - 1}-12"
    else:
        last_m = f"{now.year}-{now.month - 1:02d}"
    last_month_cnt = next((r["cnt"] for r in monthly_rows if r["month"] == last_m), 0)
    mom_growth = ((this_month_cnt - last_month_cnt) / last_month_cnt * 100) if last_month_cnt > 0 else 0.0

    return {
        "total_signups": total,
        "this_month": this_month_cnt,
        "last_month": last_month_cnt,
        "mom_growth": round(mom_growth, 1),
        "current_month_label": now.strftime("%B %Y"),
    }
