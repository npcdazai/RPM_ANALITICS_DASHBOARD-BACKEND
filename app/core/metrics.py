"""Application metrics (Prometheus) and application-level slow-query logging.

Everything here is in-process and cheap. Nothing here talks to the database or
to Redis, so metrics keep working when either is down.

Multi-worker deployments
    uvicorn/PM2 run several worker processes behind one port, so a scrape hits a
    random worker. Set ``PROMETHEUS_MULTIPROC_DIR`` to an empty, writable
    directory (wiped on each deploy) before the workers start, and the
    ``/metrics`` endpoint aggregates every worker's samples. Without it, each
    scrape shows only the worker that answered — fine for local development.

What is exported
    qm_http_request_duration_seconds{method,route,status}   histogram (P50/P95/P99
        via histogram_quantile). `route` is the route *template*, never the raw
        path, so cardinality stays bounded.
    qm_db_query_duration_seconds{pool,caller}               histogram
    qm_db_slow_queries_total{pool,caller}                   counter
    qm_db_pool_connections{pool,state}                       gauge (in_use / max)
    qm_cache_requests_total{result}                          counter
        result = hit | stale | miss | wait | bypass
    qm_auth_cache_total{result}                              counter
        result = hit | miss | bypass | error
    qm_rate_limit_total{outcome}                             counter
        outcome = allowed | limited | fail_open

Slow-query logging
    Queries slower than ``SLOW_QUERY_MS`` (default 1000) are logged as one JSON
    line with a fingerprint and a literal-stripped SQL head. Bound parameter
    values are NEVER logged — they can hold customer data.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sys

from prometheus_client import (
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    CONTENT_TYPE_LATEST,
    generate_latest,
)

logger = logging.getLogger("rpm.metrics")
slow_logger = logging.getLogger("rpm.slowquery")

_MULTIPROC = bool(os.getenv("PROMETHEUS_MULTIPROC_DIR"))

SLOW_QUERY_MS = int(os.getenv("SLOW_QUERY_MS", "1000"))

# Buckets cover cached hits (~ms) up to the 180 s statement timeout.
_LATENCY_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0,
                    10.0, 30.0, 60.0, 120.0, 180.0)

HTTP_LATENCY = Histogram(
    "qm_http_request_duration_seconds",
    "HTTP request latency by route template.",
    ("method", "route", "status"),
    buckets=_LATENCY_BUCKETS,
)
DB_LATENCY = Histogram(
    "qm_db_query_duration_seconds",
    "Database statement latency by calling function.",
    ("pool", "caller"),
    buckets=_LATENCY_BUCKETS,
)
DB_SLOW = Counter(
    "qm_db_slow_queries_total",
    "Statements slower than SLOW_QUERY_MS.",
    ("pool", "caller"),
)
_pool_gauge_kwargs = {"multiprocess_mode": "livesum"} if _MULTIPROC else {}
DB_POOL = Gauge(
    "qm_db_pool_connections",
    "Connections per pool: in_use and max (per worker; summed across live workers).",
    ("pool", "state"),
    **_pool_gauge_kwargs,
)
CACHE_REQUESTS = Counter(
    "qm_cache_requests_total",
    "Endpoint cache lookups by result.",
    ("result",),
)
AUTH_CACHE = Counter(
    "qm_auth_cache_total",
    "Auth-state cache lookups by result.",
    ("result",),
)
RATE_LIMIT = Counter(
    "qm_rate_limit_total",
    "Rate-limit decisions.",
    ("outcome",),
)


def render() -> tuple[bytes, str]:
    """Return (body, content_type) for the /metrics endpoint."""
    if _MULTIPROC:
        from prometheus_client import multiprocess
        registry = CollectorRegistry()
        multiprocess.MultiProcessCollector(registry)
        return generate_latest(registry), CONTENT_TYPE_LATEST
    return generate_latest(), CONTENT_TYPE_LATEST


# ── Query fingerprinting (no literals, no params) ───────────────────────────
_RE_STR = re.compile(r"'(?:[^']|'')*'")
_RE_NUM = re.compile(r"\b\d+(?:\.\d+)?\b")
_RE_WS = re.compile(r"\s+")


def sql_shape(sql: str, limit: int = 160) -> str:
    """Whitespace-collapsed SQL with string and numeric literals replaced by `?`.
    Interpolated f-string values (dates, lender tokens) are literals, so they
    are stripped too."""
    s = _RE_STR.sub("?", sql or "")
    s = _RE_NUM.sub("?", s)
    s = _RE_WS.sub(" ", s).strip()
    return s[:limit]


def sql_fingerprint(sql: str) -> str:
    full = _RE_WS.sub(" ", _RE_NUM.sub("?", _RE_STR.sub("?", sql or ""))).strip()
    return hashlib.sha1(full.encode("utf-8")).hexdigest()[:12]


def caller_name(skip_modules: tuple[str, ...] = ("app.core.database", "app.core.metrics")) -> str:
    """`module.function` of the first frame outside the DB layer — i.e. the
    repository function that issued the query. Bounded set → safe label."""
    f = sys._getframe(1)
    while f is not None:
        mod = f.f_globals.get("__name__", "")
        if mod not in skip_modules:
            short = mod.rsplit(".", 1)[-1]
            return f"{short}.{f.f_code.co_name}"
        f = f.f_back
    return "unknown"


def observe_query(pool: str, sql: str, seconds: float, rows: int | None, caller: str) -> None:
    DB_LATENCY.labels(pool, caller).observe(seconds)
    ms = seconds * 1000.0
    if ms >= SLOW_QUERY_MS:
        DB_SLOW.labels(pool, caller).inc()
        slow_logger.warning(json.dumps({
            "event": "slow_query",
            "pool": pool,
            "caller": caller,
            "ms": int(ms),
            "rows": rows,
            "fingerprint": sql_fingerprint(sql),
            "sql": sql_shape(sql),
        }, separators=(",", ":")))


def set_pool(pool: str, in_use: int, maximum: int) -> None:
    DB_POOL.labels(pool, "in_use").set(in_use)
    DB_POOL.labels(pool, "max").set(maximum)
