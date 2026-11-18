"""Commercial rules used by the Executive Overview.

Reads the latest row from `qcm.intel_rules` (versioned: every save inserts a
new row, the latest one wins). Falls back to the sensible defaults confirmed
on the Manish MIS portal as of 11-Nov-2026 when the table is empty or the
read fails, so the page keeps rendering even before migration 007 runs.

One module-level cache (60 s TTL) absorbs the DB hit — an overview request
reads the rules once and cheap subsequent accesses hit the cache. Call
`invalidate()` after a rules edit to force a refresh.

Public surface kept source-compatible with the pre-DB version:
  * module attributes `PF_RATE`, `GST`, `PARTNER_AF_SHARE`,
    `PARTNER_WINDOW_DAYS` still work (served through PEP-562 `__getattr__`).
  * `lender_client_share(lender, on_date)` and `qm_commission(loan, lender,
    on_date)` keep the same signatures.
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import date

from app.core.database import run_query

logger = logging.getLogger(__name__)

# Defaults mirror the seed row in migration 007. If the table doesn't exist
# or is empty, the page still renders with correct numbers.
DEFAULTS: dict = {
    "pf_rate":             0.15,
    "gst":                 0.18,
    "partner_af_share":    0.50,
    "partner_window_days": 30,
    "lenders": [
        {"lender": "fintree", "client_share_pct": 3.5,  "effective_from": "2026-01-01"},
        {"lender": "ruloans", "client_share_pct": 2.25, "effective_from": "2026-01-01"},
        {"lender": "ruloans", "client_share_pct": 2.5,  "effective_from": "2026-07-01"},
    ],
}

_CACHE_TTL_SECONDS = 60.0
_cache_lock = threading.Lock()
_cache: dict = {"value": None, "expires_at": 0.0}


def _fetch_latest() -> dict | None:
    """Read the latest `qcm.intel_rules` row. Returns None when the table is
    empty or any error occurs — the caller then falls back to DEFAULTS."""
    try:
        rows = run_query("SELECT rules FROM qcm.intel_rules ORDER BY id DESC LIMIT 1")
    except Exception as exc:  # noqa: BLE001 — never let rules read break the page
        logger.warning("intel_rules fetch failed, using defaults: %s", exc)
        return None
    if not rows:
        return None
    return rows[0]["rules"] or None


def current() -> dict:
    """Live merged rules dict. Cached for 60 s."""
    now = time.monotonic()
    with _cache_lock:
        if _cache["value"] is not None and _cache["expires_at"] > now:
            return _cache["value"]

    live = _fetch_latest() or {}
    merged = {**DEFAULTS, **live}

    with _cache_lock:
        _cache["value"] = merged
        _cache["expires_at"] = now + _CACHE_TTL_SECONDS
    return merged


def invalidate() -> None:
    """Drop the cache. Call after an admin edit so the next request reloads."""
    with _cache_lock:
        _cache["value"] = None
        _cache["expires_at"] = 0.0


# ── Back-compat constants via PEP 562 ────────────────────────────────────────
# Keeps `R.PF_RATE`, `R.GST`, … working without touching call sites.
_ATTR_MAP = {
    "PF_RATE":             "pf_rate",
    "GST":                 "gst",
    "PARTNER_AF_SHARE":    "partner_af_share",
    "PARTNER_WINDOW_DAYS": "partner_window_days",
}


def __getattr__(name: str):
    if name in _ATTR_MAP:
        return current()[_ATTR_MAP[name]]
    raise AttributeError(f"module 'app.services._intel_rules' has no attribute {name!r}")


# ── Lender rate lookup ───────────────────────────────────────────────────────

def _matches(name_lower: str, cfg_lender: str) -> bool:
    """Lenient lender-name match. Both the DB rule row and the data source may
    carry different casings / short vs. full legal names (e.g. 'fintree' vs
    'FINTREE FINANCE PRIVATE LIMITED') so substring-match on lowercase and
    accept either direction."""
    cfg = (cfg_lender or "").strip().lower()
    if not cfg or not name_lower:
        return False
    return cfg in name_lower or name_lower in cfg


def lender_client_share(lender: str, on_date: date | None = None) -> float:
    """Client share (as a fraction, e.g. 0.035) to subtract from PF before
    GST. Picks the configured row whose `effective_from` is on-or-before
    `on_date`; ties resolve to the latest effective date. Returns 0 for an
    unknown lender so the commission reduces to PF / (1 + GST) — a safe floor
    that is easy to spot in the UI."""
    if not lender:
        return 0.0
    name_lower = lender.strip().lower()
    rules = current()

    best: tuple[date, dict] | None = None
    for row in rules.get("lenders", []):
        if not _matches(name_lower, row.get("lender", "")):
            continue
        ef_raw = row.get("effective_from")
        try:
            ef = date.fromisoformat(ef_raw) if ef_raw else date.min
        except (TypeError, ValueError):
            ef = date.min
        if on_date is not None and ef > on_date:
            continue
        if best is None or ef >= best[0]:
            best = (ef, row)

    if best is None:
        return 0.0
    try:
        return float(best[1]["client_share_pct"]) / 100.0
    except (KeyError, TypeError, ValueError):
        return 0.0


def qm_commission(loan_amount: float, lender: str, on_date: date | None = None) -> float:
    """Net-of-GST QM commission on one disbursal.

        commission = (loan × (pf_rate − client_share)) ÷ (1 + gst)

    Returns 0 if the bracket is negative — should never happen with the
    configured shares, but keeps an aggregate from going negative on a future
    rate edit that briefly inverts the relationship."""
    rules = current()
    share = lender_client_share(lender, on_date)
    gross = float(loan_amount) * (float(rules["pf_rate"]) - share)
    return max(gross, 0.0) / (1.0 + float(rules["gst"]))
