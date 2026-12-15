"""Commercial rules for the Executive Overview and the Lending Intelligence pages.

Single source of truth: `qcm.intel_rules` (migration 007). Every save inserts a
new row; the latest row is current; the full history is kept. Ported from
Mis_portal_manish/intel/rules.py (DEFAULTS 13-40, history 59, _validate 66-128,
save 131) — the document shape is the portal's, so a row imported by
scripts/import_intel_config.py is used as-is.

Legacy rows
    Migration 007 seeded a flatter shape: `pf_rate`, `gst` (a fraction),
    `partner_af_share`, `partner_window_days` and short lender names. Such a
    row is converted on read (`_upgrade`), so the backend works before and
    after the import.

Lender names
    The portal matches lenders by their full legal name, exactly (enrich(),
    metrics.py:110-113). The backend's older filters use short tokens
    ("fintree"). `canonical_lender()` maps a short token or alias to the full
    name; rule rows written with short names are canonicalised on read.

Versioning
    `version()` is the id of the latest rules row. It goes into every intel
    page's cache key, so a save makes every cached page stale at once. A save
    also publishes the new id in Redis (`qm:meta:rules_version`) so every
    worker drops its 60-second in-process copy immediately.

Back-compat surface (Executive Overview, older callers):
    module attributes PF_RATE / GST / PARTNER_AF_SHARE / PARTNER_WINDOW_DAYS,
    `lender_client_share()`, `qm_commission()`, and the derived keys
    `pf_rate`, `partner_af_share`, `partner_window_days` in `current()`.
"""
from __future__ import annotations

import copy
import json
import logging
import threading
import time
from datetime import date

from app.core.database import run_query, run_write

logger = logging.getLogger(__name__)

# Full legal names as they appear in kyc_profiles / journey_workflows.lender_name.
LENDER_ALIASES: dict[str, str] = {
    "fintree": "FINTREE FINANCE PRIVATE LIMITED",
    "ruloans": "RULOANS FINANCIAL SERVICES P LTD",
}

# Every raw lender_name the warehouse holds for one lender, canonical first.
# Used to build `lender_name = ANY(...)` filters so a single dropdown entry
# still matches every spelling behind it.
#
# 15-Dec-2026: FINTREE FINANCE PVT LTD was briefly folded into FINTREE
# FINANCE PRIVATE LIMITED as a spelling variant. It is not one -- it is a
# separate product: it appeared on 14-Dec, lends over ~19 days against the
# other's ~32, and the business calls it the PayDay loan. Folding it hid a
# new product inside an old one, so it is kept apart and labelled instead
# (LENDER_DISPLAY). Add an entry here only for a genuine duplicate spelling.
LENDER_NAME_VARIANTS: dict[str, tuple[str, ...]] = {}

# Lenders whose raw name does not say which product it is. The product is
# stored on its own and appended in brackets by whichever name the caller is
# already showing -- the short "Fintree" on the intel pages, the full legal
# name in the disbursements dropdown -- so the bracket reads the same
# everywhere without hard-coding either form. Display only: filters and
# grouping still use the raw lender_name.
LENDER_PRODUCT: dict[str, str] = {
    "FINTREE FINANCE PVT LTD": "PayDay Loan",
}

# Mis_portal_manish/intel/rules.py:13-40, verbatim.
DEFAULTS: dict = {
    "af_share": [  # by channel ('*' = every channel without its own row); picked by AF payment date
        {"channel": "*", "share_pct": 50.0, "window_days": 30, "effective_from": "2026-01-01"},
    ],
    "direct_channels": ["unknown"],   # company-direct sources: never share AF
    "lenders": [
        {"lender": "FINTREE FINANCE PRIVATE LIMITED", "client_share_pct": 3.5, "effective_from": "2026-01-01", "settle_days": 14},
        {"lender": "RULOANS FINANCIAL SERVICES P LTD", "client_share_pct": 2.25, "effective_from": "2026-01-01", "settle_days": 7},
        {"lender": "RULOANS FINANCIAL SERVICES P LTD", "client_share_pct": 2.5, "effective_from": "2026-07-01", "settle_days": 7},
    ],
    "gst_pct": 18.0,
    "partner_payout_days": 15,
    "gst": {
        "rate_pct": 18.0,
        "interest_classification": "TAXABLE_SERVICE",
        "lenders": [
            {"lender": "RULOANS FINANCIAL SERVICES P LTD", "af_mode": "direct", "pf_share_pct": 12.5, "interest_share_pct": 1.0},
            {"lender": "FINTREE FINANCE PRIVATE LIMITED", "af_mode": "via_lender", "pf_share_pct": 11.5, "interest_share_pct": 1.17},
        ],
    },
    "targets": {
        "2026-10": {"disb_amount": 40000000, "ats": 5120, "af_to_disb_pct": 12.75, "signup_to_af_pct": 14.51},
    },
    "costs": {"per_signup": 0.0, "per_af": 0.0, "per_disbursal": 0.0, "overhead_per_month": 0.0,
              "include_whatsapp_cost": True},
    # 11-Dec-2026 (owner decision): % of each customer charge QuickMoney keeps, per lender AND charge
    # type, picked by the charge's payment date. Lenders without a row keep 100% with QuickMoney.
    "charges_share": [
        {"lender": "FINTREE FINANCE PRIVATE LIMITED", "charge_type": "bounce", "qm_share_pct": 0.0,
         "effective_from": "2026-01-01"},
        {"lender": "FINTREE FINANCE PRIVATE LIMITED", "charge_type": "penal", "qm_share_pct": 100.0,
         "effective_from": "2026-01-01"},
        {"lender": "RULOANS FINANCIAL SERVICES P LTD", "charge_type": "bounce", "qm_share_pct": 100.0,
         "effective_from": "2026-01-01"},
        {"lender": "RULOANS FINANCIAL SERVICES P LTD", "charge_type": "penal", "qm_share_pct": 100.0,
         "effective_from": "2026-01-01"},
    ],
}

# Customer charge types a lender can share differently (lending_loans.charges -> overdue ->
# bounce_charge / penal_charge).
CHARGE_TYPES = ("bounce", "penal")
_DEFAULT_CHARGE_FROM = "2026-01-01"

# Executive Overview's commission formula uses a flat PF rate (the portal uses
# each loan's actual processing fee). Kept for back-compat only.
_DEFAULT_PF_RATE = 0.15

_CACHE_TTL_SECONDS = 60.0
_REDIS_VERSION_KEY = "qm:meta:rules_version"
_cache_lock = threading.Lock()
_cache: dict = {"value": None, "expires_at": 0.0, "id": 0}


# ── Reading ──────────────────────────────────────────────────────────────────

def canonical_lender(name: str | None) -> str | None:
    """Full legal lender name for a short token / alias / full name.
    Unknown names are returned trimmed and unchanged."""
    if name is None:
        return None
    raw = str(name).strip()
    if not raw:
        return raw
    low = raw.lower()
    if low in LENDER_ALIASES:
        return LENDER_ALIASES[low]
    for full in LENDER_ALIASES.values():
        if full.lower() == low:
            return full
    first = low.split(" ")[0]
    if first in LENDER_ALIASES and LENDER_ALIASES[first].lower().startswith(low):
        return LENDER_ALIASES[first]
    return raw


def lender_product(name: str | None) -> str | None:
    """The product behind a raw lender_name, when the name does not say.

    Two Fintree entities differ only in the legal suffix and both shorten to
    "Fintree", so a row gives no clue which product it is."""
    if name is None:
        return None
    return LENDER_PRODUCT.get(str(name).strip())


def with_product(base: str, raw: str | None) -> str:
    """`base` with the product in brackets, when `raw` names one."""
    product = lender_product(raw)
    return f"{base} ({product})" if product else base


def lender_spellings(name: str | None) -> list[str] | None:
    """Every raw lender_name that means `name`, for an `= ANY(...)` filter.

    None (or blank) means no lender filter at all, and is passed through as
    None so callers can bind a NULL. An unknown name yields just itself, so
    a lender nobody has mapped still filters to exactly its own rows."""
    canon = canonical_lender(name)
    if not canon:
        return None
    return list(LENDER_NAME_VARIANTS.get(canon, (canon,)))


def _upgrade(live: dict) -> dict:
    """Convert a migration-007-shaped row to the portal shape (see module doc)."""
    live = copy.deepcopy(live or {})
    if isinstance(live.get("gst"), (int, float)):
        live.setdefault("gst_pct", float(live["gst"]) * 100.0)
        live.pop("gst")
    if "af_share" not in live and "partner_af_share" in live:
        live["af_share"] = [{
            "channel": "*",
            "share_pct": float(live["partner_af_share"]) * 100.0,
            "window_days": int(live.get("partner_window_days") or 30),
            "effective_from": "2026-01-01",
        }]
    for row in live.get("lenders") or []:
        row["lender"] = canonical_lender(row.get("lender"))
        row.setdefault("settle_days", 14)
    for row in live.get("lender_limits") or []:
        row["lender"] = canonical_lender(row.get("lender"))
    if live.get("charges_share") is not None:
        live["charges_share"] = _upgrade_charges_share(live["charges_share"])
    if isinstance(live.get("gst"), dict):
        for row in live["gst"].get("lenders") or []:
            row["lender"] = canonical_lender(row.get("lender"))
    return live


def _upgrade_charges_share(rows) -> list[dict]:
    """Charges-sharing rows in the per-type shape. A legacy row
    {lender, lender_share_pct} (one % for every charge) becomes one row per
    charge type with qm_share_pct = 100 − lender_share_pct, effective from
    the start. Rows already typed are kept (lender canonicalised)."""
    out = []
    for x in rows or []:
        if not isinstance(x, dict):
            continue
        if x.get("charge_type") is None and "lender_share_pct" in x:
            qm = 100.0 - float(x.get("lender_share_pct") or 0)
            for t in CHARGE_TYPES:
                out.append({"lender": canonical_lender(x.get("lender")), "charge_type": t,
                            "qm_share_pct": qm, "effective_from": x.get("effective_from") or _DEFAULT_CHARGE_FROM})
            continue
        y = dict(x)
        y["lender"] = canonical_lender(y.get("lender"))
        out.append(y)
    return out


def _derive_backcompat(rules: dict) -> dict:
    star = [t for t in rules.get("af_share") or [] if t.get("channel") == "*"]
    star = sorted(star, key=lambda t: t.get("effective_from") or "")
    latest = star[-1] if star else {"share_pct": 50.0, "window_days": 30}
    rules.setdefault("pf_rate", _DEFAULT_PF_RATE)
    rules["partner_af_share"] = float(latest.get("share_pct") or 0) / 100.0
    rules["partner_window_days"] = int(latest.get("window_days") or 30)
    return rules


def _fetch_latest() -> dict | None:
    try:
        rows = run_query("SELECT id, rules, saved_at, saved_by FROM qcm.intel_rules "
                         "ORDER BY id DESC LIMIT 1")
    except Exception as exc:  # noqa: BLE001 — never let a rules read break a page
        logger.warning("intel_rules fetch failed, using defaults: %s", exc)
        return None
    return rows[0] if rows else None


def _redis_version() -> int | None:
    try:
        from app.core import cache
        if not cache._redis_ok or cache._client is None:
            return None
        v = cache._client.get(_REDIS_VERSION_KEY)
        return int(v) if v else None
    except Exception:  # noqa: BLE001 — Redis is only a hint
        return None


def current() -> dict:
    """Merged rules dict (DEFAULTS ← latest row). Cached for 60 s per process,
    dropped early when another worker publishes a newer version."""
    now = time.monotonic()
    with _cache_lock:
        fresh = _cache["value"] is not None and _cache["expires_at"] > now
        cached_id = _cache["id"]
    if fresh:
        rv = _redis_version()
        if rv is None or rv <= cached_id:
            return _cache["value"]

    row = _fetch_latest()
    merged = copy.deepcopy(DEFAULTS)
    rid = 0
    if row:
        merged.update(_upgrade(row["rules"] or {}))
        rid = int(row["id"])
        merged["_saved_at"] = row["saved_at"].isoformat() if row.get("saved_at") else None
        merged["_saved_by"] = row.get("saved_by")
    merged["_version"] = rid
    merged = _derive_backcompat(merged)
    with _cache_lock:
        _cache.update(value=merged, expires_at=now + _CACHE_TTL_SECONDS, id=rid)
    return merged


def version() -> int:
    """Id of the current rules row (0 = defaults only). Goes into cache keys."""
    return int(current().get("_version") or 0)


def invalidate() -> None:
    with _cache_lock:
        _cache.update(value=None, expires_at=0.0)


def history(limit: int = 20) -> list[dict]:
    rows = run_query("SELECT id, saved_at, saved_by, note FROM qcm.intel_rules "
                     "ORDER BY id DESC LIMIT %(n)s", {"n": int(limit)})
    return [{"id": r["id"], "saved_at": r["saved_at"].isoformat() if r["saved_at"] else None,
             "saved_by": r["saved_by"], "note": r["note"]} for r in rows]


def gst_rate() -> float:
    """GST as a fraction (0.18)."""
    return float(current().get("gst_pct", 18.0)) / 100.0


# ── Validation and saving (rules.py:66-137) ──────────────────────────────────

def validate(r: dict) -> dict:
    """Return the cleaned rules document or raise ValueError. Same rules as the
    portal's `_validate`, plus lender names canonicalised to full names."""
    if not isinstance(r, dict):
        raise ValueError("rules must be an object")
    r = copy.deepcopy(r)
    out = copy.deepcopy(DEFAULTS)
    try:
        for row in r.get("af_share", []):
            sp = float(row["share_pct"])
            if not 0 <= sp <= 100:
                raise ValueError("share % must be 0-100")
            row["window_days"] = int(row.get("window_days") or 30)
            if not row.get("channel"):
                raise ValueError("af_share rows need a channel ('*' for all)")
            if not row.get("effective_from"):
                raise ValueError("af_share rows need effective_from (YYYY-MM-DD)")
            date.fromisoformat(str(row["effective_from"]))
        out["af_share"] = r.get("af_share") or out["af_share"]
        out["direct_channels"] = [c for c in r.get("direct_channels", out["direct_channels"]) if c]
        for row in r.get("lenders", []):
            if not 0 <= float(row["client_share_pct"]) <= 15:
                raise ValueError("client share % must be 0-15")
            row["lender"] = canonical_lender(row.get("lender"))
            date.fromisoformat(str(row["effective_from"]))
        out["lenders"] = r.get("lenders") or out["lenders"]
        out["gst_pct"] = float(r.get("gst_pct", out["gst_pct"]))
        out["partner_payout_days"] = int(r.get("partner_payout_days", out["partner_payout_days"]))
        g = r.get("gst") or {}
        if g:
            out["gst"]["rate_pct"] = float(g.get("rate_pct", 18))
            cls = g.get("interest_classification", "TAXABLE_SERVICE")
            if cls not in ("TAXABLE_SERVICE", "EXEMPT_VERIFIED"):
                raise ValueError("interest classification must be TAXABLE_SERVICE or EXEMPT_VERIFIED")
            out["gst"]["interest_classification"] = cls
            if g.get("lenders"):
                for x in g["lenders"]:
                    if x.get("af_mode") not in ("direct", "via_lender"):
                        raise ValueError("af_mode must be direct or via_lender")
                    if not (0 <= float(x["pf_share_pct"]) <= 15 and 0 <= float(x["interest_share_pct"]) <= 5):
                        raise ValueError("PF share 0-15%, interest share 0-5% of loan")
                    x["lender"] = canonical_lender(x.get("lender"))
                out["gst"]["lenders"] = g["lenders"]
        if r.get("npa_days") is not None:
            nd = int(r["npa_days"])
            if not 1 <= nd <= 720:
                raise ValueError("NPA days must be 1-720")
            out["npa_days"] = nd
        if r.get("ageing_buckets"):
            out["ageing_buckets"] = ",".join(str(int(x)) for x in str(r["ageing_buckets"]).split(",") if x.strip())
        if r.get("standards") is not None:
            st = {}
            for k, v in (r.get("standards") or {}).items():
                if v is None or v.get("value") in (None, ""):
                    continue
                st[k] = {"value": float(v["value"]),
                         "direction": "lower" if v.get("direction") == "lower" else "higher"}
            out["standards"] = st
        if r.get("lender_limits") is not None:
            out["lender_limits"] = [{"lender": canonical_lender(x["lender"]), "limit": float(x.get("limit") or 0),
                                     "effective_from": x.get("effective_from")}
                                    for x in r["lender_limits"] if x.get("lender")]
        if r.get("charges_share") is not None:
            cs, seen = [], set()
            for x in _upgrade_charges_share([x for x in r["charges_share"] if (x or {}).get("lender")]):
                p = float(x["qm_share_pct"])
                if not 0 <= p <= 100:
                    raise ValueError("charges share 0-100% (QuickMoney keeps)")
                t = str(x.get("charge_type") or "").strip().lower()
                if t not in CHARGE_TYPES:
                    raise ValueError("charges share: charge_type must be bounce or penal")
                ef = str(x.get("effective_from") or _DEFAULT_CHARGE_FROM)[:10]
                date.fromisoformat(ef)
                k = (x["lender"], t, ef)
                if k in seen:
                    raise ValueError(f"charges share: duplicate row for {x['lender']} {t} from {ef}")
                seen.add(k)
                cs.append({"lender": x["lender"], "charge_type": t, "qm_share_pct": p, "effective_from": ef})
            out["charges_share"] = cs
        for m, t in (r.get("targets") or {}).items():
            if len(m) != 7 or m[4] != "-":
                raise ValueError("target months must be YYYY-MM")
            t = t or {}
            tt = {k: float(t[k]) for k in ("disb_amount", "ats", "af_to_disb_pct", "signup_to_af_pct")
                  if t.get(k) not in (None, "")}
            segs = clean_segments(t.get("segments"))
            if segs:   # lender × fresh/repeat targets: the overall target is their sum
                tt.update(segments_overall(segs))
                tt["segments"] = segs
            nums = [v for k, v in tt.items() if k != "segments"]
            if nums and min(nums) <= 0:
                raise ValueError("targets must be positive")
            out["targets"][m] = tt
            if t.get("coll_amount") not in (None, "", 0):
                out["targets"][m]["coll_amount"] = float(t["coll_amount"])
        out["costs"].update({k: (bool(v) if k == "include_whatsapp_cost" else float(v or 0))
                             for k, v in (r.get("costs") or {}).items()})
    except (KeyError, TypeError) as exc:
        raise ValueError(f"malformed rules: missing or invalid {exc}") from exc
    return out


# ── Lender × fresh/repeat targets (11-Dec-2026) ─────────────────────────────

CUSTOMER_TYPES = ("fresh", "repeat")
SEGMENT_METRICS = ("disb_count", "disb_amount", "af")


def clean_segments(segs) -> list[dict]:
    """Validated month targets per lender × customer type:
    [{lender, ctype: fresh|repeat, disb_count, disb_amount, af?}]. Blank rows
    (no lender, or no value at all) are dropped; a segment needs both a
    disbursal count and amount; AF is optional; values ≥ 0."""
    out, seen = [], set()
    for x in segs or []:
        if not isinstance(x, dict) or not str(x.get("lender") or "").strip():
            continue
        vals = {}
        for k in SEGMENT_METRICS:
            v = x.get(k)
            if v in (None, ""):
                continue
            v = float(v)
            if v < 0:
                raise ValueError("segment targets must be ≥ 0")
            vals[k] = v
        if not vals:
            continue
        ct = str(x.get("ctype") or "").strip().lower()
        if ct not in CUSTOMER_TYPES:
            raise ValueError("segment customer type must be fresh or repeat")
        lender = canonical_lender(x["lender"])
        if (lender, ct) in seen:
            raise ValueError(f"duplicate segment target: {lender} {ct}")
        seen.add((lender, ct))
        if not (vals.get("disb_count") and vals.get("disb_amount")) and (vals.get("disb_count") or vals.get("disb_amount")):
            raise ValueError(f"segment {lender} {ct}: give both disbursal count and amount")
        out.append({"lender": lender, "ctype": ct, **vals})
    return out


def segments_overall(segs: list[dict]) -> dict:
    """The month's overall inputs implied by its segment targets: amount =
    Σ amount, ATS = Σ amount ÷ Σ count, and — when every segment has an AF
    target — AF→disb % = Σ count ÷ Σ AF, so the overall chain (daily AF,
    signups) adds up to the segments too."""
    cnt = sum(x.get("disb_count") or 0 for x in segs)
    amt = sum(x.get("disb_amount") or 0 for x in segs)
    if cnt <= 0 or amt <= 0:
        raise ValueError("segment targets need a disbursal count and amount")
    out = {"disb_amount": amt, "ats": amt / cnt}
    if all((x.get("af") or 0) > 0 for x in segs):
        out["af_to_disb_pct"] = 100.0 * cnt / sum(x["af"] for x in segs)
    return out


def _publish_version() -> None:
    try:
        from app.core import cache
        rows = run_query("SELECT max(id) AS id FROM qcm.intel_rules")
        if cache._redis_ok and cache._client is not None and rows and rows[0]["id"]:
            cache._client.set(_REDIS_VERSION_KEY, int(rows[0]["id"]))
    except Exception as exc:  # noqa: BLE001 — the 60 s TTL still bounds staleness
        logger.warning("could not publish rules version: %s", exc)


def save(r: dict, who: str | None = None, note: str | None = None) -> dict:
    """Validate and insert a new rules row; returns the cleaned document."""
    clean = validate(r)
    run_write("INSERT INTO qcm.intel_rules (saved_by, note, rules) VALUES (%s, %s, %s::jsonb)",
              (who, note, json.dumps(clean)))
    invalidate()
    _publish_version()
    return clean


def update(patch: dict, who: str | None = None, note: str | None = None) -> dict:
    """Read-modify-write: apply `patch` (top-level keys; `targets` merged by
    month) on the current rules and save. Used by the pages that edit one part
    of the rules (target inputs, standards, lender limits, NPA days)."""
    base = {k: v for k, v in current().items() if not k.startswith("_")
            and k not in ("pf_rate", "partner_af_share", "partner_window_days")}
    for k, v in (patch or {}).items():
        if k == "targets" and isinstance(v, dict):
            base.setdefault("targets", {}).update(v)
        else:
            base[k] = v
    return save(base, who=who, note=note)


# ── Back-compat constants via PEP 562 ────────────────────────────────────────

def __getattr__(name: str):
    if name == "PF_RATE":
        return current()["pf_rate"]
    if name == "GST":
        return gst_rate()
    if name == "PARTNER_AF_SHARE":
        return current()["partner_af_share"]
    if name == "PARTNER_WINDOW_DAYS":
        return current()["partner_window_days"]
    raise AttributeError(f"module 'app.services._intel_rules' has no attribute {name!r}")


# ── Lender rate lookup (Executive Overview) ──────────────────────────────────

def _matches(name: str, cfg_lender: str) -> bool:
    """Exact match on the canonical full name (portal semantics)."""
    return bool(name) and canonical_lender(name) == canonical_lender(cfg_lender)


def lender_client_share(lender: str, on_date: date | None = None) -> float:
    """Client share (fraction) of the configured row whose effective_from is
    on or before `on_date` (latest such row wins). 0 for an unknown lender."""
    if not lender:
        return 0.0
    best: tuple[date, dict] | None = None
    for row in current().get("lenders", []):
        if not _matches(lender, row.get("lender", "")):
            continue
        try:
            ef = date.fromisoformat(row["effective_from"]) if row.get("effective_from") else date.min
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


def charges_qm_share(rules: dict, lender: str | None, charge_type: str, on_date: date | None = None) -> float:
    """Fraction of a customer charge of `charge_type` ('bounce' | 'penal')
    QuickMoney keeps for `lender`: the charges_share row with the latest
    effective_from on or before `on_date` (the payment date). No row for the
    lender / type (e.g. a new lender) = 1.0 (100% QuickMoney)."""
    best: tuple[date, float] | None = None
    for row in (rules or {}).get("charges_share") or []:
        if row.get("charge_type") != charge_type or not lender or not _matches(lender, row.get("lender", "")):
            continue
        try:
            ef = date.fromisoformat(str(row.get("effective_from") or _DEFAULT_CHARGE_FROM)[:10])
        except ValueError:
            ef = date.min
        if on_date is not None and ef > on_date:
            continue
        if best is None or ef >= best[0]:
            best = (ef, float(row.get("qm_share_pct") or 0) / 100.0)
    return 1.0 if best is None else best[1]


def qm_commission(loan_amount: float, lender: str, on_date: date | None = None) -> float:
    """Executive Overview's flat-rate commission:
    (loan × (pf_rate − client_share)) ÷ (1 + gst), floored at 0. The intel
    pages use the portal's per-loan formula instead (app/services/_sql/intel.py)."""
    rules = current()
    share = lender_client_share(lender, on_date)
    gross = float(loan_amount) * (float(rules["pf_rate"]) - share)
    return max(gross, 0.0) / (1.0 + gst_rate())
