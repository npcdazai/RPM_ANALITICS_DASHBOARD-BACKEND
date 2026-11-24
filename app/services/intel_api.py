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
from datetime import datetime, timezone

from app.core.database import run_query
from app.services._sql import intel as I

THIRD_PARTY = [("PAN verification", "KYC"), ("Email verification", "KYC"), ("Aadhaar eKYC / DigiLocker", "KYC"),
               ("CKYC", "KYC"), ("Face match / selfie", "KYC"), ("Bank account verification", "Banking"),
               ("e-NACH mandate", "Banking"), ("Easebuzz payments (AF & repayments)", "Payments"),
               ("SmartPing WhatsApp", "Communication"), ("SMS / OTP", "Communication")]

_LENDER_JOIN = """
    FROM lending_lender_response_calls c
    JOIN lending_lender_responses r USING (response_id)
    LEFT JOIN (SELECT DISTINCT lender_id, lender_name FROM kyc_profiles
               WHERE lender_name IS NOT NULL) k ON k.lender_id = r.lender_id"""


def _calls(d0: str, d1: str) -> list[dict]:
    return run_query(f"""
        SELECT COALESCE(k.lender_name, r.lender_id) AS lender, c.api_name,
               COUNT(*) AS calls, COUNT(*) FILTER (WHERE c.is_success) AS ok,
               COUNT(*) FILTER (WHERE c.status_code BETWEEN 400 AND 499) AS e4,
               COUNT(*) FILTER (WHERE c.status_code >= 500) AS e5,
               MAX(c.called_at) AS last_call,
               MAX(c.called_at) FILTER (WHERE c.is_success) AS last_ok,
               MAX(c.called_at) FILTER (WHERE NOT c.is_success) AS last_fail
        {_LENDER_JOIN}
        WHERE c.called_at >= %(d0)s::date AND c.called_at < %(d1)s::date + 1
        GROUP BY 1, 2""", {"d0": d0, "d1": d1})


def _baseline() -> dict:
    rows = run_query(f"""
        SELECT COALESCE(k.lender_name, r.lender_id) AS lender, c.api_name,
               COUNT(*) AS calls, COUNT(*) FILTER (WHERE c.is_success) AS ok
        {_LENDER_JOIN}
        WHERE c.called_at >= now() - interval '7 days'
        GROUP BY 1, 2""")
    return {(x["lender"], x["api_name"]): I.r(x["ok"], x["calls"]) for x in rows}


_SIGNALS_SQL = """
    SELECT 'Easebuzz payments (AF & repayments)' AS api, COUNT(*) AS calls,
           COUNT(*) FILTER (WHERE status = 'completed') AS ok, MAX(updated_at) AS last_call
      FROM billing_payments
     WHERE COALESCE(initiated_at, updated_at) >= %(d0)s::date
       AND COALESCE(initiated_at, updated_at) < %(d1)s::date + 1
    UNION ALL
    SELECT 'e-NACH mandate', COUNT(*), COUNT(*) FILTER (WHERE status = 'authorized'), MAX(updated_at)
      FROM lending_mandates WHERE created_at >= %(d0)s::date AND created_at < %(d1)s::date + 1
    UNION ALL
    SELECT 'Email verification', COUNT(*) FILTER (WHERE rejection_reason ILIKE '%%email%%'),
           COUNT(*) FILTER (WHERE rejection_reason ILIKE '%%email%%' AND rejection_reason NOT ILIKE '%%limit exceeded%%'),
           MAX(last_activity_at) FILTER (WHERE rejection_reason ILIKE '%%limit exceeded%%')
      FROM journey_workflows WHERE is_rejected AND created_at >= %(d0)s::date AND created_at < %(d1)s::date + 1
    UNION ALL
    SELECT 'PAN verification', COUNT(*) FILTER (WHERE rejection_reason ILIKE '%%pan%%'),
           COUNT(*) FILTER (WHERE rejection_reason ILIKE '%%pan%%'
                            AND rejection_reason NOT ILIKE ANY (ARRAY['%%service unavailable%%', '%%source down%%'])),
           MAX(last_activity_at) FILTER (WHERE rejection_reason ILIKE ANY (ARRAY['%%service unavailable%%', '%%source down%%']))
      FROM journey_workflows WHERE is_rejected AND created_at >= %(d0)s::date AND created_at < %(d1)s::date + 1"""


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
    calls = _calls(d0, d1)
    bmap = _baseline()
    now = datetime.now(timezone.utc)
    rows = []
    for r in calls:
        sr, b = I.r(r["ok"], r["calls"]), bmap.get((r["lender"], r["api_name"]))
        rows.append({"lender": I.lender_name(r["lender"]), "api": r["api_name"], "status": _status(r, sr, b, now),
                     "calls": int(r["calls"]), "success": sr, "baseline": b, "e4": int(r["e4"]), "e5": int(r["e5"]),
                     "last_call": r["last_call"], "last_ok": r["last_ok"], "last_fail": r["last_fail"]})
    rows.sort(key=lambda x: ({"Down": 0, "Degraded": 1, "OK": 2}[x["status"]], x["lender"], -x["calls"]))

    smap = {s["api"]: s for s in run_query(_SIGNALS_SQL, {"d0": d0, "d1": d1})}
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
