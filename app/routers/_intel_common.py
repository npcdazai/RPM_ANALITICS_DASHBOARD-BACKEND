"""Shared request handling for the /api/intel/* routes (INTEL_PORT_PLAN.md §0.6).

Every intel route follows the same four steps:

    f = resolve_filters(request, extras={"mode": choice("top", "bottom")})
    require_ready("journey_facts")                    # 503 until rollups are live
    return cached_endpoint(f"intel_channels_{key_of(f)}",
                           lambda: envelope(f, svc.page))

* resolve_filters  builds the portal's filter dict (app.py:673-681): d0, d1,
                   basis, dim, dim_label, channel, lf, plus the page's own
                   validated parameters. Unknown channel / lender values get a
                   422 so the cache key space stays bounded. Query names:
                   date_from/date_to (backend convention) or from/to (portal).
* key_of           every filter value + the rules version, hashed.
* envelope         runs the page service and adds `filters` and `meta`.

Page services live in app/services/intel_<key>.py and expose `page(f) -> dict`
returning {kpis, sections, needs?, ...page extras}.
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
from datetime import date
from typing import Callable

from fastapi import HTTPException, Request

from app.core.database import run_query
from app.repositories import rollups
from app.services import _intel_rules as R
from app.utils.validators import check_max_range, clean_date, clean_date_range
from app.utils.dates import today_ist

_META_TTL = 300.0
_meta_lock = threading.Lock()
_meta_cache: dict = {"at": 0.0, "value": None}

# Parameters every page understands; anything else must be declared in `extras`.
_COMMON = {"date_from", "date_to", "from", "to", "basis", "view", "channel", "lf", "lender"}


# ── Validators for page-specific parameters ──────────────────────────────────

def choice(*allowed: str, default: str | None = None) -> Callable:
    def _v(value, name):
        if value in (None, ""):
            return default
        v = str(value).strip()
        if v not in allowed:
            raise HTTPException(422, f"{name} must be one of: {', '.join(allowed)}")
        return v
    return _v


def integer(lo: int, hi: int, default: int | None = None) -> Callable:
    def _v(value, name):
        if value in (None, ""):
            return default
        try:
            n = int(value)
        except (TypeError, ValueError):
            raise HTTPException(422, f"{name} must be an integer")
        if not lo <= n <= hi:
            raise HTTPException(422, f"{name} must be between {lo} and {hi}")
        return n
    return _v


def number(lo: float, hi: float, default: float | None = None) -> Callable:
    def _v(value, name):
        if value in (None, ""):
            return default
        try:
            x = float(value)
        except (TypeError, ValueError):
            raise HTTPException(422, f"{name} must be a number")
        if not lo <= x <= hi:
            raise HTTPException(422, f"{name} must be between {lo} and {hi}")
        return x
    return _v


def month(default_today: bool = True) -> Callable:
    def _v(value, name):
        if value in (None, ""):
            return today_ist().strftime("%Y-%m") if default_today else None
        v = str(value)[:7]
        try:
            date.fromisoformat(v + "-01")
        except ValueError:
            raise HTTPException(422, f"{name} must be YYYY-MM")
        return v
    return _v


def iso_date(value, name):
    return clean_date(value, name)


def text(max_len: int = 80, pattern: str | None = None) -> Callable:
    import re
    rx = re.compile(pattern) if pattern else None

    def _v(value, name):
        if value in (None, ""):
            return None
        v = str(value).strip()[:max_len]
        if rx and not rx.fullmatch(v):
            raise HTTPException(422, f"invalid {name}")
        return v
    return _v


# ── Meta lists (channels / families / lenders) ───────────────────────────────

def meta_lists() -> dict:
    """Distinct slicer values from journey_facts, ordered like the portal
    (value_counts → most frequent first; lenders sorted). Cached 5 min."""
    now = time.monotonic()
    with _meta_lock:
        if _meta_cache["value"] is not None and now - _meta_cache["at"] < _META_TTL:
            return _meta_cache["value"]
    rows = run_query("""
        SELECT 'channel' AS k, channel AS v, COUNT(*) AS n FROM analytics.journey_facts
         WHERE channel IS NOT NULL GROUP BY 2
        UNION ALL
        SELECT 'family', campaign_family, COUNT(*) FROM analytics.journey_facts
         WHERE campaign_family IS NOT NULL GROUP BY 2
        UNION ALL
        SELECT 'lender', lender, COUNT(*) FROM analytics.journey_facts
         WHERE lender IS NOT NULL GROUP BY 2""")
    out = {"channels": [], "families": [], "lenders": []}
    for k, key in (("channel", "channels"), ("family", "families")):
        out[key] = [r["v"] for r in sorted((r for r in rows if r["k"] == k), key=lambda r: (-r["n"], r["v"]))]
    # 15-Dec-2026: fold a lender's spellings into one slicer value, so the
    # lender dropdowns and the target grid list each lender once. The
    # predicate (intel.filters_sql) matches every spelling behind it.
    out["lenders"] = sorted({R.canonical_lender(r["v"]) or r["v"]
                             for r in rows if r["k"] == "lender"})
    with _meta_lock:
        _meta_cache.update(at=now, value=out)
    return out


def reset_meta_cache() -> None:
    with _meta_lock:
        _meta_cache.update(at=0.0, value=None)


# ── Filters ──────────────────────────────────────────────────────────────────

def resolve_filters(request: Request, extras: dict[str, Callable] | None = None,
                    max_days: int | None = 400) -> dict:
    q = request.query_params
    extras = extras or {}
    unknown = set(q.keys()) - _COMMON - set(extras)
    if unknown:
        raise HTTPException(422, f"unknown parameter(s): {', '.join(sorted(unknown))}")
    d0, d1 = clean_date_range(q.get("date_from") or q.get("from"), q.get("date_to") or q.get("to"))
    today = today_ist().isoformat()
    d0, d1 = d0 or today, d1 or today
    if d0 > d1:
        d0, d1 = d1, d0
    if max_days:
        check_max_range(d0, d1, max_days)
    dim = "campaign_family" if q.get("view") == "family" else "channel"
    f: dict = {"d0": d0, "d1": d1,
               "basis": "event" if q.get("basis") == "event" else "cohort",
               "dim": dim, "dim_label": "Campaign family" if dim == "campaign_family" else "Channel"}
    if q.get("view") == "family":
        f["view"] = "family"
    ch = q.get("channel")
    if ch not in (None, "", "all"):
        allowed = meta_lists()["families" if dim == "campaign_family" else "channels"]
        if ch not in allowed:
            raise HTTPException(422, f"unknown {f['dim_label'].lower()}: {ch[:60]!r}")
        f["channel"] = ch
    lf = q.get("lf") or q.get("lender")
    if lf not in (None, "", "all"):
        if lf == "none":
            f["lf"] = "none"
        else:
            full = R.canonical_lender(lf)
            if full not in meta_lists()["lenders"]:
                raise HTTPException(422, f"unknown lender: {lf[:60]!r}")
            f["lf"] = full
    for name, validator in extras.items():
        v = validator(q.get(name), name)
        if v is not None:
            f[name] = v
    return f


def key_of(f: dict) -> str:
    """Cache-key suffix: rules version + hash of every filter value."""
    blob = json.dumps(sorted((k, str(v)) for k, v in f.items()), separators=(",", ":"))
    return f"r{R.version()}_{hashlib.sha1(blob.encode()).hexdigest()[:16]}"


# ── Readiness and envelope ───────────────────────────────────────────────────

def require_ready(*sources: str) -> None:
    """503 until the rollup worker has backfilled and refreshed `sources`
    (default journey_facts) and ANALYTICS_ROLLUPS_ENABLED=1."""
    sources = sources or ("journey_facts",)
    if not rollups.ready(*sources):
        raise HTTPException(503, "Lending Intelligence data is not ready: the analytics rollup "
                                 f"({', '.join(sources)}) is disabled, not backfilled or stale.")


def facts_meta() -> dict:
    rows = run_query("""
        SELECT source, synced_upto, last_success_at FROM analytics.rollup_watermarks
        WHERE source IN ('journey_facts', 'loan_book', 'campaigns')""")
    by = {r["source"]: r for r in rows}
    jf = by.get("journey_facts") or {}
    return {
        "built_at": jf.get("last_success_at").isoformat() if jf.get("last_success_at") else None,
        "data_until": jf.get("synced_upto").isoformat() if jf.get("synced_upto") else None,
        "loan_book_at": (by.get("loan_book") or {}).get("last_success_at").isoformat()
        if (by.get("loan_book") or {}).get("last_success_at") else None,
        "source": "facts",
    }


def envelope(f: dict, fn: Callable[[dict], dict]) -> dict:
    """Run the page service and add `filters` and `meta` (page meta keys win)."""
    out = fn(dict(f))
    meta = {**facts_meta(), "rules_version": R.version(), **(out.get("meta") or {})}
    return {"filters": f, **out, "meta": meta, "needs": out.get("needs") or []}


def principal_name(request: Request) -> str | None:
    p = getattr(request.state, "user", None)
    return getattr(p, "username", None)
