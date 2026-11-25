"""API monitoring — Mis_portal_manish/intel/ops.py:702-787 (page_api) + its
"What's needed" (metrics.ops_needs, metrics.py:1761-1764).

"Are lender and third-party APIs working right now?"

Reads the operational tables directly (lending_lender_response_calls,
lending_lender_responses, kyc_profiles, billing_payments, lending_mandates,
journey_workflows) — the one intel page that does (INTEL_PORT_PLAN.md, page
24). The router caps the range at 31 days, so the lender-call scans stay on
the `called_at` index. Every value is a bound parameter (the portal
interpolated d0 / d1 into the SQL).
"""
import threading
import time
from datetime import date, datetime, timezone

from app.core.database import run_query
from app.services._sql import intel as I

THIRD_PARTY = [("PAN verification", "KYC"), ("Email verification", "KYC"), ("Aadhaar eKYC / DigiLocker", "KYC"),
               ("CKYC", "KYC"), ("Face match / selfie", "KYC"), ("Bank account verification", "Banking"),
               ("e-NACH mandate", "Banking"), ("Easebuzz payments (AF & repayments)", "Payments"),
               ("SmartPing WhatsApp", "Communication"), ("SMS / OTP", "Communication")]

# lender_id → lender_name pairs (SELECT DISTINCT … FROM kyc_profiles). Reference
# data: 2 rows today, but the lookup seq-scans all ~524k KYC rows — and, inlined
# as a join subquery, once per parallel worker (3 × ~1.6 s per statement,
# measured 2026-11-25). Fetched once and kept in-process for _PAIRS_TTL.
_PAIRS_TTL = 600.0
_pairs_cache: dict = {"at": 0.0, "pairs": None}
_pairs_lock = threading.Lock()


def _lender_pairs() -> tuple[list[str], list[str]]:
    now = time.monotonic()
    with _pairs_lock:
        if _pairs_cache["pairs"] is not None and now - _pairs_cache["at"] < _PAIRS_TTL:
            return _pairs_cache["pairs"]
    rows = run_query("SELECT DISTINCT lender_id, lender_name FROM kyc_profiles WHERE lender_name IS NOT NULL")
    pairs = ([r["lender_id"] for r in rows], [r["lender_name"] for r in rows])
    with _pairs_lock:
        _pairs_cache.update(at=now, pairs=pairs)
    return pairs


_LENDER_JOIN = """
    FROM lending_lender_response_calls c
    JOIN lending_lender_responses r USING (response_id)
    LEFT JOIN unnest(%(k_ids)s::text[], %(k_names)s::text[]) AS k(lender_id, lender_name)
           ON k.lender_id = r.lender_id"""


def _calls_and_baseline(d0: str, d1: str) -> tuple[list[dict], dict]:
    """The period's per-(lender, API) call stats and the last-7-days success
    rate (baseline), from ONE scan of the call log over both windows (they
    overlap almost entirely) instead of two. Same groups and values as the
    two separate statements: a group is in `calls` only if it has a call in
    the period, in the baseline only if it has one in the last 7 days."""
    ids, names = _lender_pairs()
    rows = run_query(f"""
        WITH x AS (
            SELECT COALESCE(k.lender_name, r.lender_id) AS lender, c.api_name, c.called_at, c.is_success,
                   c.status_code,
                   (c.called_at >= %(d0)s::date AND c.called_at < %(d1)s::date + 1) AS in_p,
                   (c.called_at >= now() - interval '7 days') AS in_b
            {_LENDER_JOIN}
            WHERE (c.called_at >= %(d0)s::date AND c.called_at < %(d1)s::date + 1)
               OR c.called_at >= now() - interval '7 days'
        )
        SELECT lender, api_name,
               COUNT(*) FILTER (WHERE in_p) AS calls, COUNT(*) FILTER (WHERE in_p AND is_success) AS ok,
               COUNT(*) FILTER (WHERE in_p AND status_code BETWEEN 400 AND 499) AS e4,
               COUNT(*) FILTER (WHERE in_p AND status_code >= 500) AS e5,
               MAX(called_at) FILTER (WHERE in_p) AS last_call,
               MAX(called_at) FILTER (WHERE in_p AND is_success) AS last_ok,
               MAX(called_at) FILTER (WHERE in_p AND NOT is_success) AS last_fail,
               COUNT(*) FILTER (WHERE in_b) AS b_calls, COUNT(*) FILTER (WHERE in_b AND is_success) AS b_ok
        FROM x
        GROUP BY 1, 2""", {"d0": d0, "d1": d1, "k_ids": ids, "k_names": names})
    calls = [r for r in rows if r["calls"]]
    base = {(r["lender"], r["api_name"]): I.r(r["b_ok"], r["b_calls"]) for r in rows if r["b_calls"]}
    return calls, base


def _calls(d0: str, d1: str) -> list[dict]:
    return _calls_and_baseline(d0, d1)[0]


def _baseline() -> dict:
    today = datetime.now(timezone.utc).date().isoformat()
    return _calls_and_baseline(today, today)[1]


# Easebuzz window: COALESCE(initiated_at, updated_at) in [d0, d1]. Written as
# an OR of two index-usable conditions (same rows: initiated_at in range, or
# initiated_at NULL and updated_at in range) for short ranges — 7 days:
# 4.4 s → 0.56 s, today: 5.0 s → 0.03 s (idx_payments_initiated instead of a
# 900 MB seq scan). Past ~15 days the index path reads half the table and the
# original seq-scan form is faster (30 days: 3.9 s vs 5.2 s), so it is kept.
_PAY_RANGE_SHORT = """(initiated_at >= %(d0)s::date AND initiated_at < %(d1)s::date + 1)
        OR (initiated_at IS NULL AND updated_at >= %(d0)s::date AND updated_at < %(d1)s::date + 1)"""
_PAY_RANGE_LONG = """COALESCE(initiated_at, updated_at) >= %(d0)s::date
       AND COALESCE(initiated_at, updated_at) < %(d1)s::date + 1"""
_SHORT_RANGE_DAYS = 15

# The Email and PAN rows read the same rejected workflows of the period: one
# CTE referenced twice is materialised once → one scan of journey_workflows
# instead of two (same rows, same aggregates).
_SIGNALS_SQL = """
    WITH rej AS MATERIALIZED (
        SELECT rejection_reason, last_activity_at FROM journey_workflows
         WHERE is_rejected AND created_at >= %(d0)s::date AND created_at < %(d1)s::date + 1
    )
    SELECT 'Easebuzz payments (AF & repayments)' AS api, COUNT(*) AS calls,
           COUNT(*) FILTER (WHERE status = 'completed') AS ok, MAX(updated_at) AS last_call
      FROM billing_payments
     WHERE {pay_range}
    UNION ALL
    SELECT 'e-NACH mandate', COUNT(*), COUNT(*) FILTER (WHERE status = 'authorized'), MAX(updated_at)
      FROM lending_mandates WHERE created_at >= %(d0)s::date AND created_at < %(d1)s::date + 1
    UNION ALL
    SELECT 'Email verification', COUNT(*) FILTER (WHERE rejection_reason ILIKE '%%email%%'),
           COUNT(*) FILTER (WHERE rejection_reason ILIKE '%%email%%' AND rejection_reason NOT ILIKE '%%limit exceeded%%'),
           MAX(last_activity_at) FILTER (WHERE rejection_reason ILIKE '%%limit exceeded%%')
      FROM rej
    UNION ALL
    SELECT 'PAN verification', COUNT(*) FILTER (WHERE rejection_reason ILIKE '%%pan%%'),
           COUNT(*) FILTER (WHERE rejection_reason ILIKE '%%pan%%'
                            AND rejection_reason NOT ILIKE ANY (ARRAY['%%service unavailable%%', '%%source down%%'])),
           MAX(last_activity_at) FILTER (WHERE rejection_reason ILIKE ANY (ARRAY['%%service unavailable%%', '%%source down%%']))
      FROM rej"""


def _status(r, sr, b, now) -> str:
    """ops.py:731-733."""
    idle = (now - r["last_ok"]).total_seconds() / 60 if r["last_ok"] is not None else None
    if r["last_ok"] is None or (idle is not None and idle > 120 and r["last_fail"] is not None
                                and r["last_fail"] > r["last_ok"]):
        return "Down"
    if (b is not None and sr is not None and sr < b - 15) or (r["e5"] and r["e5"] / r["calls"] > 0.05):
        return "Degraded"
    return "OK"


def page(f: dict) -> dict:
    d0, d1 = f["d0"], f["d1"]
    calls, bmap = _calls_and_baseline(d0, d1)   # one scan for both windows
    now = datetime.now(timezone.utc)
    rows = []
    for r in calls:
        sr, b = I.r(r["ok"], r["calls"]), bmap.get((r["lender"], r["api_name"]))
        rows.append({"lender": I.lender_name(r["lender"]), "api": r["api_name"], "status": _status(r, sr, b, now),
                     "calls": int(r["calls"]), "success": sr, "baseline": b, "e4": int(r["e4"]), "e5": int(r["e5"]),
                     "last_call": r["last_call"], "last_ok": r["last_ok"], "last_fail": r["last_fail"]})
    rows.sort(key=lambda x: ({"Down": 0, "Degraded": 1, "OK": 2}[x["status"]], x["lender"], -x["calls"]))

    short = (date.fromisoformat(d1) - date.fromisoformat(d0)).days + 1 <= _SHORT_RANGE_DAYS
    sql = _SIGNALS_SQL.replace("{pay_range}", _PAY_RANGE_SHORT if short else _PAY_RANGE_LONG)
    smap = {s["api"]: s for s in run_query(sql, {"d0": d0, "d1": d1})}
    tp = []
    for nm, cat in THIRD_PARTY:
        s = smap.get(nm)
        if s is None:
            tp.append({"api": nm, "cat": cat, "status": "Not connected", "calls": None, "success": None, "last": None,
                       "note": "Connect its health endpoint / logs to monitor"})
        elif nm in ("Email verification", "PAN verification"):
            fails = (s["calls"] or 0) - (s["ok"] or 0)
            tp.append({"api": nm, "cat": cat, "status": "Degraded" if fails else "OK", "calls": s["calls"],
                       "success": None, "last": s["last_call"],
                       "note": f"{fails} customers rejected because the service errored (limit exceeded / source down)"
                       if fails else "no service-error rejections in period (signal from rejection reasons)"})
        else:
            tp.append({"api": nm, "cat": cat, "status": "OK" if s["calls"] else "No traffic", "calls": s["calls"],
                       "success": I.r(s["ok"], s["calls"]), "last": s["last_call"],
                       "note": "completed ÷ initiated (includes customers who abandoned)" if "Easebuzz" in nm
                       else "authorized ÷ created (includes customers who abandoned)"})
    down = sum(x["status"] == "Down" for x in rows)
    deg = sum(x["status"] == "Degraded" for x in rows)
    tot_calls = sum(int(x["calls"]) for x in calls)
    tot_ok = sum(int(x["ok"]) for x in calls)
    return {
        "kpis": [I.kpi("Lender APIs monitored", len(rows), note=f"{len({x['lender'] for x in rows})} lenders",
                       group="Lender APIs"),
                 I.kpi("Down", down, note="no success recently, failing now"),
                 I.kpi("Degraded", deg, note="success rate 15pp below its 7-day normal or >5% 5xx"),
                 I.kpi("Calls in period", tot_calls, note=f"{I.r(tot_ok, tot_calls) or 0:.1f}% success")],
        "sections": [
            I.table("Lender APIs (from our lender API call log)",
                    [I.col("lender", "Lender", "text"), I.col("api", "API", "text"), I.col("status", "Status", "apistatus"),
                     I.col("calls", "Calls"), I.col("success", "Success %", "pct"), I.col("baseline", "7-day normal %", "pct"),
                     I.col("e4", "4xx"), I.col("e5", "5xx"), I.col("last_call", "Last call", "text"),
                     I.col("last_ok", "Last success", "text"), I.col("last_fail", "Last failure", "text")], rows,
                    note="Live from lending_lender_response_calls (every call QuickMoney makes to Fintree / Ruloans). Some APIs normally "
                         "fail often (e.g. approve_loan is polled until the lender decides), so status compares each API with its own "
                         "7-day normal. Alerts / thresholds and health-check pings can be added when you share the API details."),
            I.table("Third-party APIs",
                    [I.col("api", "Service", "text"), I.col("cat", "Category", "text"), I.col("status", "Status", "apistatus"),
                     I.col("calls", "Volume"), I.col("success", "Success %", "pct"), I.col("last", "Last event", "text"),
                     I.col("note", "How it is measured", "text")], tp,
                    note="Layout ready for all third-party providers. Where we already have data (payments, mandates, rejections caused "
                         "by service errors) it is filled in; the rest will show live status once their APIs / logs are connected."),
        ],
        "needs": [I.need("Third-party API logs / health endpoints",
                         "PAN, email, eKYC, CKYC, face match, bank verification, SMS show 'Not connected'",
                         "share the provider names, endpoints and where their logs are stored"),
                  I.need("Alert thresholds & recipients", "statuses are shown but nobody is alerted",
                         "tell us thresholds and who to alert (email / WhatsApp)")],
    }
