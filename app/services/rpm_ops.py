"""RapidMoney Admin / Ops telemetry: API monitoring & BRE performance.

Strictly read-only against RapidMoney production (`rpm_db`):
  - API Monitoring: `rapidmoney_lender_response_calls_table` + `rapidmoney_lender_responses_table`
    plus gateway / workflow signals from `rapidmoney_transactions_table`,
    `rapidmoney_loans_table`, and `rapidmoney_workflows_table`.
  - BRE Performance: `rapidmoney_loan_bre_evaluation_table` + `rapidmoney_bre_summary_table`.

Zero borrower PII is selected or returned.
"""

from __future__ import annotations

import datetime as dt

from app.core.rpm_db import rpm_one, rpm_query
from app.services.rpm_analytics import _pct

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
MAX_API_DAYS = 31

_LENDER_MAP = {
    "68fcfa4d6fd52e1c9f2d52b5": "RULOANS FINANCIAL SERVICES P LTD",
    "6a4e7e9e235c8b40d6894cf3": "FINTREE FINANCE PRIVATE LIMITED",
    "6aad23d961277ed0dc5ab8e7": "EMKAY CONSULTANTS LIMITED",
}

_LIMIT_ORDER = ["<5K", "5-10K", "10-20K", "20-50K", "50-100K", "100K+"]
_PT_ORDER = ["<100ms", "100-500ms", "500ms-1s", "1-5s", "5-10s", "10s+"]


def today_ist() -> dt.date:
    return dt.datetime.now(IST).date()


def now_ist() -> dt.datetime:
    return dt.datetime.now(IST)


def _d(val: str | None, fallback: dt.date) -> dt.date:
    if not val:
        return fallback
    return dt.date.fromisoformat(str(val)[:10])


def _f(v) -> float:
    return float(v or 0)


def _i(v) -> int:
    return int(v or 0)


# ===========================================================================
# ADMIN / OPS — API MONITORING (/rapidmoney/api)
# ===========================================================================

def api_monitoring(d0: str | None = None, d1: str | None = None, lender: str | None = None) -> dict:
    """Lender & third-party API health over [d0, d1] (capped at last 31 days)."""
    now = now_ist().replace(tzinfo=None)
    td = now.date()
    d1_d = _d(d1, td)
    d0_d = _d(d0, d1_d - dt.timedelta(days=6))
    if d0_d > d1_d:
        d0_d, d1_d = d1_d, d0_d

    clamped = False
    if (d1_d - d0_d).days + 1 > MAX_API_DAYS:
        d0_d = d1_d - dt.timedelta(days=MAX_API_DAYS - 1)
        clamped = True

    lender_id_filter = None
    if lender:
        for lid, lname in _LENDER_MAP.items():
            if lname == lender:
                lender_id_filter = lid
                break

    base_start = min(d0_d, td - dt.timedelta(days=6))

    # Single contiguous index scan over rapidmoney_lender_response_calls_table for BOTH endpoint stats + daily trend
    calls_agg = rpm_query(
        """
        WITH scoped_calls AS MATERIALIZED (
            SELECT
                c.response_id,
                c.api_name,
                c.is_success,
                c.status_code,
                c.called_at,
                (c.called_at >= %(d0)s::date AND c.called_at < %(d1)s::date + 1) AS in_p,
                (c.called_at >= CURRENT_DATE - interval '7 days') AS in_b
            FROM rapidmoney_lender_response_calls_table c
            WHERE c.called_at >= %(base_start)s::date
              AND c.called_at < %(d1)s::date + 1
        )
        SELECT
            'ep'::text AS kind,
            r.lender_id,
            sc.api_name,
            NULL::text AS day,
            COUNT(*) FILTER (WHERE sc.in_p) AS calls,
            COUNT(*) FILTER (WHERE sc.in_p AND sc.is_success) AS ok,
            COUNT(*) FILTER (WHERE sc.in_p AND sc.status_code BETWEEN 400 AND 499) AS e4,
            COUNT(*) FILTER (WHERE sc.in_p AND sc.status_code >= 500) AS e5,
            MAX(sc.called_at) FILTER (WHERE sc.in_p) AS last_call,
            MAX(sc.called_at) FILTER (WHERE sc.in_p AND sc.is_success) AS last_ok,
            MAX(sc.called_at) FILTER (WHERE sc.in_p AND NOT sc.is_success) AS last_fail,
            COUNT(*) FILTER (WHERE sc.in_b) AS b_calls,
            COUNT(*) FILTER (WHERE sc.in_b AND sc.is_success) AS b_ok
        FROM scoped_calls sc
        JOIN rapidmoney_lender_responses_table r ON r.response_id = sc.response_id
        WHERE (%(lid)s IS NULL OR r.lender_id = %(lid)s)
        GROUP BY 2, 3
        HAVING COUNT(*) FILTER (WHERE sc.in_p) > 0
        UNION ALL
        SELECT
            'day'::text,
            NULL,
            NULL,
            to_char(date_trunc('day', sc.called_at), 'YYYY-MM-DD'),
            COUNT(*),
            COUNT(*) FILTER (WHERE sc.is_success),
            0, 0, NULL, NULL, NULL, 0, 0
        FROM scoped_calls sc
        WHERE sc.in_p
        GROUP BY 4
        ORDER BY 4 NULLS FIRST
        """,
        {"base_start": base_start, "d0": d0_d, "d1": d1_d, "lid": lender_id_filter},
    )
    call_rows = [r for r in calls_agg if r["kind"] == "ep"]
    hourly_rows = [{"day": r["day"], "calls": r["calls"], "ok": r["ok"], "fail": _i(r["calls"]) - _i(r["ok"])} for r in calls_agg if r["kind"] == "day"]

    # Combined single-pass signals across transactions, loans, and workflows
    tx_sigs = rpm_query(
        """
        SELECT transaction_type,
               COUNT(*) AS calls,
               COUNT(*) FILTER (WHERE status = 'completed') AS ok,
               MAX(created_at) AS last_ev
        FROM rapidmoney_transactions_table
        WHERE transaction_type IN ('assessment_fee', 'loan_repayment')
          AND created_at >= %(d0)s::date AND created_at < %(d1)s::date + 1
        GROUP BY 1
        """,
        {"d0": d0_d, "d1": d1_d},
    )
    loan_sig = rpm_one(
        """
        SELECT COUNT(*) AS calls,
               COUNT(*) FILTER (WHERE mandate_active OR LOWER(COALESCE(mandate_status, '')) IN ('accepted', 'success', 'authorized', 'active')) AS ok,
               MAX(mandate_updated_at) AS last_ev
        FROM rapidmoney_loans_table
        WHERE status IN ('active', 'overdue', 'closed')
          AND created_at >= %(d0)s::date AND created_at < %(d1)s::date + 1
        """,
        {"d0": d0_d, "d1": d1_d},
    ) or {}
    wf_sig = rpm_one(
        """
        SELECT
            COUNT(*) FILTER (WHERE current_step = 'pan_verification' OR steps_completed >= 4) AS pan_calls,
            COUNT(*) FILTER (WHERE (current_step = 'pan_verification' OR steps_completed >= 4)
                             AND COALESCE(rejection_reason, '') NOT ILIKE ANY (ARRAY['%%service unavailable%%', '%%source down%%', '%%timeout%%'])) AS pan_ok,
            COUNT(*) FILTER (WHERE current_step = 'ekyc_ckyc' OR steps_completed >= 8) AS kyc_calls,
            COUNT(*) FILTER (WHERE (current_step = 'ekyc_ckyc' OR steps_completed >= 8) AND overall_status <> 'rejected') AS kyc_ok,
            MAX(last_activity_at) AS last_ev
        FROM rapidmoney_workflows_table
        WHERE workflow_started_at >= %(d0)s::date AND workflow_started_at < %(d1)s::date + 1
        """,
        {"d0": d0_d, "d1": d1_d},
    ) or {}

    tx_map = {r["transaction_type"]: r for r in tx_sigs}
    tp_rows = [
        {
            "api": "Easebuzz Assessment Fee", "cat": "Payments",
            "calls": (tx_map.get("assessment_fee") or {}).get("calls", 0),
            "ok": (tx_map.get("assessment_fee") or {}).get("ok", 0),
            "last_ev": (tx_map.get("assessment_fee") or {}).get("last_ev"),
            "note": "completed ÷ total AF gateway orders (includes user abandonments)",
        },
        {
            "api": "Easebuzz Loan Repayment", "cat": "Payments",
            "calls": (tx_map.get("loan_repayment") or {}).get("calls", 0),
            "ok": (tx_map.get("loan_repayment") or {}).get("ok", 0),
            "last_ev": (tx_map.get("loan_repayment") or {}).get("last_ev"),
            "note": "completed ÷ initiated repayment links",
        },
        {
            "api": "e-NACH Mandate Sync", "cat": "Banking",
            "calls": loan_sig.get("calls", 0),
            "ok": loan_sig.get("ok", 0),
            "last_ev": loan_sig.get("last_ev"),
            "note": "mandates active/accepted ÷ disbursed loans in period",
        },
        {
            "api": "PAN Verification (Workflow Signal)", "cat": "KYC",
            "calls": wf_sig.get("pan_calls", 0),
            "ok": wf_sig.get("pan_ok", 0),
            "last_ev": wf_sig.get("last_ev"),
            "note": "workflows clearing PAN without service-error rejection",
        },
        {
            "api": "eKYC / cKYC Verification (Workflow Signal)", "cat": "KYC",
            "calls": wf_sig.get("kyc_calls", 0),
            "ok": wf_sig.get("kyc_ok", 0),
            "last_ev": wf_sig.get("last_ev"),
            "note": "journeys passing eKYC/cKYC stage without rejection",
        },
    ]

    def _status(r: dict, sr: float | None, base: float | None) -> str:
        calls_n = _i(r["calls"])
        ok_n = _i(r["ok"])
        e5 = _i(r["e5"])
        last_ok = r.get("last_ok")
        last_fail = r.get("last_fail")
        if ok_n == 0 or last_ok is None:
            return "Down"
        idle_min = (now - last_ok).total_seconds() / 60.0 if isinstance(last_ok, dt.datetime) else 0.0
        if idle_min > 120 and last_fail is not None and last_fail > last_ok:
            return "Down"
        if (base is not None and sr is not None and sr < base - 15.0) or (calls_n and (e5 / calls_n) > 0.05):
            return "Degraded"
        return "OK"

    lender_apis = []
    tot_calls = 0
    tot_ok = 0
    tot_e4 = 0
    tot_e5 = 0
    for r in call_rows:
        ln = _LENDER_MAP.get(r["lender_id"], r["lender_id"] or "Unknown")
        calls_n = _i(r["calls"])
        ok_n = _i(r["ok"])
        sr = _pct(ok_n, calls_n)
        base = _pct(r["b_ok"], r["b_calls"]) if _i(r["b_calls"]) > 0 else None
        st = _status(r, sr, base)
        tot_calls += calls_n
        tot_ok += ok_n
        tot_e4 += _i(r["e4"])
        tot_e5 += _i(r["e5"])
        lender_apis.append({
            "lender": ln,
            "api_name": r["api_name"],
            "status": st,
            "calls": calls_n,
            "ok": ok_n,
            "success_pct": sr,
            "baseline_7d_pct": base,
            "e4": _i(r["e4"]),
            "e5": _i(r["e5"]),
            "last_call": str(r["last_call"])[:19] if r["last_call"] else None,
            "last_ok": str(r["last_ok"])[:19] if r["last_ok"] else None,
            "last_fail": str(r["last_fail"])[:19] if r["last_fail"] else None,
        })

    order_rank = {"Down": 0, "Degraded": 1, "OK": 2}
    lender_apis.sort(key=lambda x: (order_rank[x["status"]], -x["calls"], x["lender"]))

    third_party = []
    for r in tp_rows:
        c = _i(r["calls"])
        o = _i(r["ok"])
        sr = _pct(o, c)
        st = "No traffic" if c == 0 else ("Degraded" if (sr is not None and sr < 50.0 and "Easebuzz" not in r["api"]) else "OK")
        third_party.append({
            "api": r["api"],
            "category": r["cat"],
            "status": st,
            "calls": c,
            "ok": o,
            "success_pct": sr,
            "last_event": str(r["last_ev"])[:19] if r["last_ev"] else None,
            "note": r["note"],
        })

    return {
        "from": d0_d.isoformat(),
        "to": d1_d.isoformat(),
        "clamped_to_31d": clamped,
        "lender": lender or None,
        "kpis": {
            "apis_monitored": len(lender_apis),
            "lenders_count": len({x["lender"] for x in lender_apis}),
            "down_count": sum(1 for x in lender_apis if x["status"] == "Down"),
            "degraded_count": sum(1 for x in lender_apis if x["status"] == "Degraded"),
            "ok_count": sum(1 for x in lender_apis if x["status"] == "OK"),
            "total_calls": tot_calls,
            "success_rate_pct": _pct(tot_ok, tot_calls),
            "e4_total": tot_e4,
            "e5_total": tot_e5,
        },
        "lender_apis": lender_apis,
        "third_party": third_party,
        "daily_trend": [
            {
                "date": r["day"],
                "calls": _i(r["calls"]),
                "ok": _i(r["ok"]),
                "fail": _i(r["fail"]),
                "success_pct": _pct(r["ok"], r["calls"]),
            }
            for r in hourly_rows
        ],
    }


# ===========================================================================
# ADMIN / OPS — BRE PERFORMANCE (/rapidmoney/bre)
# ===========================================================================

def bre_overview(d0: str | None = None, d1: str | None = None, lender: str | None = None) -> dict:
    """RapidMoney BRE evaluations + rule/risk breakdown."""
    td = today_ist()
    d0_d = dt.date.fromisoformat(str(d0)[:10]) if d0 else dt.date(2025, 10, 29)
    d1_d = dt.date.fromisoformat(str(d1)[:10]) if d1 else td
    if d0_d > d1_d:
        d0_d, d1_d = d1_d, d0_d
    lend = lender or None

    where = """
    WHERE evaluation_date >= %(d0)s::date
      AND evaluation_date < %(d1)s::date + 1
      AND (%(lender)s IS NULL OR lender_used = %(lender)s)
    """
    params = {"d0": d0_d, "d1": d1_d, "lender": lend}

    kpi = rpm_one(
        f"""
        SELECT
            COUNT(*) AS total,
            COUNT(*) FILTER (WHERE UPPER(decision_status) = 'APPROVED') AS approved,
            COUNT(*) FILTER (WHERE UPPER(decision_status) = 'REJECTED') AS rejected,
            COUNT(*) FILTER (WHERE COALESCE(decision_manual_review_required, FALSE)) AS manual_review,
            COALESCE(AVG(processing_time_ms), 0)::float8 AS avg_processing_ms,
            COALESCE(AVG(CASE WHEN assigned_limit > 0 THEN assigned_limit END), 0)::float8 AS avg_limit,
            COALESCE(AVG(red_flags_count), 0)::float8 AS avg_red_flags
        FROM rapidmoney_loan_bre_evaluation_table
        {where}
        """,
        params,
    ) or {}

    decision_dist = rpm_query(
        f"""
        SELECT LOWER(COALESCE(decision_status, 'unknown')) AS status, COUNT(*) AS cnt
        FROM rapidmoney_loan_bre_evaluation_table
        {where}
        GROUP BY 1
        ORDER BY 2 DESC
        """,
        params,
    )

    reasons = rpm_query(
        f"""
        SELECT COALESCE(NULLIF(TRIM(decision_reason), ''), 'No reason recorded') AS reason, COUNT(*) AS cnt
        FROM rapidmoney_loan_bre_evaluation_table
        {where}
          AND UPPER(decision_status) = 'REJECTED'
        GROUP BY 1
        ORDER BY 2 DESC
        LIMIT 12
        """,
        params,
    )

    limit_raw = rpm_query(
        f"""
        SELECT
            CASE
                WHEN assigned_limit < 5000 THEN '<5K'
                WHEN assigned_limit < 10000 THEN '5-10K'
                WHEN assigned_limit < 20000 THEN '10-20K'
                WHEN assigned_limit < 50000 THEN '20-50K'
                WHEN assigned_limit < 100000 THEN '50-100K'
                ELSE '100K+'
            END AS bucket,
            COUNT(*) AS count
        FROM rapidmoney_loan_bre_evaluation_table
        {where}
          AND assigned_limit IS NOT NULL AND assigned_limit > 0
        GROUP BY 1
        """,
        params,
    )
    limit_map = {r["bucket"]: _i(r["count"]) for r in limit_raw}
    limit_dist = [{"bucket": b, "count": limit_map.get(b, 0)} for b in _LIMIT_ORDER]

    pt_raw = rpm_query(
        f"""
        SELECT
            CASE
                WHEN processing_time_ms < 100 THEN '<100ms'
                WHEN processing_time_ms < 500 THEN '100-500ms'
                WHEN processing_time_ms < 1000 THEN '500ms-1s'
                WHEN processing_time_ms < 5000 THEN '1-5s'
                WHEN processing_time_ms < 10000 THEN '5-10s'
                ELSE '10s+'
            END AS bucket,
            COUNT(*) AS count
        FROM rapidmoney_loan_bre_evaluation_table
        {where}
          AND processing_time_ms IS NOT NULL
        GROUP BY 1
        """,
        params,
    )
    pt_map = {r["bucket"]: _i(r["count"]) for r in pt_raw}
    pt_dist = [{"bucket": b, "count": pt_map.get(b, 0)} for b in _PT_ORDER]

    rules_sum = rpm_query(
        f"""
        SELECT
            LOWER(COALESCE(decision_status, 'unknown')) AS status,
            COUNT(*) AS cnt,
            ROUND(AVG(rules_passed)::numeric, 2)::float8 AS avg_passed,
            ROUND(AVG(rules_failed)::numeric, 2)::float8 AS avg_failed,
            ROUND(AVG(red_flags_count)::numeric, 2)::float8 AS avg_red_flags
        FROM rapidmoney_loan_bre_evaluation_table
        {where}
        GROUP BY 1
        ORDER BY 2 DESC
        """,
        params,
    )

    red_flags = rpm_query(
        f"""
        SELECT COALESCE(red_flags_count, 0) AS red_flags_count, COUNT(*) AS cnt
        FROM rapidmoney_loan_bre_evaluation_table
        {where}
        GROUP BY 1
        ORDER BY 1
        LIMIT 15
        """,
        params,
    )

    by_product = rpm_query(
        f"""
        SELECT COALESCE(NULLIF(TRIM(product_used), ''), 'Default') AS product,
               COUNT(*) AS cnt,
               COUNT(*) FILTER (WHERE UPPER(decision_status) = 'APPROVED') AS approved
        FROM rapidmoney_loan_bre_evaluation_table
        {where}
        GROUP BY 1
        ORDER BY 2 DESC
        LIMIT 10
        """,
        params,
    )

    by_lender = rpm_query(
        f"""
        SELECT COALESCE(NULLIF(TRIM(lender_used), ''), 'Unassigned') AS lender,
               COUNT(*) AS cnt,
               COUNT(*) FILTER (WHERE UPPER(decision_status) = 'APPROVED') AS approved,
               ROUND(AVG(CASE WHEN assigned_limit > 0 THEN assigned_limit END)::numeric, 0)::float8 AS avg_limit
        FROM rapidmoney_loan_bre_evaluation_table
        {where}
        GROUP BY 1
        ORDER BY 2 DESC
        LIMIT 10
        """,
        params,
    )

    monthly_raw = rpm_query(
        f"""
        SELECT
            to_char(evaluation_date, 'YYYY-MM') AS month,
            COUNT(*) AS total,
            COUNT(*) FILTER (WHERE UPPER(decision_status) = 'APPROVED') AS approved,
            COUNT(*) FILTER (WHERE UPPER(decision_status) = 'REJECTED') AS rejected,
            ROUND(AVG(processing_time_ms)::numeric, 1)::float8 AS avg_processing_ms
        FROM rapidmoney_loan_bre_evaluation_table
        {where}
        GROUP BY 1
        ORDER BY 1
        """,
        params,
    )

    # Top failed rules from rapidmoney_bre_summary_table (structured failed_rules JSONB array)
    lid_filter = None
    if lend:
        for lid, lname in _LENDER_MAP.items():
            if lname == lend:
                lid_filter = lid
                break

    failed_rules = rpm_query(
        """
        SELECT
            elem #>> '{}' AS rule_name,
            COUNT(*) AS cnt
        FROM rapidmoney_bre_summary_table s,
             jsonb_array_elements(CASE WHEN jsonb_typeof(s.failed_rules) = 'array' THEN s.failed_rules ELSE '[]'::jsonb END) elem
        WHERE s.evaluation_date >= %(d0)s::date
          AND s.evaluation_date < %(d1)s::date + 1
          AND (%(lid)s IS NULL OR s.lender_id = %(lid)s)
        GROUP BY 1
        ORDER BY 2 DESC
        LIMIT 12
        """,
        {"d0": d0_d, "d1": d1_d, "lid": lid_filter},
    )

    sev_summary = rpm_one(
        """
        SELECT
            COUNT(*) AS summary_runs,
            COALESCE(SUM(critical_failures), 0) AS critical_failures,
            COALESCE(SUM(high_risk_failures), 0) AS high_risk_failures,
            COALESCE(SUM(medium_risk_failures), 0) AS medium_risk_failures
        FROM rapidmoney_bre_summary_table
        WHERE evaluation_date >= %(d0)s::date
          AND evaluation_date < %(d1)s::date + 1
          AND (%(lid)s IS NULL OR lender_id = %(lid)s)
        """,
        {"d0": d0_d, "d1": d1_d, "lid": lid_filter},
    ) or {}

    tot = _i(kpi.get("total"))
    app = _i(kpi.get("approved"))

    return {
        "from": d0_d.isoformat(),
        "to": d1_d.isoformat(),
        "lender": lend,
        "total": tot,
        "approved": app,
        "rejected": _i(kpi.get("rejected")),
        "manual_review": _i(kpi.get("manual_review")),
        "approval_rate": _pct(app, tot) or 0.0,
        "avg_processing_ms": round(_f(kpi.get("avg_processing_ms")), 1),
        "avg_limit": round(_f(kpi.get("avg_limit")), 0),
        "avg_red_flags": round(_f(kpi.get("avg_red_flags")), 2),
        "severity": {
            "summary_runs": _i(sev_summary.get("summary_runs")),
            "critical_failures": _i(sev_summary.get("critical_failures")),
            "high_risk_failures": _i(sev_summary.get("high_risk_failures")),
            "medium_risk_failures": _i(sev_summary.get("medium_risk_failures")),
        },
        "decision_distribution": [{"status": r["status"], "cnt": _i(r["cnt"])} for r in decision_dist],
        "rejection_reasons": [{"reason": r["reason"], "cnt": _i(r["cnt"])} for r in reasons],
        "limit_distribution": limit_dist,
        "processing_time_distribution": pt_dist,
        "rules_summary": [
            {
                "status": r["status"],
                "cnt": _i(r["cnt"]),
                "avg_passed": _f(r["avg_passed"]),
                "avg_failed": _f(r["avg_failed"]),
                "avg_red_flags": _f(r["avg_red_flags"]),
            }
            for r in rules_sum
        ],
        "red_flags_distribution": [{"red_flags_count": _i(r["red_flags_count"]), "cnt": _i(r["cnt"])} for r in red_flags],
        "failed_rules": [{"rule": r["rule_name"], "cnt": _i(r["cnt"])} for r in failed_rules],
        "by_product": [
            {"product": r["product"], "cnt": _i(r["cnt"]), "approved": _i(r["approved"]), "approval_rate": _pct(r["approved"], r["cnt"])}
            for r in by_product
        ],
        "by_lender": [
            {"lender": r["lender"], "cnt": _i(r["cnt"]), "approved": _i(r["approved"]), "approval_rate": _pct(r["approved"], r["cnt"]), "avg_limit": _f(r["avg_limit"])}
            for r in by_lender
        ],
        "monthly_trend": [
            {
                "month": r["month"],
                "total": _i(r["total"]),
                "approved": _i(r["approved"]),
                "rejected": _i(r["rejected"]),
                "approval_rate": _pct(r["approved"], r["total"]),
                "avg_processing_ms": _f(r["avg_processing_ms"]),
            }
            for r in monthly_raw
        ],
    }
