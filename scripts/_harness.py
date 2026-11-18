"""Phase 0 golden-harness primitives: HTTP, auth, snapshot IO, tier compare.

This module has no CLI — see scripts/golden.py. Kept separate so the CLI stays
short enough to read in one screen and so individual pieces (normalize_body,
csv_fingerprint, …) are importable from a REPL during triage.

Design pins:
  * **Live uvicorn only.** No TestClient — three-layer-refactor.md §4 insists
    because we need the real cache, the real require_auth, and the real
    uvicorn JSON encoder in the loop.
  * **Canonical JSON.** Every snapshot is json.dumps(sort_keys=True, indent=2,
    ensure_ascii=False). A diff with `git diff --no-index` is then meaningful.
  * **No external deps beyond requests.** The backend already pins it (2.31.0).
"""
from __future__ import annotations

import csv
import io
import json
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

import requests
from dotenv import load_dotenv


# ── config / paths ───────────────────────────────────────────────────────────
HERE = Path(__file__).resolve().parent
SNAPSHOT_ROOT = HERE / "snapshots"
LOCAL_CONFIG = HERE / ".golden.local.json"

# Load the same .env the backend reads (QuickMoney_Backend_CMS/.env), so
# AUTH_USERNAME/AUTH_PASSWORD/REDIS_URL/etc. are available to the harness
# without re-exporting them. override=False leaves any value already set
# in the shell untouched, so CI / per-invocation flags still win.
load_dotenv(HERE.parent / ".env", override=False)


# ── auth ─────────────────────────────────────────────────────────────────────
def login(base_url: str, username: str, password: str, timeout: float = 30.0) -> str:
    """POST /api/auth/login and return the bearer token.

    Fails loudly: the whole harness is pointless without auth.
    """
    r = requests.post(
        f"{base_url}/api/auth/login",
        json={"username": username, "password": password},
        timeout=timeout,
    )
    if r.status_code != 200:
        raise SystemExit(
            f"login failed: {r.status_code} {r.text[:200]}\n"
            f"Check AUTH_USERNAME / AUTH_PASSWORD and that the server is up."
        )
    tok = r.json().get("access_token")
    if not tok:
        raise SystemExit(f"login response missing access_token: {r.text[:200]}")
    return tok


# ── route-slug / snapshot filename ───────────────────────────────────────────
_SLUG_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


def route_slug(path: str, qs: dict[str, Any]) -> str:
    """Short, filesystem-safe id for (path, query-dict). Keys sorted so the
    same variant always lands on the same filename across runs."""
    key = path
    if qs:
        parts = [f"{k}={qs[k]}" for k in sorted(qs)]
        key = f"{key}?{'&'.join(parts)}"
    # Strip leading /api/ to keep names short; replace /, ?, & with -.
    s = _SLUG_SAFE.sub("-", key.lstrip("/"))
    return s.strip("-")


def snapshot_path(tag: str, slug: str, ext: str = "json") -> Path:
    return SNAPSHOT_ROOT / tag / f"{slug}.{ext}"


# ── canonical JSON ───────────────────────────────────────────────────────────
def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, indent=2, ensure_ascii=False) + "\n"


# ── normalization (tier 2) ───────────────────────────────────────────────────
# A loose ISO-ish date/datetime recogniser. serialize_rows (str(v)) emits
# "2026-10-23 14:30:00[.ffffff]"; _json_default (isoformat) emits
# "2026-10-23T14:30:00". Both must blur to <X>.
_ISO_DATE = re.compile(
    r"^\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:?\d{2})?)?$"
)
_SENTINEL = "<X>"


def normalize_body(body: Any, volatile_keys: Iterable[str]) -> Any:
    """Return a copy of `body` with volatile fields blurred.

    Rules:
      * Any key in `volatile_keys` → value replaced with "<X>".
      * Any leaf string matching an ISO date / datetime shape → "<X>".
      * Numbers, bools, None pass through untouched (deliberately — the
        normalized tier is for shape, not value drift).
    """
    vol = set(volatile_keys)

    def walk(v: Any, parent_key: str | None = None) -> Any:
        if isinstance(v, dict):
            return {k: (_SENTINEL if k in vol else walk(v[k], k)) for k in v}
        if isinstance(v, list):
            return [walk(x, parent_key) for x in v]
        if isinstance(v, str) and _ISO_DATE.match(v):
            return _SENTINEL
        return v

    return walk(body)


# ── structural compare (tier 3) ──────────────────────────────────────────────
def structural_shape(body: Any) -> Any:
    """Reduce `body` to its shape: dict → sorted key set + per-key shape,
    list → list-of-shapes (first+last element shape, length-bucketed), leaf
    → its type name. Used by the structural tier where values legitimately
    churn (hourly buckets, today/yesterday snapshots).

    Two bodies with the same `structural_shape` have the same keys at the
    same depth and the same types at the leaves. Values are discarded.
    """
    if isinstance(body, dict):
        return {"__t": "dict",
                "keys": {k: structural_shape(body[k]) for k in sorted(body)}}
    if isinstance(body, list):
        n = len(body)
        bucket = "0" if n == 0 else "1" if n == 1 else "many"
        head = structural_shape(body[0]) if n else None
        return {"__t": "list", "size": bucket, "elem": head}
    if body is None:
        return "none"
    return type(body).__name__


# ── CSV fingerprint (tier 4, export only) ────────────────────────────────────
def csv_fingerprint(raw: bytes, show: int = 5) -> dict[str, Any]:
    """Reduce a CSV response body to a fingerprint:
      header row (list[str]), total data-row count, first/last `show` rows.
    Picked instead of hashing the full body because the file is streamed and
    row order inside a batch depends on Postgres planner choices on an
    unindexed secondary sort — a hash would flap.
    """
    text = raw.decode("utf-8", errors="replace")
    reader = csv.reader(io.StringIO(text))
    rows = list(reader)
    if not rows:
        return {"header": [], "row_count": 0, "first": [], "last": []}
    header, data = rows[0], rows[1:]
    return {
        "header": header,
        "row_count": len(data),
        "first": data[:show],
        "last": data[-show:] if len(data) > show else [],
    }


# ── capture + compare ────────────────────────────────────────────────────────
@dataclass
class Capture:
    path: str
    qs: dict[str, Any]
    status: int
    content_type: str
    body: Any            # parsed JSON for JSON routes, dict (fingerprint) for csv
    tier: str
    cacheable: bool


def _coerce_query(qs: dict[str, Any]) -> dict[str, str]:
    return {k: str(v) for k, v in qs.items()}


def hit(
    session: requests.Session,
    base_url: str,
    path: str,
    qs: dict[str, Any],
    *,
    tier: str,
    cacheable: bool,
    allow_status: tuple[int, ...] = (200,),
    timeout: float = 600.0,
) -> Capture:
    """Call one endpoint, return a Capture.

    The golden harness pins *current* behavior, bug or not. A 500 is still
    a snapshot: later verify runs will fail if the response changes shape or
    status. `allow_status` is only used downstream to decide whether to try
    `r.json()` or record `{__status, detail}` — it never aborts the capture.

    Streams CSV routes into memory bounded only by the server's own
    EXPORT_MAX_ROWS cap. If that grows in production, raise `timeout` here.
    """
    url = f"{base_url}{path}"
    r = session.get(url, params=_coerce_query(qs), timeout=timeout)
    ct = r.headers.get("content-type", "")
    if tier == "csv":
        body: Any = csv_fingerprint(r.content)
    elif r.status_code == 200 or r.status_code in allow_status:
        try:
            body = r.json()
        except ValueError:
            # Non-JSON response at an "allowed" status — record the raw text.
            body = {"__status": r.status_code, "detail": r.text[:400]}
    else:
        body = {"__status": r.status_code, "detail": r.text[:400]}
    return Capture(path=path, qs=qs, status=r.status_code,
                   content_type=ct.split(";")[0].strip(),
                   body=body, tier=tier, cacheable=cacheable)


def capture_payload(cap: Capture) -> dict[str, Any]:
    """What gets written to disk."""
    return {
        "path": cap.path,
        "query": cap.qs,
        "status": cap.status,
        "content_type": cap.content_type,
        "tier": cap.tier,
        "cacheable": cap.cacheable,
        "body": cap.body,
    }


def comparable(cap: Capture) -> Any:
    """Reduce `cap.body` to the shape used for diffing in `cap.tier`."""
    body = cap.body
    if cap.tier == "raw":
        return body
    if cap.tier == "normalized":
        return normalize_body(body, _volatile_for_capture(cap))
    if cap.tier == "structural":
        return structural_shape(body)
    if cap.tier == "csv":
        return body   # already a fingerprint
    raise ValueError(f"unknown tier: {cap.tier!r}")


# The route table has the volatile list; _harness is intentionally decoupled.
# We stash it on the Capture via `cap.volatile` (set in golden.py before
# comparable() is called).
def _volatile_for_capture(cap: Capture) -> list[str]:
    return getattr(cap, "volatile", []) or []


# ── snapshot IO ──────────────────────────────────────────────────────────────
def write_snapshot(tag: str, slug: str, cap: Capture, *, volatile: list[str]) -> Path:
    p = snapshot_path(tag, slug)
    p.parent.mkdir(parents=True, exist_ok=True)
    cap.volatile = volatile   # for comparable()
    payload = capture_payload(cap)
    # Store the comparison-reduced body ALONGSIDE the raw body so humans
    # can read either. The verify step reads back "comparable" and diffs.
    payload["comparable"] = comparable(cap)
    p.write_text(canonical_json(payload), encoding="utf-8")
    return p


def read_snapshot(tag: str, slug: str) -> dict[str, Any] | None:
    p = snapshot_path(tag, slug)
    if not p.exists():
        return None
    return json.loads(p.read_text(encoding="utf-8"))


# ── local config (reserved for future parameterized routes) ─────────────────
def load_local_config() -> dict[str, Any]:
    if not LOCAL_CONFIG.exists():
        return {}
    return json.loads(LOCAL_CONFIG.read_text(encoding="utf-8"))


# ── small utilities ──────────────────────────────────────────────────────────
def human_duration(secs: float) -> str:
    return f"{secs:.1f}s" if secs < 60 else f"{int(secs // 60)}m{int(secs % 60):02d}s"


def eprint(*a: Any) -> None:
    print(*a, file=sys.stderr)
