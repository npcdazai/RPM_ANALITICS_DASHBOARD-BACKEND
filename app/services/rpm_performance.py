"""RapidMoney Performance analytics — Target vs Actual & Daily/Monthly/Quarterly/Yearly.

All RapidMoney business actuals are read-only queries against `rpm_db`
(never `analytics.*`). RapidMoney-specific monthly and day-wise targets live
in the dashboard's own local database (`qcm.rpm_monthly_targets` and
`qcm.rpm_daily_targets`), keeping QuickMoney's `qcm.intel_rules` untouched.

Event-date conventions (IST, naive timestamps in `rpm_db`):
  * Journeys started: `rapidmoney_workflows_table.workflow_started_at`
  * AF payments:      `rapidmoney_transactions_table` (`assessment_fee`, `completed`)
                      joined to `rapidmoney_kyc_table` for `lender_name` (`completed_at`)
  * Applications:     `rapidmoney_loans_table.application_date` (`status <> 'rejected'` = approved)
  * Disbursals:       `rapidmoney_loan_disbursement_table` (`completed`) joined to
                      `rapidmoney_loans_table` (`DISBURSED_STATES`) on `disbursed_at`
  * Collections:      `rapidmoney_repayment_report.payment_date`
"""
from __future__ import annotations

import calendar
import csv
import io
import json
import threading
from datetime import date, datetime, timedelta, timezone

from psycopg2.extras import execute_values

from app.core.database import run_query, run_write, run_write_tx
from app.core.rpm_db import rpm_one, rpm_query
from app.services.rpm_analytics import DISBURSED_STATES, _pct

IST = timezone(timedelta(hours=5, minutes=30))

TARGET_METRICS: list[tuple[str, str]] = [
    ("started",     "Journeys started"),
    ("af",          "AF payments"),
    ("disb_count",  "Disbursals"),
    ("disb_amount", "Disbursal ₹"),
    ("coll_amount", "Collection ₹"),
]
_INPUT_KEYS = ("disb_amount", "ats", "af_to_disb_pct", "signup_to_af_pct")
_CUSTOMER_TYPES = ("fresh", "repeat")
_SEGMENT_METRICS = ("disb_count", "disb_amount", "af")

_tables_ready = False
_tables_lock = threading.Lock()


def now_ist() -> datetime:
    return datetime.now(IST)


def _ensure_target_tables() -> None:
    global _tables_ready
    if _tables_ready:
        return
    with _tables_lock:
        if _tables_ready:
            return
        exists = run_query(
            "SELECT to_regclass('qcm.rpm_monthly_targets') IS NOT NULL AS m, "
            "to_regclass('qcm.rpm_daily_targets') IS NOT NULL AS d"
        )[0]
        if not (exists["m"] and exists["d"]):
            def _ddl(cur):
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS qcm.rpm_monthly_targets (
                        month            TEXT PRIMARY KEY,
                        disb_amount      NUMERIC NOT NULL,
                        ats              NUMERIC NOT NULL,
                        af_to_disb_pct   NUMERIC NOT NULL,
                        signup_to_af_pct NUMERIC NOT NULL,
                        coll_amount      NUMERIC NOT NULL DEFAULT 0,
                        segments         JSONB NOT NULL DEFAULT '[]'::jsonb,
                        note             TEXT,
                        updated_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
                        updated_by       TEXT
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS qcm.rpm_daily_targets (
                        day         DATE NOT NULL,
                        metric      TEXT NOT NULL,
                        value       NUMERIC NOT NULL,
                        uploaded_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                        uploaded_by TEXT,
                        PRIMARY KEY (day, metric)
                    )
                """)
            run_write_tx(_ddl)
        _tables_ready = True


def target_version_token() -> str:
    """Cheap token reflecting target saves and day-wise uploads for cache invalidation."""
    _ensure_target_tables()
    try:
        m = run_query(
            "SELECT COUNT(*) AS n, MAX(updated_at) AS t, COALESCE(SUM(disb_amount), 0) AS s "
            "FROM qcm.rpm_monthly_targets"
        )[0]
        d = run_query(
            "SELECT COUNT(*) AS n, MAX(uploaded_at) AS t, COALESCE(SUM(value), 0) AS s "
            "FROM qcm.rpm_daily_targets"
        )[0]
        mt = m["t"].timestamp() if m["t"] else 0
        dt = d["t"].timestamp() if d["t"] else 0
        return f"{m['n']}_{mt}_{float(m['s'])}_{d['n']}_{dt}_{float(d['s'])}"
    except Exception:  # noqa: BLE001
        return "none"


# ── Date arithmetic ──────────────────────────────────────────────────────────

def add_months(d: date, n: int) -> date:
    y, m = divmod(d.month - 1 + n, 12)
    y, m = d.year + y, m + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def add_years(d: date, n: int) -> date:
    return add_months(d, 12 * n)


def month_start(d: date) -> date:
    return d.replace(day=1)


def month_end(d: date) -> date:
    return d.replace(day=calendar.monthrange(d.year, d.month)[1])


def month_days(month: str) -> list[date]:
    y, m = int(month[:4]), int(month[5:7])
    return [date(y, m, d) for d in range(1, calendar.monthrange(y, m)[1] + 1)]


def fy_quarter(d: date) -> tuple[date, date, int, int]:
    """Indian FY quarter (Apr-Mar): (start, end, qn, fy_end_year)."""
    fy_start_year = d.year if d.month >= 4 else d.year - 1
    qn = (d.month - 4) % 12 // 3 + 1
    sm = add_months(date(fy_start_year, 4, 1), 3 * (qn - 1))
    return sm, month_end(add_months(sm, 2)), qn, fy_start_year + 1


def qlab(start: date) -> str:
    s, e, qn, qy = fy_quarter(start)
    return f"Q{qn} FY{str(qy - 1)[2:]}-{str(qy)[2:]} ({s.strftime('%b')}–{e.strftime('%b %Y')})"


def fmt_range(p: tuple[date, date]) -> str:
    return p[0].strftime("%d %b %Y") + ("" if p[0] == p[1] else " – " + p[1].strftime("%d %b %Y"))


# ── Target persistence (local qcm schema) ───────────────────────────────────

def _clean_segments(segs) -> list[dict]:
    out, seen = [], set()
    for x in segs or []:
        if not isinstance(x, dict) or not str(x.get("lender") or "").strip():
            continue
        vals = {}
        for k in _SEGMENT_METRICS:
            v = x.get(k)
            if v in (None, ""):
                continue
            vf = float(v)
            if vf < 0:
                raise ValueError("segment targets must be >= 0")
            vals[k] = vf
        if not vals:
            continue
        ct = str(x.get("ctype") or "").strip().lower()
        if ct not in _CUSTOMER_TYPES:
            raise ValueError("segment customer type must be fresh or repeat")
        lender = str(x["lender"]).strip()
        if (lender, ct) in seen:
            raise ValueError(f"duplicate segment target: {lender} {ct}")
        seen.add((lender, ct))
        if (vals.get("disb_count") or vals.get("disb_amount")) and not (vals.get("disb_count") and vals.get("disb_amount")):
            raise ValueError(f"segment {lender} {ct}: provide both disbursal count and amount")
        out.append({"lender": lender, "ctype": ct, **vals})
    return out


def _segments_overall(segs: list[dict]) -> dict:
    cnt = sum(x.get("disb_count") or 0 for x in segs)
    amt = sum(x.get("disb_amount") or 0 for x in segs)
    if cnt <= 0 or amt <= 0:
        raise ValueError("segment targets need a disbursal count and amount")
    out = {"disb_amount": amt, "ats": amt / cnt}
    if all((x.get("af") or 0) > 0 for x in segs):
        out["af_to_disb_pct"] = 100.0 * cnt / sum(x["af"] for x in segs)
    return out


def _row_to_target(r: dict) -> dict:
    return {
        "month": r["month"],
        "disb_amount": float(r["disb_amount"]),
        "ats": float(r["ats"]),
        "af_to_disb_pct": float(r["af_to_disb_pct"]),
        "signup_to_af_pct": float(r["signup_to_af_pct"]),
        "coll_amount": float(r.get("coll_amount") or 0),
        "segments": r.get("segments") or [],
        "note": r.get("note") or "",
    }


def effective_target(month: str) -> tuple[dict | None, str | None]:
    """Month's saved target, or latest earlier (else earliest later) saved target as default."""
    _ensure_target_tables()
    rows = run_query(
        "SELECT month, disb_amount, ats, af_to_disb_pct, signup_to_af_pct, coll_amount, segments, note "
        "FROM qcm.rpm_monthly_targets ORDER BY month"
    )
    by_m = {r["month"]: _row_to_target(r) for r in rows}
    if month in by_m:
        return by_m[month], None
    if not by_m:
        return None, None
    months = sorted(by_m)
    earlier = [m for m in months if m < month]
    src = earlier[-1] if earlier else months[0]
    t = dict(by_m[src])
    t["month"] = month
    return t, src


def save_monthly_target(payload: dict, who: str | None = None) -> dict:
    _ensure_target_tables()
    month = str(payload.get("month") or "")[:7]
    if len(month) != 7 or month[4] != "-":
        raise ValueError("month must be YYYY-MM")
    date.fromisoformat(f"{month}-01")

    segs = _clean_segments(payload.get("segments"))
    vals = {}
    for k in _INPUT_KEYS:
        v = payload.get(k)
        if v not in (None, ""):
            vals[k] = float(v)
    if segs:
        vals.update(_segments_overall(segs))
    for k in _INPUT_KEYS:
        if k not in vals or vals[k] <= 0:
            raise ValueError(f"{k} must be positive")
    coll_amount = float(payload.get("coll_amount") or 0)
    if coll_amount < 0:
        raise ValueError("coll_amount must be >= 0")

    note = str(payload.get("note") or f"target {month}")[:200]
    run_write(
        """
        INSERT INTO qcm.rpm_monthly_targets
            (month, disb_amount, ats, af_to_disb_pct, signup_to_af_pct, coll_amount, segments, note, updated_by)
        VALUES (%(m)s, %(da)s, %(ats)s, %(a2d)s, %(s2a)s, %(ca)s, %(segs)s::jsonb, %(note)s, %(who)s)
        ON CONFLICT (month) DO UPDATE SET
            disb_amount = EXCLUDED.disb_amount,
            ats = EXCLUDED.ats,
            af_to_disb_pct = EXCLUDED.af_to_disb_pct,
            signup_to_af_pct = EXCLUDED.signup_to_af_pct,
            coll_amount = EXCLUDED.coll_amount,
            segments = EXCLUDED.segments,
            note = EXCLUDED.note,
            updated_at = now(),
            updated_by = EXCLUDED.updated_by
        """,
        {
            "m": month,
            "da": vals["disb_amount"],
            "ats": vals["ats"],
            "a2d": vals["af_to_disb_pct"],
            "s2a": vals["signup_to_af_pct"],
            "ca": coll_amount,
            "segs": json.dumps(segs),
            "note": note,
            "who": who,
        },
    )
    return {**vals, "coll_amount": coll_amount, "segments": segs, "month": month}


def target_plan(t: dict, days_in_month: int) -> dict:
    cnt = t["disb_amount"] / t["ats"]
    daily_disb = cnt / days_in_month
    daily_af = daily_disb / (t["af_to_disb_pct"] / 100.0)
    daily_started = daily_af / (t["signup_to_af_pct"] / 100.0)
    return {
        "disb_amount": t["disb_amount"],
        "ats": t["ats"],
        "disb_count": cnt,
        "daily_disb": daily_disb,
        "daily_disb_amount": t["disb_amount"] / days_in_month,
        "af_to_disb_pct": t["af_to_disb_pct"],
        "daily_af": daily_af,
        "signup_to_af_pct": t["signup_to_af_pct"],
        "daily_started": daily_started,
        "coll_amount": float(t.get("coll_amount") or 0),
        "daily_coll_amount": float(t.get("coll_amount") or 0) / days_in_month,
    }


def _daily_targets_map(month: str, plan: dict | None) -> dict[date, dict]:
    _ensure_target_tables()
    days = month_days(month)
    up = run_query(
        "SELECT day, metric, value FROM qcm.rpm_daily_targets WHERE day BETWEEN %(d0)s AND %(d1)s",
        {"d0": days[0], "d1": days[-1]},
    )
    have = {(r["day"], r["metric"]): float(r["value"]) for r in up}
    defaults = {
        "started": plan["daily_started"] if plan else 0.0,
        "af": plan["daily_af"] if plan else 0.0,
        "disb_count": plan["daily_disb"] if plan else 0.0,
        "disb_amount": plan["daily_disb_amount"] if plan else 0.0,
        "coll_amount": plan["daily_coll_amount"] if plan else 0.0,
    }
    out = {}
    for dd in days:
        row = {k: have.get((dd, k), defaults[k]) for k, _ in TARGET_METRICS}
        row["_uploaded"] = any((dd, k) in have for k, _ in TARGET_METRICS)
        out[dd] = row
    return out


def template_csv(month: str) -> tuple[str, str]:
    t, _ = effective_target(month)
    days = month_days(month)
    plan = target_plan(t, len(days)) if t else None
    dt = _daily_targets_map(month, plan)
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(["date"] + [k for k, _ in TARGET_METRICS])
    for dd, v in dt.items():
        w.writerow([dd.strftime("%Y-%m-%d")] + [round(v[k], 2) for k, _ in TARGET_METRICS])
    label = date.fromisoformat(f"{month}-01").strftime("%b%Y")
    return "\ufeff" + buf.getvalue(), f"RPM_daily_targets_{label}.csv"


def _parse_date(s: str) -> date | None:
    s = (s or "").strip()
    if not s:
        return None
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        pass
    for fmt in ("%m/%d/%Y", "%d %b %Y", "%d-%b-%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def _read_table(data: bytes) -> tuple[list[str], list[dict]]:
    if data[:2] == b"PK":
        from openpyxl import load_workbook
        ws = load_workbook(io.BytesIO(data), read_only=True, data_only=True).worksheets[0]
        it = ws.iter_rows(values_only=True)
        head = [str(h or "").strip().lower() for h in next(it, [])]
        rows = [
            {
                h: ("" if v is None else (v.date().isoformat() if isinstance(v, datetime) else str(v)))
                for h, v in zip(head, vals)
            }
            for vals in it
        ]
        return head, rows
    txt = data.decode("utf-8-sig", errors="replace")
    rd = csv.DictReader(io.StringIO(txt))
    rows = [{(k or "").strip().lower(): (v or "") for k, v in row.items()} for row in rd]
    return [(h or "").strip().lower() for h in (rd.fieldnames or [])], rows


def upload_daily_targets(data: bytes, who: str | None = None) -> dict:
    _ensure_target_tables()
    head, rows = _read_table(data)
    if "date" not in head:
        raise ValueError("first column must be 'date' (YYYY-MM-DD) — download the format to see it")
    parsed = [(_parse_date(r_.get("date")), r_) for r_ in rows]
    bad = sum(1 for d, _ in parsed if d is None)
    good = [(d, r_) for d, r_ in parsed if d is not None]
    if not good:
        raise ValueError("no valid dates found")
    values = []
    for d, r_ in good:
        for k, _ in TARGET_METRICS:
            v = str(r_.get(k, "")).strip()
            if v and v.lower() != "nan":
                values.append((d, k, float(v)))
    dedup = list({(d, m): (d, m, v) for d, m, v in values}.values())

    def tx(cur):
        if dedup:
            execute_values(
                cur,
                """
                INSERT INTO qcm.rpm_daily_targets (day, metric, value, uploaded_by)
                VALUES %s
                ON CONFLICT (day, metric) DO UPDATE SET
                    value = EXCLUDED.value,
                    uploaded_at = now(),
                    uploaded_by = EXCLUDED.uploaded_by
                """,
                [(d, m, v, who) for d, m, v in dedup],
            )
        return len(dedup)

    n = run_write_tx(tx)
    dmin, dmax = min(d for d, _ in good), max(d for d, _ in good)
    return {
        "days": len({d for d, _ in good}),
        "values": n,
        "bad_dates": bad,
        "from": dmin.strftime("%d %b %Y"),
        "to": dmax.strftime("%d %b %Y"),
    }


def clear_daily_targets(month: str) -> int:
    _ensure_target_tables()
    days = month_days(month)
    return run_write(
        "DELETE FROM qcm.rpm_daily_targets WHERE day BETWEEN %s AND %s",
        (days[0], days[-1]),
    )


# ── Shared RapidMoney data queries ───────────────────────────────────────────

_WF_L = "(%(lender)s::text IS NULL OR w.lender_name = %(lender)s)"
_K_L = "(%(lender)s::text IS NULL OR k.lender_name = %(lender)s)"
_L_L = "(%(lender)s::text IS NULL OR l.lender_name = %(lender)s)"
_R_L = "(%(lender)s::text IS NULL OR r.lender_name = %(lender)s)"


def _day_range_sql(col: str, p0: str = "d0", p1: str = "d1") -> str:
    return f"({col} >= %({p0})s::date AND {col} < (%({p1})s::date + 1))"


def _data_bounds() -> dict:
    """Earliest and latest dates in RapidMoney's tables (fast index/agg check)."""
    r = rpm_one("""
        SELECT
            (SELECT MIN(workflow_started_at)::date FROM rapidmoney_workflows_table) AS wf_min,
            (SELECT MAX(workflow_started_at)::date FROM rapidmoney_workflows_table) AS wf_max,
            (SELECT MAX(disbursed_at)::date FROM rapidmoney_loan_disbursement_table
             WHERE status = 'completed' AND disbursed_at IS NOT NULL) AS disb_max
    """)
    today = now_ist().date()
    return {
        "first_day": r.get("wf_min") or date(2025, 10, 25),
        "wf_max": r.get("wf_max") or today,
        "disb_max": r.get("disb_max") or today,
    }


def _daily_actuals(lo: date, hi: date, lender: str | None = None) -> dict[date, dict]:
    """Event-date daily counts for Target vs Actual: started, af, disb, amt, net, coll."""
    p = {"d0": lo.isoformat(), "d1": hi.isoformat(), "lender": lender, "disb": list(DISBURSED_STATES)}
    rows = rpm_query(f"""
        SELECT 's' AS kind, w.workflow_started_at::date AS day, COUNT(*) AS n, 0::numeric AS amt, 0::numeric AS net
        FROM rapidmoney_workflows_table w
        WHERE w.workflow_started_at IS NOT NULL AND {_day_range_sql('w.workflow_started_at')} AND {_WF_L}
        GROUP BY 2
        UNION ALL
        SELECT 'a', t.completed_at::date, COUNT(*), COALESCE(SUM(t.amount), 0), 0
        FROM rapidmoney_transactions_table t
        JOIN rapidmoney_kyc_table k ON k.kyc_id = t.kyc_id
        WHERE t.transaction_type = 'assessment_fee' AND t.status = 'completed'
          AND t.completed_at IS NOT NULL AND {_day_range_sql('t.completed_at')} AND {_K_L}
        GROUP BY 2
        UNION ALL
        SELECT 'd', d.disbursed_at::date, COUNT(*), COALESCE(SUM(d.amount), 0), COALESCE(SUM(d.net_disbursed_amount), 0)
        FROM rapidmoney_loan_disbursement_table d
        JOIN rapidmoney_loans_table l ON l.loan_id = d.loan_id
        WHERE d.status = 'completed' AND l.status = ANY(%(disb)s)
          AND d.disbursed_at IS NOT NULL AND {_day_range_sql('d.disbursed_at')} AND {_L_L}
        GROUP BY 2
        UNION ALL
        SELECT 'c', r.payment_date, COUNT(*), COALESCE(SUM(r.paid_total), 0), 0
        FROM rapidmoney_repayment_report r
        WHERE r.payment_date IS NOT NULL AND {_day_range_sql('r.payment_date')} AND {_R_L}
        GROUP BY 2
    """, p)
    out: dict[date, dict] = {}
    for row in rows:
        d = out.setdefault(row["day"], {
            "started": 0, "af": 0, "af_amt": 0.0, "disb": 0, "amt": 0.0, "net": 0.0, "coll": 0.0,
        })
        k = row["kind"]
        if k == "s":
            d["started"] = int(row["n"] or 0)
        elif k == "a":
            d["af"] = int(row["n"] or 0)
            d["af_amt"] = float(row["amt"] or 0)
        elif k == "d":
            d["disb"] = int(row["n"] or 0)
            d["amt"] = float(row["amt"] or 0)
            d["net"] = float(row["net"] or 0)
        elif k == "c":
            d["coll"] = float(row["amt"] or 0)
    return out


def _mtd_lenders(start: date, last: date) -> list[dict]:
    p = {"d0": start.isoformat(), "d1": last.isoformat(), "disb": list(DISBURSED_STATES)}
    disb_rows = rpm_query(f"""
        SELECT COALESCE(l.lender_name, 'Not assigned') AS lender,
               COUNT(*) AS disb,
               COALESCE(SUM(d.amount), 0) AS amt,
               COALESCE(AVG(d.amount), 0) AS ats
        FROM rapidmoney_loan_disbursement_table d
        JOIN rapidmoney_loans_table l ON l.loan_id = d.loan_id
        WHERE d.status = 'completed' AND l.status = ANY(%(disb)s)
          AND d.disbursed_at IS NOT NULL AND {_day_range_sql('d.disbursed_at')}
        GROUP BY 1
    """, p)
    af_rows = rpm_query(f"""
        SELECT COALESCE(k.lender_name, 'Not assigned') AS lender,
               COUNT(*) AS af
        FROM rapidmoney_transactions_table t
        JOIN rapidmoney_kyc_table k ON k.kyc_id = t.kyc_id
        WHERE t.transaction_type = 'assessment_fee' AND t.status = 'completed'
          AND t.completed_at IS NOT NULL AND {_day_range_sql('t.completed_at')}
        GROUP BY 1
    """, p)
    af_map = {r["lender"]: int(r["af"] or 0) for r in af_rows}
    disb_map = {r["lender"]: r for r in disb_rows}
    total_amt = sum(float(r["amt"] or 0) for r in disb_rows) or 0.0
    total_disb = sum(int(r["disb"] or 0) for r in disb_rows)
    total_af = sum(af_map.values())

    out = []
    for lender in sorted(set(disb_map) | set(af_map)):
        r = disb_map.get(lender, {})
        d_n = int(r.get("disb") or 0)
        amt = float(r.get("amt") or 0)
        af_n = af_map.get(lender, 0)
        out.append({
            "lender": lender,
            "af": af_n,
            "disb": d_n,
            "af_disb_pct": _pct(d_n, af_n),
            "amt": amt,
            "share_pct": _pct(amt, total_amt),
            "ats": round(float(r.get("ats") or 0)) if d_n else None,
        })
    out.sort(key=lambda x: -x["amt"])
    out.append({
        "lender": "Overall",
        "af": total_af,
        "disb": total_disb,
        "af_disb_pct": _pct(total_disb, total_af),
        "amt": total_amt,
        "share_pct": 100.0 if total_amt else None,
        "ats": round(total_amt / total_disb) if total_disb else None,
        "is_total": True,
    })
    return out


def _mtd_sources(start: date, last: date, limit: int = 15) -> list[dict]:
    rows = rpm_query(f"""
        SELECT COALESCE(NULLIF(TRIM(u.utm_source), ''), '(none)') AS source,
               COUNT(DISTINCT w.user_id)                          AS users,
               COUNT(DISTINCT l.loan_id)                          AS applications,
               COUNT(DISTINCT l.loan_id) FILTER (WHERE l.status = ANY(%(disb)s)) AS disb,
               COALESCE(SUM(d.amount), 0)                         AS amt
        FROM rapidmoney_workflow_utm u
        JOIN rapidmoney_workflows_table w ON w.workflow_id = u.workflow_id
        LEFT JOIN rapidmoney_loans_table l ON l.application_id = w.application_id
        LEFT JOIN rapidmoney_loan_disbursement_table d
               ON d.loan_id = l.loan_id AND d.status = 'completed'
        WHERE {_day_range_sql('u.created_at')}
        GROUP BY 1
        ORDER BY 5 DESC, 2 DESC
        LIMIT %(limit)s
    """, {"d0": start.isoformat(), "d1": last.isoformat(), "disb": list(DISBURSED_STATES), "limit": limit})
    total_amt = sum(float(r["amt"] or 0) for r in rows) or 0.0
    return [
        {
            "source": r["source"],
            "users": int(r["users"] or 0),
            "applications": int(r["applications"] or 0),
            "disb": int(r["disb"] or 0),
            "amt": float(r["amt"] or 0),
            "share_pct": _pct(r["amt"], total_amt),
            "ats": round(float(r["amt"]) / int(r["disb"])) if int(r["disb"] or 0) else None,
        }
        for r in rows
    ]


def _segment_actuals(start: date, last: date, today: date, lender: str | None = None) -> dict:
    """{(lender, 'fresh'|'repeat'): {cnt, amt, af, cnt_full, amt_full, af_full}}."""
    p = {
        "d0": start.isoformat(),
        "d1": last.isoformat(),
        "today": today.isoformat(),
        "lender": lender,
        "disb": list(DISBURSED_STATES),
    }
    disb_rows = rpm_query(f"""
        WITH first_disb AS (
            SELECT l.customer_id, MIN(d.disbursed_at) AS first_at
            FROM rapidmoney_loan_disbursement_table d
            JOIN rapidmoney_loans_table l ON l.loan_id = d.loan_id
            WHERE d.status = 'completed' AND l.status = ANY(%(disb)s)
              AND d.disbursed_at IS NOT NULL
            GROUP BY 1
        )
        SELECT COALESCE(l.lender_name, 'Not assigned') AS lender,
               (d.disbursed_at > fd.first_at)         AS is_rep,
               (d.disbursed_at < %(today)s::date)      AS full_day,
               COUNT(*)                                AS n,
               COALESCE(SUM(d.amount), 0)              AS amt
        FROM rapidmoney_loan_disbursement_table d
        JOIN rapidmoney_loans_table l ON l.loan_id = d.loan_id
        JOIN first_disb fd ON fd.customer_id = l.customer_id
        WHERE d.status = 'completed' AND l.status = ANY(%(disb)s)
          AND d.disbursed_at IS NOT NULL
          AND {_day_range_sql('d.disbursed_at')} AND {_L_L}
        GROUP BY 1, 2, 3
    """, p)
    af_rows = rpm_query(f"""
        SELECT COALESCE(k.lender_name, 'Not assigned') AS lender,
               EXISTS(
                   SELECT 1 FROM rapidmoney_loans_table l
                   WHERE l.borrower_id = k.user_id
                     AND l.status = ANY(%(disb)s)
                     AND l.created_at < t.completed_at
               )                                       AS is_rep,
               (t.completed_at < %(today)s::date)      AS full_day,
               COUNT(*)                                AS n
        FROM rapidmoney_transactions_table t
        JOIN rapidmoney_kyc_table k ON k.kyc_id = t.kyc_id
        WHERE t.transaction_type = 'assessment_fee' AND t.status = 'completed'
          AND t.completed_at IS NOT NULL
          AND {_day_range_sql('t.completed_at')} AND {_K_L}
        GROUP BY 1, 2, 3
    """, p)

    out: dict = {}
    for r in disb_rows:
        key = (r["lender"], "repeat" if r["is_rep"] else "fresh")
        o = out.setdefault(key, {"cnt": 0, "amt": 0.0, "af": 0, "cnt_full": 0, "amt_full": 0.0, "af_full": 0})
        n, amt = int(r["n"] or 0), float(r["amt"] or 0)
        o["cnt"] += n
        o["amt"] += amt
        if r["full_day"]:
            o["cnt_full"] += n
            o["amt_full"] += amt
    for r in af_rows:
        key = (r["lender"], "repeat" if r["is_rep"] else "fresh")
        o = out.setdefault(key, {"cnt": 0, "amt": 0.0, "af": 0, "cnt_full": 0, "amt_full": 0.0, "af_full": 0})
        n = int(r["n"] or 0)
        o["af"] += n
        if r["full_day"]:
            o["af_full"] += n
    return out


def target_vs_actual(month: str | None = None, lender: str | None = None) -> dict:
    """Target vs Actual performance for a calendar month (YYYY-MM)."""
    today = now_ist().date()
    month = (month or today.strftime("%Y-%m"))[:7]
    days_list = month_days(month)
    start, end = days_list[0], days_list[-1]
    dim = len(days_list)

    t, default_from = effective_target(month)
    plan = target_plan(t, dim) if t else None
    dt_map = _daily_targets_map(month, plan)

    last = min(today, end)
    e3 = min(today, end + timedelta(days=1)) - timedelta(days=1)
    s3 = e3 - timedelta(days=2)
    lo, hi = min(start, s3), max(last, e3, start)
    actuals = _daily_actuals(lo, hi, lender)

    days_out = []
    cum_amt = cum_tgt_amt = 0.0
    for dd in days_list:
        is_future = dd > today
        is_today = dd == today
        tgt = dt_map[dd]
        t_amt = tgt["disb_amount"]
        cum_tgt_amt += t_amt
        row = {
            "date": dd.isoformat(),
            "label": dd.strftime("%a %d %b"),
            "day_num": dd.day,
            "t_started": round(tgt["started"], 1),
            "t_af": round(tgt["af"], 1),
            "t_disb": round(tgt["disb_count"], 1),
            "t_amt": round(t_amt, 2),
            "t_coll": round(tgt["coll_amount"], 2),
            "t_cum_amt": round(cum_tgt_amt, 2),
            "target_source": "uploaded" if tgt["_uploaded"] else ("monthly ÷ days" if plan else "none"),
        }
        if not is_future:
            c = actuals.get(dd, {"started": 0, "af": 0, "disb": 0, "amt": 0.0, "coll": 0.0})
            cum_amt += c["amt"]
            row.update({
                "started": c["started"],
                "started_ach": _pct(c["started"], tgt["started"]) if tgt["started"] else None,
                "af": c["af"],
                "af_ach": _pct(c["af"], tgt["af"]) if tgt["af"] else None,
                "disb": c["disb"],
                "disb_ach": _pct(c["disb"], tgt["disb_count"]) if tgt["disb_count"] else None,
                "amt": round(c["amt"], 2),
                "amt_ach": _pct(c["amt"], t_amt) if t_amt else None,
                "coll": round(c["coll"], 2),
                "coll_ach": _pct(c["coll"], tgt["coll_amount"]) if tgt["coll_amount"] else None,
                "ats": round(c["amt"] / c["disb"]) if c["disb"] else None,
                "af_to_disb": _pct(c["disb"], c["af"]),
                "started_to_af": _pct(c["af"], c["started"]),
                "cum_amt": round(cum_amt, 2),
                "cum_ach": _pct(cum_amt, cum_tgt_amt) if cum_tgt_amt else None,
                "status": ("running" if is_today else "upcoming" if is_future
                           else ("no_target" if not t_amt else ("met" if c["amt"] >= t_amt else "short"))),
            })
        else:
            row["status"] = "upcoming"
        days_out.append(row)

    done = [x for x in days_out if x["status"] != "upcoming"]
    full = [x for x in done if x["status"] != "running"]
    nf = len(full)

    mtd_amt = sum(x["amt"] for x in done)
    mtd_disb = sum(x["disb"] for x in done)
    mtd_af = sum(x["af"] for x in done)
    mtd_started = sum(x["started"] for x in done)
    mtd_coll = sum(x["coll"] for x in done)
    mtd_ats = round(mtd_amt / mtd_disb) if mtd_disb else None

    full_amt = sum(x["amt"] for x in full)
    full_disb = sum(x["disb"] for x in full)
    full_af = sum(x["af"] for x in full)
    full_started = sum(x["started"] for x in full)

    c3 = {"disb": 0, "af": 0, "started": 0}
    d_ = s3
    while d_ <= e3:
        c = actuals.get(d_)
        if c:
            c3["disb"] += c["disb"]
            c3["af"] += c["af"]
            c3["started"] += c["started"]
        d_ += timedelta(days=1)

    rem_days = dim if today < start else 0 if today > end else (end - today).days + 1
    run_rate = (full_amt / nf) if nf else None
    projected = (full_amt + run_rate * (dim - nf)) if nf else None

    month_tgt_amt = sum(x["t_amt"] for x in days_out)
    month_tgt_disb = sum(x["t_disb"] for x in days_out)
    month_tgt_af = sum(x["t_af"] for x in days_out)
    month_tgt_started = sum(x["t_started"] for x in days_out)
    month_tgt_coll = sum(x["t_coll"] for x in days_out)

    has_any_target = bool(plan) or any(v["_uploaded"] for v in dt_map.values())
    pace_amt = sum(dt_map[date.fromisoformat(x["date"])]["disb_amount"] for x in full)
    pace_disb = sum(dt_map[date.fromisoformat(x["date"])]["disb_count"] for x in full)
    need_amt_day = (max(0.0, month_tgt_amt - full_amt) / rem_days) if has_any_target and rem_days else None
    need_cnt_day = (need_amt_day / (mtd_ats or (plan["ats"] if plan else 1))) if need_amt_day is not None else None

    overall = []
    if has_any_target:
        r3_af_disb = _pct(c3["disb"], c3["af"])
        r3_s_af = _pct(c3["af"], c3["started"])
        overall = [
            {
                "metric": "MTD disbursal amount ₹", "fmt": "inr",
                "target": month_tgt_amt, "actual": mtd_amt,
                "ach": _pct(mtd_amt, month_tgt_amt), "pace": _pct(full_amt, pace_amt) if nf else None,
                "need": need_amt_day,
            },
            {
                "metric": "ATS ₹", "fmt": "inr",
                "target": plan["ats"] if plan else (month_tgt_amt / month_tgt_disb if month_tgt_disb else None),
                "actual": mtd_ats,
                "ach": _pct(mtd_ats, plan["ats"]) if mtd_ats and plan else None,
                "pace": None, "need": None,
            },
            {
                "metric": "MTD disbursal count", "fmt": "int",
                "target": round(month_tgt_disb), "actual": mtd_disb,
                "ach": _pct(mtd_disb, month_tgt_disb),
                "pace": _pct(full_disb, pace_disb) if nf else None,
                "need": need_cnt_day,
            },
            {
                "metric": "Daily disbursal count (avg)", "fmt": "int",
                "target": round(month_tgt_disb / dim, 1),
                "actual": round(full_disb / nf, 1) if nf else None,
                "ach": _pct(full_disb / nf, month_tgt_disb / dim) if nf and month_tgt_disb else None,
                "pace": None, "need": need_cnt_day,
            },
            {
                "metric": "AF → disbursal ratio % (last 3d)", "fmt": "pct",
                "target": plan["af_to_disb_pct"] if plan else _pct(month_tgt_disb, month_tgt_af),
                "actual": r3_af_disb,
                "gap_pp": round(r3_af_disb - plan["af_to_disb_pct"], 2) if r3_af_disb is not None and plan else None,
                "note": f"MTD {_pct(mtd_disb, mtd_af) or 0:.2f}%",
            },
            {
                "metric": "Daily AF payments (avg)", "fmt": "int",
                "target": round(month_tgt_af / dim, 1),
                "actual": round(full_af / nf, 1) if nf else None,
                "ach": _pct(full_af / nf, month_tgt_af / dim) if nf and month_tgt_af else None,
                "need": (need_cnt_day / ((r3_af_disb or (plan["af_to_disb_pct"] if plan else 10)) / 100.0))
                        if need_cnt_day else None,
            },
            {
                "metric": "Journeys started → AF % (last 3d)", "fmt": "pct",
                "target": plan["signup_to_af_pct"] if plan else _pct(month_tgt_af, month_tgt_started),
                "actual": r3_s_af,
                "gap_pp": round(r3_s_af - plan["signup_to_af_pct"], 2) if r3_s_af is not None and plan else None,
                "note": f"MTD {_pct(mtd_af, mtd_started) or 0:.2f}%",
            },
            {
                "metric": "Daily journeys started (avg)", "fmt": "int",
                "target": round(month_tgt_started / dim, 1),
                "actual": round(full_started / nf, 1) if nf else None,
                "ach": _pct(full_started / nf, month_tgt_started / dim) if nf and month_tgt_started else None,
            },
            {
                "metric": "MTD collections ₹", "fmt": "inr",
                "target": month_tgt_coll or None, "actual": mtd_coll,
                "ach": _pct(mtd_coll, month_tgt_coll) if month_tgt_coll else None,
                "need": (max(0.0, month_tgt_coll - mtd_coll) / rem_days) if month_tgt_coll and rem_days else None,
            },
        ]

    # Lender × Fresh/Repeat table
    seg_actuals = _segment_actuals(start, last, today, lender)
    seg_targets = {(s["lender"], s["ctype"]): s for s in (t.get("segments") or [])} if t else {}
    seg_keys = sorted(set(seg_targets) | set(seg_actuals), key=lambda k: (k[0], k[1]))
    zero_act = {"cnt": 0, "amt": 0.0, "af": 0, "cnt_full": 0, "amt_full": 0.0, "af_full": 0}
    segment_rows = []
    for k in seg_keys:
        act = seg_actuals.get(k, zero_act)
        tg = seg_targets.get(k, {})
        row = {"lender": k[0], "ctype": k[1].capitalize(), "has_target": k in seg_targets}
        for mkey, tkey in (("cnt", "disb_count"), ("amt", "disb_amount"), ("af", "af")):
            tv = tg.get(tkey)
            av, av_full = act[mkey], act[f"{mkey}_full"]
            row[f"t_{mkey}"] = tv
            row[f"a_{mkey}"] = av
            row[f"ach_{mkey}"] = _pct(av, tv) if tv else None
            row[f"pace_{mkey}"] = _pct(av_full, tv / dim * nf) if tv and nf else None
            row[f"need_{mkey}"] = (max(0.0, tv - av_full) / rem_days) if tv is not None and rem_days else None
            row[f"proj_{mkey}"] = (av_full + av_full / nf * (dim - nf)) if nf else None
        segment_rows.append(row)

    return {
        "month": month,
        "month_label": start.strftime("%B %Y"),
        "has_target": has_any_target,
        "has_monthly_plan": bool(plan),
        "target_inputs": t,
        "target_default": (
            {"from": default_from, "label": date.fromisoformat(f"{default_from}-01").strftime("%B %Y")}
            if default_from else None
        ),
        "plan": plan,
        "target_segments": (t.get("segments") or []) if t else [],
        "kpis": {
            "mtd_amt": mtd_amt,
            "mtd_disb": mtd_disb,
            "mtd_af": mtd_af,
            "mtd_started": mtd_started,
            "mtd_coll": mtd_coll,
            "mtd_ats": mtd_ats,
            "target_amt": month_tgt_amt if has_any_target else None,
            "target_disb": round(month_tgt_disb) if has_any_target else None,
            "target_af": round(month_tgt_af) if has_any_target else None,
            "target_started": round(month_tgt_started) if has_any_target else None,
            "amt_ach_pct": _pct(mtd_amt, month_tgt_amt) if has_any_target else None,
            "pace_pct": _pct(full_amt, pace_amt) if has_any_target and nf else None,
            "pace_expected_amt": pace_amt if has_any_target else None,
            "full_amt": full_amt,
            "full_days": nf,
            "rem_days": rem_days,
            "days_in_month": dim,
            "need_amt_day": need_amt_day,
            "need_cnt_day": need_cnt_day,
            "run_rate": run_rate,
            "projected": projected,
            "projected_pct": _pct(projected, month_tgt_amt) if projected and month_tgt_amt else None,
        },
        "chart": [
            {
                "day": x["label"][4:],
                "target": round(x["t_cum_amt"] / 1e5, 2) if has_any_target else None,
                "actual": round(x["cum_amt"] / 1e5, 2) if x.get("cum_amt") is not None else None,
            }
            for x in days_out
        ],
        "overall": overall,
        "days": days_out,
        "segments": segment_rows,
        "by_lender": _mtd_lenders(start, last),
        "by_source": _mtd_sources(start, last),
    }


# ── Period Comparisons (Daily / Monthly / Quarterly / Yearly) ────────────────

_PERIOD_KPI_SPEC = [
    ("started",           "Journeys started",         "int", True),
    ("avg_started_day",   "Avg started / day",        "int", True),
    ("af_paid",           "AF payments",              "int", True),
    ("af_amount",         "AF collections ₹",         "inr", True),
    ("avg_af",            "Avg AF paid ₹",            "inr", True),
    ("kyc_started",       "KYC started",              "int", True),
    ("kyc_approved",      "KYC approved",             "int", True),
    ("kyc_rejected",      "KYC rejected",             "int", False),
    ("applications",      "Loan applications",        "int", True),
    ("approved",          "Loans approved",           "int", True),
    ("rejected",          "Loans rejected",           "int", False),
    ("approval_pct",      "Loan approval %",          "pct", True),
    ("disbursed",         "Disbursals",               "int", True),
    ("gross_amount",      "Disbursed gross ₹",        "inr", True),
    ("net_amount",        "Net to customer ₹",        "inr", True),
    ("avg_ticket",        "ATS ₹",                    "inr", True),
    ("fresh_disb",        "Fresh disbursals",         "int", True),
    ("repeat_disb",       "Repeat disbursals",        "int", True),
    ("ats_fresh",         "ATS fresh ₹",              "inr", True),
    ("ats_repeat",        "ATS repeat ₹",             "inr", True),
    ("af_to_disb_pct",    "AF → disbursal %",         "pct", True),
    ("started_to_disb_pct", "Started → disbursal %",  "pct", True),
    ("emis_paid",         "EMIs collected",           "int", True),
    ("collected",         "Repayments collected ₹",   "inr", True),
    ("on_time_pct",       "On-time collections %",    "pct", True),
]


def _delta(cur, prev, fmt: str, higher_is_better: bool):
    if cur is None or prev is None:
        return None, None, None
    ab = round(float(cur) - float(prev), 2)
    if fmt == "pct":
        rel = None
    else:
        rel = round(100.0 * ab / float(prev), 2) if prev > 0 else None
    better = None if ab == 0 else (ab > 0 if higher_is_better else ab < 0)
    return ab, rel, better


def _multi_range_period_metrics(ranges: list[tuple[date, date]], lender: str | None = None) -> list[dict]:
    """Compute all period KPIs across N [d0, d1] ranges using one scan per RapidMoney table."""
    if not ranges:
        return []
    lo = min(a for a, _ in ranges)
    hi = max(max(z for _, z in ranges), lo)

    params: dict = {"lo": lo.isoformat(), "hi": hi.isoformat(), "lender": lender, "disb": list(DISBURSED_STATES)}
    for i, (a, z) in enumerate(ranges):
        params[f"r{i}a"] = a.isoformat()
        params[f"r{i}z"] = max(z, a - timedelta(days=1)).isoformat()

    def filt(i: int, col: str) -> str:
        # When z < a (empty range), condition evaluates false cleanly.
        return f"WHERE {col} >= %(r{i}a)s::date AND {col} < (%(r{i}z)s::date + 1)"

    # 1. Workflows started
    wf_sel = ", ".join(
        f"COUNT(*) FILTER ({filt(i, 'w.workflow_started_at')}) AS r{i}__started"
        for i in range(len(ranges))
    )
    wf_row = rpm_one(f"""
        SELECT {wf_sel}
        FROM rapidmoney_workflows_table w
        WHERE w.workflow_started_at IS NOT NULL AND {_day_range_sql('w.workflow_started_at', 'lo', 'hi')} AND {_WF_L}
    """, params)

    # 1b. Sign-ups: registrations, the real top of the funnel.
    #
    # Counted from rapidmoney_users_table so this matches the Sign Ups card on
    # the Overview exactly. Deliberately NOT workflows: a person can start
    # several journeys, so workflows (~283k/30d) run ahead of people (~258k),
    # and labelling either "Sign Ups" while the other page shows the opposite
    # number is how two dashboards stop agreeing.
    #
    # A user carries no lender -- nobody belongs to one until they apply -- so
    # this ignores the lender filter and the payload flags it.
    su_sel = ", ".join(
        f"COUNT(*) FILTER ({filt(i, 'u.created_at')}) AS r{i}__signups"
        for i in range(len(ranges))
    )
    su_row = rpm_one(f"""
        SELECT {su_sel}
        FROM rapidmoney_users_table u
        WHERE u.created_at IS NOT NULL AND {_day_range_sql('u.created_at', 'lo', 'hi')}
    """, params)

    # 2. Assessment fee payments
    af_sel = ", ".join(
        f"COUNT(*) FILTER ({filt(i, 't.completed_at')}) AS r{i}__af_paid, "
        f"COALESCE(SUM(t.amount) FILTER ({filt(i, 't.completed_at')}), 0) AS r{i}__af_amount"
        for i in range(len(ranges))
    )
    af_row = rpm_one(f"""
        SELECT {af_sel}
        FROM rapidmoney_transactions_table t
        JOIN rapidmoney_kyc_table k ON k.kyc_id = t.kyc_id
        WHERE t.transaction_type = 'assessment_fee' AND t.status = 'completed'
          AND t.completed_at IS NOT NULL AND {_day_range_sql('t.completed_at', 'lo', 'hi')} AND {_K_L}
    """, params)

    # 3. KYC
    kyc_sel = ", ".join(
        f"COUNT(*) FILTER ({filt(i, 'k.created_at')}) AS r{i}__kyc_started, "
        f"COUNT(*) FILTER ({filt(i, 'k.created_at')} AND k.lender_approval_status IN ('approved','approved_by_lender')) AS r{i}__kyc_approved, "
        f"COUNT(*) FILTER ({filt(i, 'k.created_at')} AND k.lender_approval_status LIKE 'rejected%%') AS r{i}__kyc_rejected"
        for i in range(len(ranges))
    )
    kyc_row = rpm_one(f"""
        SELECT {kyc_sel}
        FROM rapidmoney_kyc_table k
        WHERE k.created_at IS NOT NULL AND {_day_range_sql('k.created_at', 'lo', 'hi')} AND {_K_L}
    """, params)

    # 4. Loans
    loan_sel = ", ".join(
        f"COUNT(*) FILTER ({filt(i, 'l.application_date')}) AS r{i}__applications, "
        f"COUNT(*) FILTER ({filt(i, 'l.application_date')} AND l.status <> 'rejected') AS r{i}__approved, "
        f"COUNT(*) FILTER ({filt(i, 'l.application_date')} AND l.status = 'rejected') AS r{i}__rejected"
        for i in range(len(ranges))
    )
    loan_row = rpm_one(f"""
        SELECT {loan_sel}
        FROM rapidmoney_loans_table l
        WHERE l.application_date IS NOT NULL AND {_day_range_sql('l.application_date', 'lo', 'hi')} AND {_L_L}
    """, params)

    # 5. Disbursals + fresh/repeat split (only first_disb for all funded customers)
    disb_sel = ", ".join(
        f"COUNT(*) FILTER ({filt(i, 'd.disbursed_at')}) AS r{i}__disbursed, "
        f"COALESCE(SUM(d.amount) FILTER ({filt(i, 'd.disbursed_at')}), 0) AS r{i}__gross_amount, "
        f"COALESCE(SUM(d.net_disbursed_amount) FILTER ({filt(i, 'd.disbursed_at')}), 0) AS r{i}__net_amount, "
        f"COUNT(*) FILTER ({filt(i, 'd.disbursed_at')} AND d.disbursed_at = fd.first_at) AS r{i}__fresh_disb, "
        f"COUNT(*) FILTER ({filt(i, 'd.disbursed_at')} AND d.disbursed_at > fd.first_at) AS r{i}__repeat_disb, "
        f"COALESCE(SUM(d.amount) FILTER ({filt(i, 'd.disbursed_at')} AND d.disbursed_at = fd.first_at), 0) AS r{i}__fresh_amt, "
        f"COALESCE(SUM(d.amount) FILTER ({filt(i, 'd.disbursed_at')} AND d.disbursed_at > fd.first_at), 0) AS r{i}__repeat_amt"
        for i in range(len(ranges))
    )
    disb_row = rpm_one(f"""
        WITH first_disb AS (
            SELECT l.customer_id, MIN(d.disbursed_at) AS first_at
            FROM rapidmoney_loan_disbursement_table d
            JOIN rapidmoney_loans_table l ON l.loan_id = d.loan_id
            WHERE d.status = 'completed' AND l.status = ANY(%(disb)s) AND d.disbursed_at IS NOT NULL
            GROUP BY 1
        )
        SELECT {disb_sel}
        FROM rapidmoney_loan_disbursement_table d
        JOIN rapidmoney_loans_table l ON l.loan_id = d.loan_id
        JOIN first_disb fd ON fd.customer_id = l.customer_id
        WHERE d.status = 'completed' AND l.status = ANY(%(disb)s)
          AND d.disbursed_at IS NOT NULL AND {_day_range_sql('d.disbursed_at', 'lo', 'hi')} AND {_L_L}
    """, params)

    # 6. Repayments
    rep_sel = ", ".join(
        f"COUNT(*) FILTER ({filt(i, 'r.payment_date')}) AS r{i}__emis_paid, "
        f"COALESCE(SUM(r.paid_total) FILTER ({filt(i, 'r.payment_date')}), 0) AS r{i}__collected, "
        f"COUNT(*) FILTER ({filt(i, 'r.payment_date')} AND r.payment_date <= r.emi_date) AS r{i}__on_time"
        for i in range(len(ranges))
    )
    rep_row = rpm_one(f"""
        SELECT {rep_sel}
        FROM rapidmoney_repayment_report r
        WHERE r.payment_date IS NOT NULL AND {_day_range_sql('r.payment_date', 'lo', 'hi')} AND {_R_L}
    """, params)

    out = []
    for i, (a, z) in enumerate(ranges):
        days_n = max(1, (z - a).days + 1) if z >= a else 1
        started = int(wf_row.get(f"r{i}__started") or 0)
        signups = int(su_row.get(f"r{i}__signups") or 0)
        af_paid = int(af_row.get(f"r{i}__af_paid") or 0)
        af_amount = float(af_row.get(f"r{i}__af_amount") or 0)
        kyc_started = int(kyc_row.get(f"r{i}__kyc_started") or 0)
        kyc_approved = int(kyc_row.get(f"r{i}__kyc_approved") or 0)
        kyc_rejected = int(kyc_row.get(f"r{i}__kyc_rejected") or 0)
        apps = int(loan_row.get(f"r{i}__applications") or 0)
        approved = int(loan_row.get(f"r{i}__approved") or 0)
        rejected = int(loan_row.get(f"r{i}__rejected") or 0)
        disbursed = int(disb_row.get(f"r{i}__disbursed") or 0)
        gross = float(disb_row.get(f"r{i}__gross_amount") or 0)
        net = float(disb_row.get(f"r{i}__net_amount") or 0)
        fresh_d = int(disb_row.get(f"r{i}__fresh_disb") or 0)
        rep_d = int(disb_row.get(f"r{i}__repeat_disb") or 0)
        fresh_a = float(disb_row.get(f"r{i}__fresh_amt") or 0)
        rep_a = float(disb_row.get(f"r{i}__repeat_amt") or 0)
        emis = int(rep_row.get(f"r{i}__emis_paid") or 0)
        collected = float(rep_row.get(f"r{i}__collected") or 0)
        on_time = int(rep_row.get(f"r{i}__on_time") or 0)

        out.append({
            "signups": signups,
            "avg_signups_day": round(signups / days_n),
            "signup_to_af_pct": _pct(af_paid, signups),
            "signup_to_disb_pct": _pct(disbursed, signups),
            "started": started,
            "avg_started_day": round(started / days_n),
            "af_paid": af_paid,
            "af_amount": af_amount,
            "avg_af": round(af_amount / af_paid) if af_paid else None,
            "kyc_started": kyc_started,
            "kyc_approved": kyc_approved,
            "kyc_rejected": kyc_rejected,
            "applications": apps,
            "approved": approved,
            "rejected": rejected,
            "approval_pct": _pct(approved, apps),
            "disbursed": disbursed,
            "gross_amount": gross,
            "net_amount": net,
            "avg_ticket": round(gross / disbursed) if disbursed else None,
            "fresh_disb": fresh_d,
            "repeat_disb": rep_d,
            "ats_fresh": round(fresh_a / fresh_d) if fresh_d else None,
            "ats_repeat": round(rep_a / rep_d) if rep_d else None,
            "af_to_disb_pct": _pct(disbursed, af_paid),
            "started_to_disb_pct": _pct(disbursed, started),
            "emis_paid": emis,
            "collected": collected,
            "on_time_pct": _pct(on_time, emis),
        })
    return out


def _followup_pair(cur: tuple[date, date], prev: tuple[date, date], now: datetime, w: int,
                   lender: str | None) -> list[dict]:
    """Within-table workflow maturity: % completed within `w` days among workflows old enough."""
    win = "make_interval(days => %(w)s)"
    naive_now = now.replace(tzinfo=None)
    p = {
        "c0": cur[0].isoformat(), "c1": cur[1].isoformat(),
        "p0": prev[0].isoformat(), "p1": prev[1].isoformat(),
        "now": naive_now, "w": int(w), "lender": lender,
    }
    rc = _day_range_sql("w.workflow_started_at", "c0", "c1")
    rp = _day_range_sql("w.workflow_started_at", "p0", "p1")
    row = rpm_one(f"""
        SELECT
            COUNT(*) FILTER (WHERE {rc} AND w.workflow_started_at + {win} <= %(now)s) AS c_ns,
            COUNT(*) FILTER (WHERE {rc} AND w.workflow_started_at + {win} <= %(now)s
                               AND w.overall_status = 'completed'
                               AND w.workflow_completed_at <= w.workflow_started_at + {win}) AS c_comp,
            COUNT(*) FILTER (WHERE {rc} AND w.workflow_started_at + {win} <= %(now)s
                               AND w.overall_status = 'rejected') AS c_rej,
            COUNT(*) FILTER (WHERE {rp} AND w.workflow_started_at + {win} <= %(now)s) AS p_ns,
            COUNT(*) FILTER (WHERE {rp} AND w.workflow_started_at + {win} <= %(now)s
                               AND w.overall_status = 'completed'
                               AND w.workflow_completed_at <= w.workflow_started_at + {win}) AS p_comp,
            COUNT(*) FILTER (WHERE {rp} AND w.workflow_started_at + {win} <= %(now)s
                               AND w.overall_status = 'rejected') AS p_rej
        FROM rapidmoney_workflows_table w
        WHERE ({rc} OR {rp}) AND {_WF_L}
    """, p)

    c_ns, p_ns = int(row.get("c_ns") or 0), int(row.get("p_ns") or 0)
    c_comp = _pct(row.get("c_comp"), c_ns)
    p_comp = _pct(row.get("p_comp"), p_ns)
    c_rej = _pct(row.get("c_rej"), c_ns)
    p_rej = _pct(row.get("p_rej"), p_ns)

    ab1, _, b1 = _delta(c_comp, p_comp, "pct", True)
    ab2, _, b2 = _delta(c_rej, p_rej, "pct", False)
    return [
        {
            "metric": f"Started → completed within {w}d (%)", "fmt": "pct",
            "cur": c_comp, "prev": p_comp, "abs": ab1, "rel": None, "better": b1,
            "note": f"{c_ns:,} vs {p_ns:,} matured",
        },
        {
            "metric": f"Started → rejected ({w}d cohort %)", "fmt": "pct",
            "cur": c_rej, "prev": p_rej, "abs": ab2, "rel": None, "better": b2,
            "note": f"{c_ns:,} vs {p_ns:,} matured",
        },
    ]


def _period_by_lender(cur: tuple[date, date], prev: tuple[date, date]) -> list[dict]:
    """Current vs prior per lender (ignores lender filter)."""
    p = {
        "c0": cur[0].isoformat(), "c1": cur[1].isoformat(),
        "p0": prev[0].isoformat(), "p1": prev[1].isoformat(),
        "disb": list(DISBURSED_STATES),
    }
    rc_af = _day_range_sql("t.completed_at", "c0", "c1")
    rp_af = _day_range_sql("t.completed_at", "p0", "p1")
    af_rows = rpm_query(f"""
        SELECT COALESCE(k.lender_name, 'Not assigned') AS lender,
               COUNT(*) FILTER (WHERE {rc_af}) AS c_af,
               COUNT(*) FILTER (WHERE {rp_af}) AS p_af
        FROM rapidmoney_transactions_table t
        JOIN rapidmoney_kyc_table k ON k.kyc_id = t.kyc_id
        WHERE t.transaction_type = 'assessment_fee' AND t.status = 'completed'
          AND t.completed_at IS NOT NULL AND ({rc_af} OR {rp_af})
        GROUP BY 1
    """, p)

    rc_ln = _day_range_sql("l.application_date", "c0", "c1")
    rp_ln = _day_range_sql("l.application_date", "p0", "p1")
    loan_rows = rpm_query(f"""
        SELECT COALESCE(l.lender_name, 'Not assigned') AS lender,
               COUNT(*) FILTER (WHERE {rc_ln}) AS c_apps,
               COUNT(*) FILTER (WHERE {rp_ln}) AS p_apps
        FROM rapidmoney_loans_table l
        WHERE l.application_date IS NOT NULL AND ({rc_ln} OR {rp_ln})
        GROUP BY 1
    """, p)

    rc_d = _day_range_sql("d.disbursed_at", "c0", "c1")
    rp_d = _day_range_sql("d.disbursed_at", "p0", "p1")
    disb_rows = rpm_query(f"""
        SELECT COALESCE(l.lender_name, 'Not assigned') AS lender,
               COUNT(*) FILTER (WHERE {rc_d}) AS c_disb,
               COUNT(*) FILTER (WHERE {rp_d}) AS p_disb,
               COALESCE(SUM(d.amount) FILTER (WHERE {rc_d}), 0) AS c_amt,
               COALESCE(SUM(d.amount) FILTER (WHERE {rp_d}), 0) AS p_amt
        FROM rapidmoney_loan_disbursement_table d
        JOIN rapidmoney_loans_table l ON l.loan_id = d.loan_id
        WHERE d.status = 'completed' AND l.status = ANY(%(disb)s)
          AND d.disbursed_at IS NOT NULL AND ({rc_d} OR {rp_d})
        GROUP BY 1
    """, p)

    af_m = {r["lender"]: r for r in af_rows}
    ln_m = {r["lender"]: r for r in loan_rows}
    db_m = {r["lender"]: r for r in disb_rows}
    lenders = sorted(set(af_m) | set(ln_m) | set(db_m))

    out = []
    tot = {"c_af": 0, "p_af": 0, "c_apps": 0, "p_apps": 0, "c_disb": 0, "p_disb": 0, "c_amt": 0.0, "p_amt": 0.0}
    for name in lenders:
        a, l_, d_ = af_m.get(name, {}), ln_m.get(name, {}), db_m.get(name, {})
        c_af, p_af = int(a.get("c_af") or 0), int(a.get("p_af") or 0)
        c_apps, p_apps = int(l_.get("c_apps") or 0), int(l_.get("p_apps") or 0)
        c_disb, p_disb = int(d_.get("c_disb") or 0), int(d_.get("p_disb") or 0)
        c_amt, p_amt = float(d_.get("c_amt") or 0), float(d_.get("p_amt") or 0)
        for k, v in (("c_af", c_af), ("p_af", p_af), ("c_apps", c_apps), ("p_apps", p_apps),
                     ("c_disb", c_disb), ("p_disb", p_disb), ("c_amt", c_amt), ("p_amt", p_amt)):
            tot[k] += v
        out.append({
            "lender": name,
            "af_paid": c_af, "af_prev": p_af,
            "applications": c_apps, "apps_prev": p_apps,
            "disbursed": c_disb, "disb_prev": p_disb,
            "gross_amount": c_amt, "gross_prev": p_amt,
            "ats": round(c_amt / c_disb) if c_disb else None,
            "ats_prev": round(p_amt / p_disb) if p_disb else None,
            "af_to_disb": _pct(c_disb, c_af),
            "af_to_disb_prev": _pct(p_disb, p_af),
        })
    out.sort(key=lambda x: -x["gross_amount"])
    out.append({
        "lender": "Overall",
        "af_paid": tot["c_af"], "af_prev": tot["p_af"],
        "applications": tot["c_apps"], "apps_prev": tot["p_apps"],
        "disbursed": tot["c_disb"], "disb_prev": tot["p_disb"],
        "gross_amount": tot["c_amt"], "gross_prev": tot["p_amt"],
        "ats": round(tot["c_amt"] / tot["c_disb"]) if tot["c_disb"] else None,
        "ats_prev": round(tot["p_amt"] / tot["p_disb"]) if tot["p_disb"] else None,
        "af_to_disb": _pct(tot["c_disb"], tot["c_af"]),
        "af_to_disb_prev": _pct(tot["p_disb"], tot["p_af"]),
        "is_total": True,
    })
    return out


def _period_by_source(cur: tuple[date, date], prev: tuple[date, date], limit: int = 15) -> list[dict]:
    """Top UTM sources comparing current vs prior window via application_id."""
    p = {
        "c0": cur[0].isoformat(), "c1": cur[1].isoformat(),
        "p0": prev[0].isoformat(), "p1": prev[1].isoformat(),
        "disb": list(DISBURSED_STATES), "limit": limit,
    }
    rc = _day_range_sql("u.created_at", "c0", "c1")
    rp = _day_range_sql("u.created_at", "p0", "p1")
    rows = rpm_query(f"""
        SELECT COALESCE(NULLIF(TRIM(u.utm_source), ''), '(none)') AS source,
               COUNT(DISTINCT w.user_id) FILTER (WHERE {rc})    AS c_users,
               COUNT(DISTINCT w.user_id) FILTER (WHERE {rp})    AS p_users,
               COUNT(DISTINCT l.loan_id) FILTER (WHERE {rc})    AS c_apps,
               COUNT(DISTINCT l.loan_id) FILTER (WHERE {rp})    AS p_apps,
               COUNT(DISTINCT l.loan_id) FILTER (WHERE {rc} AND l.status = ANY(%(disb)s)) AS c_disb,
               COUNT(DISTINCT l.loan_id) FILTER (WHERE {rp} AND l.status = ANY(%(disb)s)) AS p_disb,
               COALESCE(SUM(d.amount) FILTER (WHERE {rc}), 0)   AS c_amt
        FROM rapidmoney_workflow_utm u
        JOIN rapidmoney_workflows_table w ON w.workflow_id = u.workflow_id
        LEFT JOIN rapidmoney_loans_table l ON l.application_id = w.application_id
        LEFT JOIN rapidmoney_loan_disbursement_table d
               ON d.loan_id = l.loan_id AND d.status = 'completed'
        WHERE ({rc} OR {rp})
        GROUP BY 1
        ORDER BY 2 DESC
        LIMIT %(limit)s
    """, p)
    return [
        {
            "source": r["source"],
            "users": int(r["c_users"] or 0), "users_prev": int(r["p_users"] or 0),
            "applications": int(r["c_apps"] or 0), "apps_prev": int(r["p_apps"] or 0),
            "disbursed": int(r["c_disb"] or 0), "disb_prev": int(r["p_disb"] or 0),
            "gross_amount": float(r["c_amt"] or 0),
        }
        for r in rows
    ]


def _best_day(before_day: date, by: str, lender: str | None) -> tuple[date, int] | None:
    p = {"day": before_day.isoformat(), "lender": lender, "disb": list(DISBURSED_STATES)}
    if by == "af_paid":
        rows = rpm_query(f"""
            SELECT t.completed_at::date AS d, COUNT(*) AS n
            FROM rapidmoney_transactions_table t
            JOIN rapidmoney_kyc_table k ON k.kyc_id = t.kyc_id
            WHERE t.transaction_type = 'assessment_fee' AND t.status = 'completed'
              AND t.completed_at IS NOT NULL AND t.completed_at < %(day)s::date AND {_K_L}
            GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT 1
        """, p)
    elif by == "started":
        rows = rpm_query(f"""
            SELECT w.workflow_started_at::date AS d, COUNT(*) AS n
            FROM rapidmoney_workflows_table w
            WHERE w.workflow_started_at IS NOT NULL AND w.workflow_started_at < %(day)s::date AND {_WF_L}
            GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT 1
        """, p)
    else:
        rows = rpm_query(f"""
            SELECT d.disbursed_at::date AS d, COUNT(*) AS n
            FROM rapidmoney_loan_disbursement_table d
            JOIN rapidmoney_loans_table l ON l.loan_id = d.loan_id
            WHERE d.status = 'completed' AND l.status = ANY(%(disb)s)
              AND d.disbursed_at IS NOT NULL AND d.disbursed_at < %(day)s::date AND {_L_L}
            GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT 1
        """, p)
    return (rows[0]["d"], int(rows[0]["n"])) if rows else None


def period_report(
    grain: str,
    *,
    lender: str | None = None,
    day: str | None = None,
    cmp: str = "dod",
    best_by: str = "disbursed",
    hist_n: int = 14,
    month: str | None = None,
    quarter: str | None = None,
    year_type: str = "fy",
    year: int | None = None,
    mode: str = "matched",
    follow: int = 7,
    complete_only: bool = True,
) -> dict:
    """Unified period comparison backend for Daily, Monthly, Quarterly, and Yearly."""
    now = now_ist()
    today = now.date()
    bounds = _data_bounds()
    first_day = bounds["first_day"]
    # When complete_only is True, anchor to yesterday (or latest complete disbursal day)
    # so running/partial-sync today never drags down MTD/DoD comparisons.
    last = min(today - timedelta(days=1), bounds["disb_max"]) if complete_only else today
    if last < first_day:
        last = today

    if grain == "daily":
        cur_day = date.fromisoformat(day) if day else last
        cur = (cur_day, cur_day)
        if cmp == "wow":
            pday, label = cur_day - timedelta(days=7), "same weekday last week"
        elif cmp == "mom":
            pday, label = add_months(cur_day, -1), "same date last month"
        elif cmp == "best":
            best = _best_day(cur_day, best_by, lender)
            pday = best[0] if best else cur_day - timedelta(days=1)
            by_lab = {"disbursed": "disbursals", "af_paid": "AF payments", "started": "journeys started"}.get(best_by, best_by)
            label = f"best day so far by {by_lab} ({pday.strftime('%a %d %b %Y')}: {best[1] if best else 0:,})"
        else:
            pday, label = cur_day - timedelta(days=1), "previous day"
        prev = (pday, pday)
        hist_n = hist_n if hist_n in (7, 14, 30) else 14
        hist = [
            (x, x, x.strftime("%a %d %b"))
            for x in (cur_day - timedelta(days=hist_n - 1 - i) for i in range(hist_n))
        ]
    elif grain == "monthly":
        m = month_start(date.fromisoformat(f"{month[:7]}-01") if month else last)
        start, pstart = m, add_months(m, -1)
        mend, pend = month_end(m), month_end(pstart)
        if mode == "full" and mend < today:
            cur, prev = (start, mend), (pstart, pend)
            label = "previous month (full)"
        else:
            anchor = min(last, mend) if m <= month_start(last) else mend
            n = max(1, min((anchor - start).days + 1, pend.day))
            cur = (start, start + timedelta(days=n - 1))
            prev = (pstart, pstart + timedelta(days=n - 1))
            label = "previous month (matched days)"
        hist = []
        for k in range(11, -1, -1):
            mm = add_months(m, -k)
            hist.append((mm, min(month_end(mm), last), mm.strftime("%b %Y")))
    elif grain == "quarterly":
        qd = date.fromisoformat(quarter) if quarter else last
        start, end, _, _ = fy_quarter(qd)
        pstart, pend, _, _ = fy_quarter(add_months(start, -3))
        if mode == "full" and end < today:
            cur, prev = (start, end), (pstart, pend)
            label = f"previous quarter, {qlab(pstart)}"
        else:
            anchor = min(last, end) if start <= last else end
            n = max(1, min((anchor - start).days + 1, (pend - pstart).days + 1))
            cur = (start, start + timedelta(days=n - 1))
            prev = (pstart, pstart + timedelta(days=n - 1))
            label = f"previous quarter, {qlab(pstart)} (matched days)"
        hist = []
        for k in range(7, -1, -1):
            qs, qe, _, _ = fy_quarter(add_months(start, -3 * k))
            hist.append((qs, min(qe, last), qlab(qs)))
    else:  # yearly
        yt = "cy" if year_type == "cy" else "fy"
        y = int(year) if year else (last.year if yt == "cy" or last.month >= 4 else last.year - 1)
        start = date(y, 1, 1) if yt == "cy" else date(y, 4, 1)
        end = add_years(start, 1) - timedelta(days=1)
        if mode == "full" and end < today:
            cur = (start, end)
            label = "previous full year"
        else:
            cur = (start, min(end, last))
            label = "same period last year"
        prev = (add_years(cur[0], -1), add_years(cur[1], -1))
        hist = []
        ms = start
        while ms <= end:
            if ms <= last:
                hist.append((ms, min(month_end(ms), last), ms.strftime("%b %Y")))
            ms = add_months(ms, 1)

    hist_used = [h for h in hist if h[1] >= first_day and h[0] <= last]
    ranges = [cur, prev] + [(s, e) for s, e, _ in hist_used]
    aggs = _multi_range_period_metrics(ranges, lender)
    A, B = aggs[0], aggs[1]
    has_prev = prev[1] >= first_day

    ledger = []
    for k, mlabel, fmt, hib in _PERIOD_KPI_SPEC:
        cur_v = A.get(k)
        prev_v = B.get(k) if has_prev else None
        ab, rel, better = _delta(cur_v, prev_v, fmt, hib)
        ledger.append({
            "key": k, "metric": mlabel, "fmt": fmt,
            "cur": cur_v, "prev": prev_v, "abs": ab, "rel": rel, "better": better,
        })

    if grain in ("daily", "monthly", "quarterly"):
        w = 30 if int(follow) == 30 else 7
        ledger.extend(_followup_pair(cur, prev, now, w, lender))

    history = [
        {"period": hlab, "start": s.isoformat(), "end": e.isoformat(), **row}
        for (s, e, hlab), row in zip(hist_used, aggs[2:])
    ]

    note = "" if has_prev else (
        f"No RapidMoney data in comparison window (records begin {first_day.strftime('%d %b %Y')})."
    )
    return {
        "grain": grain,
        "day": cur[0].isoformat() if grain == "daily" else None,
        "month": cur[0].strftime("%Y-%m") if grain == "monthly" else None,
        "quarter": cur[0].isoformat() if grain == "quarterly" else None,
        "year": cur[0].year if grain == "yearly" else None,
        "year_type": year_type if grain == "yearly" else None,
        "data_bounds": {
            "first_day": first_day.isoformat(),
            "last_complete_day": last.isoformat(),
            "wf_max": bounds["wf_max"].isoformat(),
            "disb_max": bounds["disb_max"].isoformat(),
        },
        "range": {
            "current": fmt_range(cur),
            "prior": fmt_range(prev),
            "label": label,
            "has_prev": has_prev,
        },
        "note": note,
        "kpis": {
            "signups": A["signups"], "signups_prev": B["signups"] if has_prev else None,
            "avg_signups_day": A["avg_signups_day"],
            "signups_all_lenders": True,
            "signup_to_af_pct": A["signup_to_af_pct"],
            "signup_to_af_prev": B["signup_to_af_pct"] if has_prev else None,
            "signup_to_disb_pct": A["signup_to_disb_pct"],
            "started": A["started"], "started_prev": B["started"] if has_prev else None,
            "avg_started_day": A["avg_started_day"],
            "af_paid": A["af_paid"], "af_prev": B["af_paid"] if has_prev else None,
            "af_amount": A["af_amount"],
            "disbursed": A["disbursed"], "disbursed_prev": B["disbursed"] if has_prev else None,
            "gross_amount": A["gross_amount"], "gross_prev": B["gross_amount"] if has_prev else None,
            "collected": A["collected"], "collected_prev": B["collected"] if has_prev else None,
            "avg_ticket": A["avg_ticket"], "ats_prev": B["avg_ticket"] if has_prev else None,
            "ats_fresh": A["ats_fresh"], "ats_repeat": A["ats_repeat"],
            "af_to_disb_pct": A["af_to_disb_pct"],
            "af_to_disb_prev": B["af_to_disb_pct"] if has_prev else None,
        },
        "ledger": ledger,
        "history": history,
        "by_lender": _period_by_lender(cur, prev),
        "by_source": _period_by_source(cur, prev),
    }
