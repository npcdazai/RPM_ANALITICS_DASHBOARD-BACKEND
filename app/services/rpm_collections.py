"""RapidMoney Collections analytics, NPA tracking, and Allocation management.

All business loan & repayment data is read-only from `rpm_db`
(`rapidmoney_loans_table`, `rapidmoney_loan_terms_table`).
Manual NPA settlement ledger entries and collection allocations are persisted
in the local dashboard database (`qcm.rpm_*` tables).

Privacy rules enforced throughout:
  - Never expose customer_name, phone/mobile_number, email, PAN, Aadhaar,
    bank_account, OTPs, or raw gateway_response JSONB.
  - Identify accounts exclusively by `loan_number` and `customer_id`.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import logging
import re
import uuid

from app.core.database import run_query, run_write, run_write_tx
from app.core.rpm_db import rpm_one, rpm_query
from app.services.rpm_analytics import DISBURSED_STATES

log = logging.getLogger(__name__)
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
_DISB_SQL = "('active', 'overdue', 'closed')"
_LENDER_SQL = "(%(lender)s IS NULL OR l.lender_name = %(lender)s)"

_TABLES_ENSURED = False


def now_ist() -> dt.datetime:
    return dt.datetime.now(IST)


def today_ist() -> dt.date:
    return now_ist().date()


def _d(val) -> dt.date:
    if isinstance(val, dt.date) and not isinstance(val, dt.datetime):
        return val
    if isinstance(val, dt.datetime):
        return val.date()
    return dt.date.fromisoformat(str(val)[:10])


def _month_start(d: dt.date) -> dt.date:
    return d.replace(day=1)


def _month_end(d: dt.date) -> dt.date:
    if d.month == 12:
        return dt.date(d.year + 1, 1, 1) - dt.timedelta(days=1)
    return dt.date(d.year, d.month + 1, 1) - dt.timedelta(days=1)


def _add_months(d: dt.date, delta: int) -> dt.date:
    idx = (d.year * 12 + (d.month - 1)) + delta
    y, m0 = divmod(idx, 12)
    m = m0 + 1
    last = _month_end(dt.date(y, m, 1)).day
    return dt.date(y, m, min(d.day, last))


def _f(v) -> float:
    return float(v or 0)


def _i(v) -> int:
    return int(v or 0)


def _pct(num, den) -> float | None:
    if not den:
        return None
    return round(100.0 * float(num or 0) / float(den), 2)


def _ensure_tables() -> None:
    """Create local qcm.rpm_* tables if absent (local writable DB only)."""
    global _TABLES_ENSURED
    if _TABLES_ENSURED:
        return

    def _ddl(cur):
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS qcm.rpm_npa_ledger (
                id          BIGSERIAL PRIMARY KEY,
                month       CHAR(7) NOT NULL,
                lender      TEXT NOT NULL,
                val         NUMERIC(14,2) NOT NULL DEFAULT 0,
                created_by  TEXT NOT NULL,
                created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            CREATE INDEX IF NOT EXISTS idx_rpm_npa_ledger_ml
              ON qcm.rpm_npa_ledger (month, lender, id);

            CREATE TABLE IF NOT EXISTS qcm.rpm_collection_allocations (
                id          BIGSERIAL PRIMARY KEY,
                loan_number TEXT NOT NULL,
                alloc_type  TEXT NOT NULL CHECK (alloc_type IN ('Self', 'Agency')),
                agency_name TEXT NOT NULL DEFAULT '',
                agent_name  TEXT NOT NULL DEFAULT '',
                valid_from  DATE NOT NULL,
                valid_to    DATE,
                batch_id    TEXT NOT NULL,
                uploaded_by TEXT NOT NULL,
                uploaded_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                note        TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_rpm_alloc_ln
              ON qcm.rpm_collection_allocations (loan_number, valid_from DESC);
            CREATE INDEX IF NOT EXISTS idx_rpm_alloc_batch
              ON qcm.rpm_collection_allocations (batch_id);

            CREATE TABLE IF NOT EXISTS qcm.rpm_alloc_upload_log (
                batch_id    TEXT PRIMARY KEY,
                filename    TEXT NOT NULL DEFAULT '',
                rows_total  INT NOT NULL DEFAULT 0,
                rows_applied INT NOT NULL DEFAULT 0,
                uploaded_by TEXT NOT NULL,
                uploaded_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                note        TEXT NOT NULL DEFAULT ''
            );
            """
        )

    run_write_tx(_ddl)
    _TABLES_ENSURED = True


def _defaults(d0: str | None, d1: str | None, asof: str | None, lender: str | None):
    td = today_ist()
    asof_d = _d(asof) if asof else td
    d1_d = _d(d1) if d1 else _month_end(asof_d)
    d0_d = _d(d0) if d0 else _month_start(asof_d)
    if d0_d > d1_d:
        d0_d, d1_d = d1_d, d0_d
    return d0_d, d1_d, asof_d, (lender or None)


# ---------------------------------------------------------------------------
# Shared SQL helper: extract exact completed payment events per loan from
# rapidmoney_loans_table + rapidmoney_loan_terms_table with as-of reconstruction.
#
# Verified properties of RapidMoney schema:
#   - native timestamp cols (due_date, last_repayment_date, closed_at, approved_at)
#     are naive IST.
#   - JSONB elem->>'completed_at' is UTC '...Z', converted via AT TIME ZONE 'Asia/Kolkata'.
#   - ~2,006 closed loans contain a duplicate webhook 'completed' element in
#     repayment_history, so cumulative sum at date D is ALWAYS capped by
#     LEAST(COALESCE(l.total_repaid, emi), hist_sum_as_of_D), ensuring 100%
#     reconciliation with rapidmoney_loans_table.total_repaid.
# ---------------------------------------------------------------------------

def _asof_cte(include_fresh_repeat: bool = False) -> str:
    fr_cte = (
        """
        prior_map AS (
            SELECT
                l2.loan_id,
                CASE WHEN ROW_NUMBER() OVER (
                    PARTITION BY l2.customer_id
                    ORDER BY COALESCE(l2.approved_at, l2.created_at), l2.loan_id
                ) = 1 THEN 'fresh' ELSE 'repeat' END AS client_type
            FROM rapidmoney_loans_table l2
            WHERE l2.status IN ('active', 'overdue', 'closed')
        ),"""
        if include_fresh_repeat
        else ""
    )
    fr_col = "pm.client_type," if include_fresh_repeat else "'all'::text AS client_type,"
    fr_join = "LEFT JOIN prior_map pm ON pm.loan_id = l.loan_id" if include_fresh_repeat else ""

    return f"""
    WITH {fr_cte}
    scoped AS (
        SELECT
            l.loan_id,
            l.loan_number,
            l.customer_id,
            l.lender_name,
            l.status,
            l.due_date::date AS due_date,
            COALESCE(lt.emi_amount, l.outstanding_amount, 0)::numeric AS emi,
            COALESCE(lt.principal_amount, 0)::numeric AS principal,
            COALESCE(l.total_repaid, 0)::numeric AS total_repaid,
            COALESCE(l.outstanding_amount, 0)::numeric AS cur_outstanding,
            COALESCE((l.charges->'overdue'->>'total_charges')::numeric, 0) AS ovd_charges,
            COALESCE(l.auto_debit_enabled, FALSE) AS auto_debit_enabled,
            COALESCE(l.mandate_active, FALSE) AS mandate_active,
            COALESCE(l.mandate_status, 'unknown') AS mandate_status,
            l.last_repayment_date::date AS last_rep_date,
            l.closed_at::date AS closed_date,
            l.repayment_history,
            {fr_col}
            COALESCE(ev.paid_asof, 0)::numeric AS paid_asof,
            COALESCE(ev.paid_yday, 0)::numeric AS paid_yday
        FROM rapidmoney_loans_table l
        LEFT JOIN rapidmoney_loan_terms_table lt ON lt.loan_id = l.loan_id
        {fr_join}
        LEFT JOIN LATERAL (
            SELECT
                CASE
                    WHEN COALESCE(l.total_repaid, 0) <= 0 THEN
                        CASE WHEN l.status = 'closed' AND COALESCE(l.closed_at::date, l.due_date::date) <= %(asof)s
                             THEN COALESCE(lt.emi_amount, 0) ELSE 0 END
                    WHEN jsonb_typeof(l.repayment_history) = 'array' AND EXISTS (
                        SELECT 1 FROM jsonb_array_elements(l.repayment_history) x WHERE x->>'status' = 'completed'
                    ) THEN
                        CASE
                            WHEN COALESCE(l.last_repayment_date::date, l.closed_at::date) <= %(asof)s THEN COALESCE(l.total_repaid, 0)
                            ELSE LEAST(
                                COALESCE(l.total_repaid, 0),
                                COALESCE((
                                    SELECT SUM(NULLIF(x->>'amount', '')::numeric)
                                    FROM jsonb_array_elements(l.repayment_history) x
                                    WHERE x->>'status' = 'completed'
                                      AND COALESCE(
                                            (NULLIF(x->>'completed_at', '')::timestamptz AT TIME ZONE 'Asia/Kolkata')::date,
                                            l.last_repayment_date::date,
                                            l.closed_at::date
                                          ) <= %(asof)s
                                ), 0)
                            )
                        END
                    ELSE
                        CASE WHEN COALESCE(l.last_repayment_date::date, l.closed_at::date) <= %(asof)s
                             THEN COALESCE(l.total_repaid, 0) ELSE 0 END
                END AS paid_asof,
                CASE
                    WHEN COALESCE(l.total_repaid, 0) <= 0 THEN
                        CASE WHEN l.status = 'closed' AND COALESCE(l.closed_at::date, l.due_date::date) <= %(yday)s
                             THEN COALESCE(lt.emi_amount, 0) ELSE 0 END
                    WHEN jsonb_typeof(l.repayment_history) = 'array' AND EXISTS (
                        SELECT 1 FROM jsonb_array_elements(l.repayment_history) x WHERE x->>'status' = 'completed'
                    ) THEN
                        CASE
                            WHEN COALESCE(l.last_repayment_date::date, l.closed_at::date) <= %(yday)s THEN COALESCE(l.total_repaid, 0)
                            ELSE LEAST(
                                COALESCE(l.total_repaid, 0),
                                COALESCE((
                                    SELECT SUM(NULLIF(x->>'amount', '')::numeric)
                                    FROM jsonb_array_elements(l.repayment_history) x
                                    WHERE x->>'status' = 'completed'
                                      AND COALESCE(
                                            (NULLIF(x->>'completed_at', '')::timestamptz AT TIME ZONE 'Asia/Kolkata')::date,
                                            l.last_repayment_date::date,
                                            l.closed_at::date
                                          ) <= %(yday)s
                                ), 0)
                            )
                        END
                    ELSE
                        CASE WHEN COALESCE(l.last_repayment_date::date, l.closed_at::date) <= %(yday)s
                             THEN COALESCE(l.total_repaid, 0) ELSE 0 END
                END AS paid_yday
        ) ev ON TRUE
        WHERE l.status IN {_DISB_SQL}
          AND l.due_date IS NOT NULL
          AND {_LENDER_SQL}
          AND l.due_date::date BETWEEN %(d0)s AND %(d1)s
    ),
    enriched AS (
        SELECT
            s.*,
            LEAST(s.paid_asof, s.emi) AS emi_paid,
            CASE
                WHEN s.status = 'closed' AND COALESCE(s.last_rep_date, s.closed_date, s.due_date) <= %(asof)s THEN 0::numeric
                WHEN s.paid_asof >= s.emi - 1 THEN 0::numeric
                ELSE GREATEST(0::numeric, s.emi - s.paid_asof)
            END AS emi_unpaid,
            CASE
                WHEN s.status = 'closed' AND COALESCE(s.last_rep_date, s.closed_date, s.due_date) <= %(asof)s THEN TRUE
                WHEN s.paid_asof >= s.emi - 1 THEN TRUE
                ELSE FALSE
            END AS is_full,
            LEAST(s.paid_yday, s.emi) AS emi_paid_yday,
            CASE
                WHEN s.status = 'closed' AND COALESCE(s.last_rep_date, s.closed_date, s.due_date) <= %(yday)s THEN 0::numeric
                WHEN s.paid_yday >= s.emi - 1 THEN 0::numeric
                ELSE GREATEST(0::numeric, s.emi - s.paid_yday)
            END AS emi_unpaid_yday
        FROM scoped s
    )
    """


def _agg_cols(prefix: str = "") -> str:
    return f"""
        COUNT(*) AS count,
        COALESCE(SUM(emi), 0) AS amt,
        COUNT(*) FILTER (WHERE is_full) AS full_paid,
        COALESCE(SUM(emi_paid), 0) AS paid_amt,
        COALESCE(SUM(paid_asof), 0) AS cash_collected,
        COUNT(*) FILTER (WHERE NOT is_full AND paid_asof > 0) AS partial,
        COALESCE(SUM(emi_paid) FILTER (WHERE NOT is_full AND paid_asof > 0), 0) AS partial_amt,
        COUNT(*) FILTER (WHERE emi_unpaid > 0) AS recv_count,
        COALESCE(SUM(emi_unpaid), 0) AS recv_amt,
        COALESCE(SUM(cur_outstanding), 0) AS outstanding_amt,
        COALESCE(SUM(ovd_charges), 0) AS charges_total
    """


def _fmt_bucket(r: dict | None) -> dict:
    r = r or {}
    amt = _f(r.get("amt"))
    paid = _f(r.get("paid_amt"))
    recv = _f(r.get("recv_amt"))
    unpaid_pct = round(100.0 * recv / amt, 2) if amt else None
    paid_pct = round(100.0 * paid / amt, 2) if amt else None
    return {
        "key": r.get("key"),
        "count": _i(r.get("count")),
        "amt": round(amt, 2),
        "full_paid": _i(r.get("full_paid")),
        "paid_amt": round(paid, 2),
        "paid_pct": paid_pct,
        "cash_collected": round(_f(r.get("cash_collected")), 2),
        "partial": _i(r.get("partial")),
        "partial_amt": round(_f(r.get("partial_amt")), 2),
        "recv_count": _i(r.get("recv_count")),
        "recv_amt": round(recv, 2),
        "unpaid_pct": unpaid_pct,
        "outstanding_amt": round(_f(r.get("outstanding_amt")), 2),
        "charges_total": round(_f(r.get("charges_total")), 2),
    }


# ===========================================================================
# PAGE 1 — COLLECTIONS MIS
# ===========================================================================

def mis_meta() -> dict:
    td = today_ist()
    row = rpm_one(
        f"""
        SELECT
            MIN(due_date)::date AS min_due,
            MAX(due_date)::date AS max_due,
            COUNT(*) AS total_disbursed
        FROM rapidmoney_loans_table
        WHERE status IN {_DISB_SQL} AND due_date IS NOT NULL
        """,
        {},
    ) or {}
    lenders = [
        r["lender_name"]
        for r in rpm_query(
            f"SELECT DISTINCT lender_name FROM rapidmoney_loans_table WHERE status IN {_DISB_SQL} AND lender_name IS NOT NULL ORDER BY 1",
            {},
        )
    ]
    return {
        "today_ist": td.isoformat(),
        "min_due": str(row.get("min_due") or "2025-12-08"),
        "max_due": str(row.get("max_due") or td.isoformat()),
        "default_from": _month_start(td).isoformat(),
        "default_to": _month_end(td).isoformat(),
        "lenders": lenders,
        "total_disbursed": _i(row.get("total_disbursed")),
    }


def mis_overview(d0: str | None = None, d1: str | None = None, asof: str | None = None, lender: str | None = None) -> dict:
    d0_d, d1_d, asof_d, lend = _defaults(d0, d1, asof, lender)
    eff_end = min(d1_d, asof_d)
    yday = asof_d - dt.timedelta(days=1)

    if d0_d <= eff_end:
        sql = _asof_cte(include_fresh_repeat=True) + f"""
        SELECT
            lender_name,
            client_type,
            {_agg_cols()}
        FROM enriched
        GROUP BY 1, 2
        """
        raw = rpm_query(sql, {"d0": d0_d, "d1": eff_end, "asof": asof_d, "yday": yday, "lender": lend})
        top_days = rpm_query(
            _asof_cte(include_fresh_repeat=False) + """
            SELECT
                due_date::text AS key,
                COUNT(*) AS count,
                COALESCE(SUM(emi), 0) AS amt,
                COALESCE(SUM(emi_paid), 0) AS paid_amt,
                COUNT(*) FILTER (WHERE emi_unpaid > 0) AS recv_count,
                COALESCE(SUM(emi_unpaid), 0) AS recv_amt
            FROM enriched
            GROUP BY due_date
            HAVING COALESCE(SUM(emi_unpaid), 0) > 0
            ORDER BY recv_amt DESC
            LIMIT 5
            """,
            {"d0": d0_d, "d1": eff_end, "asof": asof_d, "yday": yday, "lender": lend},
        )
    else:
        raw, top_days = [], []

    def _sum_rows(rows):
        acc = {
            "count": 0, "amt": 0.0, "full_paid": 0, "paid_amt": 0.0,
            "cash_collected": 0.0, "partial": 0, "partial_amt": 0.0,
            "recv_count": 0, "recv_amt": 0.0, "outstanding_amt": 0.0, "charges_total": 0.0,
        }
        for r in rows:
            for k in acc:
                acc[k] += float(r.get(k) or 0) if k in ("amt", "paid_amt", "cash_collected", "partial_amt", "recv_amt", "outstanding_amt", "charges_total") else int(r.get(k) or 0)
        return _fmt_bucket(acc)

    summary = _sum_rows(raw)
    fresh = _sum_rows([r for r in raw if r["client_type"] == "fresh"])
    repeat = _sum_rows([r for r in raw if r["client_type"] == "repeat"])

    by_lender = []
    lenders_seen = sorted({r["lender_name"] for r in raw if r.get("lender_name")}, key=lambda x: -sum(_f(r["amt"]) for r in raw if r["lender_name"] == x))
    for ln in lenders_seen:
        lrows = [r for r in raw if r["lender_name"] == ln]
        item = _sum_rows(lrows)
        item["lender"] = ln
        item["fresh"] = _sum_rows([r for r in lrows if r["client_type"] == "fresh"])
        item["repeat"] = _sum_rows([r for r in lrows if r["client_type"] == "repeat"])
        by_lender.append(item)

    # Upcoming dues remaining in month / selected window after asof
    up_start = asof_d + dt.timedelta(days=1)
    up_end = max(d1_d, _month_end(asof_d)) if d1_d >= _month_start(asof_d) else d1_d
    has_up = up_start <= up_end
    up_data = {"has_upcoming": has_up, "from": up_start.isoformat(), "to": up_end.isoformat(), "count": 0, "amt": 0.0, "collected_early": 0.0, "to_collect": 0.0, "fresh_amt": 0.0, "repeat_amt": 0.0}
    if has_up:
        urows = rpm_query(
            _asof_cte(include_fresh_repeat=True) + """
            SELECT
                client_type,
                COUNT(*) AS count,
                COALESCE(SUM(emi), 0) AS amt,
                COALESCE(SUM(emi_paid), 0) AS paid_amt,
                COALESCE(SUM(emi_unpaid), 0) AS to_collect
            FROM enriched
            GROUP BY 1
            """,
            {"d0": up_start, "d1": up_end, "asof": asof_d, "yday": yday, "lender": lend},
        )
        for ur in urows:
            up_data["count"] += _i(ur["count"])
            up_data["amt"] += _f(ur["amt"])
            up_data["collected_early"] += _f(ur["paid_amt"])
            up_data["to_collect"] += _f(ur["to_collect"])
            if ur["client_type"] == "fresh":
                up_data["fresh_amt"] += _f(ur["amt"])
            else:
                up_data["repeat_amt"] += _f(ur["amt"])
        for k in ("amt", "collected_early", "to_collect", "fresh_amt", "repeat_amt"):
            up_data[k] = round(up_data[k], 2)

    return {
        "from": d0_d.isoformat(),
        "to": eff_end.isoformat(),
        "requested_to": d1_d.isoformat(),
        "asof": asof_d.isoformat(),
        "lender": lend,
        "summary": summary,
        "fresh": fresh,
        "repeat": repeat,
        "upcoming": up_data,
        "by_lender": by_lender,
        "top_unpaid_days": [
            {
                "date": r["key"],
                "count": _i(r["count"]),
                "amt": round(_f(r["amt"]), 2),
                "paid_amt": round(_f(r["paid_amt"]), 2),
                "recv_count": _i(r["recv_count"]),
                "recv_amt": round(_f(r["recv_amt"]), 2),
                "unpaid_pct": _pct(r["recv_amt"], r["amt"]),
            }
            for r in top_days
        ],
    }


def mis_dues(kind: str = "month", d0: str | None = None, d1: str | None = None, asof: str | None = None, lender: str | None = None) -> dict:
    d0_d, d1_d, asof_d, lend = _defaults(d0, d1, asof, lender)
    eff_end = min(d1_d, asof_d)
    yday = asof_d - dt.timedelta(days=1)
    if d0_d > eff_end:
        return {"kind": kind, "asof": asof_d.isoformat(), "rows": [], "total": _fmt_bucket({})}

    key_expr = "to_char(due_date, 'YYYY-MM')" if kind == "month" else "due_date::text"
    include_fr = (kind == "month")
    sql = _asof_cte(include_fresh_repeat=include_fr) + f"""
    SELECT
        {key_expr} AS key,
        {"lender_name, client_type," if kind == "month" else ""}
        COUNT(*) AS count,
        COALESCE(SUM(emi), 0) AS amt,
        COUNT(*) FILTER (WHERE is_full) AS full_paid,
        COALESCE(SUM(emi_paid), 0) AS paid_amt,
        COALESCE(SUM(paid_asof), 0) AS cash_collected,
        COUNT(*) FILTER (WHERE NOT is_full AND paid_asof > 0) AS partial,
        COALESCE(SUM(emi_paid) FILTER (WHERE NOT is_full AND paid_asof > 0), 0) AS partial_amt,
        COUNT(*) FILTER (WHERE emi_unpaid > 0) AS recv_count,
        COALESCE(SUM(emi_unpaid), 0) AS recv_amt,
        -- Same-dues comparison vs yesterday (restricted to due_date <= yday)
        COALESCE(SUM(emi) FILTER (WHERE due_date <= %(yday)s), 0) AS yday_amt,
        COALESCE(SUM(emi_unpaid_yday) FILTER (WHERE due_date <= %(yday)s), 0) AS yday_recv_amt,
        COALESCE(SUM(emi_unpaid) FILTER (WHERE due_date <= %(yday)s), 0) AS today_same_recv_amt
    FROM enriched
    GROUP BY 1 {", 2, 3" if kind == "month" else ""}
    ORDER BY 1 {", 2, 3" if kind == "month" else ""}
    """
    raw = rpm_query(sql, {"d0": d0_d, "d1": eff_end, "asof": asof_d, "yday": yday, "lender": lend})

    def _agg_with_yday(items):
        base = {
            "count": 0, "amt": 0.0, "full_paid": 0, "paid_amt": 0.0,
            "cash_collected": 0.0, "partial": 0, "partial_amt": 0.0,
            "recv_count": 0, "recv_amt": 0.0,
            "yday_amt": 0.0, "yday_recv_amt": 0.0, "today_same_recv_amt": 0.0,
        }
        for r in items:
            for k in base:
                base[k] += float(r.get(k) or 0) if k not in ("count", "full_paid", "partial", "recv_count") else int(r.get(k) or 0)
        out = _fmt_bucket(base)
        ya, yr, tr = base["yday_amt"], base["yday_recv_amt"], base["today_same_recv_amt"]
        if ya > 0:
            y_pct = 100.0 * yr / ya
            t_same_pct = 100.0 * tr / ya
            out["yday_unpaid_pct"] = round(y_pct, 2)
            out["change_pp"] = round(t_same_pct - y_pct, 2)
            out["recovered_since_yday"] = round(yr - tr, 2)
        else:
            out["yday_unpaid_pct"] = None
            out["change_pp"] = None
            out["recovered_since_yday"] = None
        return out

    if kind == "day":
        rows = []
        for r in raw:
            b = _agg_with_yday([r])
            b["key"] = r["key"]
            rows.append(b)
        tot = _agg_with_yday(raw)
        tot["key"] = "Total"
        return {"kind": "day", "from": d0_d.isoformat(), "to": eff_end.isoformat(), "asof": asof_d.isoformat(), "rows": rows, "total": tot}

    # Month-wise: assemble month rows + nested lender + fresh/repeat children
    months = sorted({r["key"] for r in raw})
    rows = []
    for m in months:
        m_items = [r for r in raw if r["key"] == m]
        mrow = _agg_with_yday(m_items)
        mrow["key"] = m
        children = []
        for ln in sorted({r["lender_name"] for r in m_items if r.get("lender_name")}, key=lambda x: -sum(_f(r["amt"]) for r in m_items if r["lender_name"] == x)):
            l_items = [r for r in m_items if r["lender_name"] == ln]
            lrow = _agg_with_yday(l_items)
            lrow["key"] = ln
            lrow["lender"] = ln
            clients = []
            for ct in ("fresh", "repeat"):
                c_items = [r for r in l_items if r["client_type"] == ct]
                if c_items:
                    crow = _agg_with_yday(c_items)
                    crow["key"] = ct
                    crow["label"] = "Fresh clients" if ct == "fresh" else "Repeat clients"
                    clients.append(crow)
            lrow["clients"] = clients
            children.append(lrow)
        mrow["lenders"] = children
        rows.append(mrow)

    tot = _agg_with_yday(raw)
    tot["key"] = "Total"
    return {"kind": "month", "from": d0_d.isoformat(), "to": eff_end.isoformat(), "asof": asof_d.isoformat(), "rows": rows, "total": tot}


def mis_same_day(asof: str | None = None, compare_month: str | None = None, lender: str | None = None) -> dict:
    """Day-on-day (this month vs compared month at same day) & Month-on-month."""
    _, _, asof_d, lend = _defaults(None, None, asof, lender)
    cur_ms = _month_start(asof_d)
    day_num = asof_d.day
    def_pm = _month_start(_add_months(cur_ms, -1))
    if compare_month:
        try:
            cand = dt.date.fromisoformat(f"{compare_month[:7]}-01")
            pm_ms = cand if cand < cur_ms else def_pm
        except ValueError:
            pm_ms = def_pm
    else:
        pm_ms = def_pm
    pm_end = _month_end(pm_ms)
    pm_asof = pm_ms.replace(day=min(day_num, pm_end.day))

    def _month_days(ms: dt.date, snap: dt.date):
        sql = _asof_cte(False) + """
        SELECT
            due_date::text AS key,
            COUNT(*) AS count,
            COALESCE(SUM(emi), 0) AS amt,
            COALESCE(SUM(emi_paid), 0) AS paid_amt,
            COALESCE(SUM(emi_unpaid), 0) AS recv_amt
        FROM enriched
        GROUP BY due_date
        ORDER BY due_date
        """
        rows = rpm_query(sql, {"d0": ms, "d1": snap, "asof": snap, "yday": snap - dt.timedelta(days=1), "lender": lend})
        return {r["key"]: r for r in rows}

    cur_map = _month_days(cur_ms, asof_d)
    prev_map = _month_days(pm_ms, pm_asof)

    dod_rows = []
    t_cur = {"count": 0, "amt": 0.0, "paid_amt": 0.0, "recv_amt": 0.0}
    t_prev = {"count": 0, "amt": 0.0, "paid_amt": 0.0, "recv_amt": 0.0}
    for d in range(1, day_num + 1):
        kc = cur_ms.replace(day=d).isoformat()
        kp = pm_ms.replace(day=d).isoformat() if d <= pm_end.day else None
        cr = cur_map.get(kc, {})
        pr = prev_map.get(kp, {}) if kp else None

        def _fmt_d(r):
            if r is None:
                return None
            a = _f(r.get("amt"))
            p = _f(r.get("paid_amt"))
            u = _f(r.get("recv_amt"))
            return {"count": _i(r.get("count")), "amt": round(a, 2), "paid_amt": round(p, 2), "recv_amt": round(u, 2), "unpaid_pct": _pct(u, a)}

        cf, pf = _fmt_d(cr), _fmt_d(pr)
        for k in t_cur:
            t_cur[k] += (cf[k] if k != "count" else cf[k]) if cf else 0
            if pf:
                t_prev[k] += pf[k]
        d_pp = round(cf["unpaid_pct"] - pf["unpaid_pct"], 2) if (pf and cf["unpaid_pct"] is not None and pf["unpaid_pct"] is not None) else None
        dod_rows.append({"day": d, "cur_date": kc, "prev_date": kp, "cur": cf, "prev": pf, "change_pp": d_pp})

    t_cur["unpaid_pct"] = _pct(t_cur["recv_amt"], t_cur["amt"])
    t_prev["unpaid_pct"] = _pct(t_prev["recv_amt"], t_prev["amt"])
    for x in (t_cur, t_prev):
        for k in ("amt", "paid_amt", "recv_amt"):
            x[k] = round(x[k], 2)
    tot_diff = round(t_cur["unpaid_pct"] - t_prev["unpaid_pct"], 2) if (t_cur["unpaid_pct"] is not None and t_prev["unpaid_pct"] is not None) else None

    # Month on month: every month in rapidmoney history measured at day `day_num` of that month
    months_raw = rpm_query(
        f"""
        SELECT DISTINCT to_char(due_date, 'YYYY-MM') AS m
        FROM rapidmoney_loans_table
        WHERE status IN {_DISB_SQL} AND due_date IS NOT NULL
          AND due_date::date <= %(asof)s
        ORDER BY 1
        """,
        {"asof": asof_d},
    )
    avail_months = [r["m"] for r in months_raw]

    # Single query across all months <= cur_ms measuring each loan at `min(day_num, end_of_due_month)`!
    mom_sql = """
    WITH base AS (
        SELECT
            to_char(l.due_date, 'YYYY-MM') AS m,
            l.due_date::date AS due_date,
            (DATE_TRUNC('month', l.due_date)::date + LEAST(
                %(day_num)s - 1,
                EXTRACT(DAY FROM (DATE_TRUNC('month', l.due_date) + INTERVAL '1 month - 1 day'))::int - 1
            ))::date AS snap_d,
            l.status,
            l.last_repayment_date::date AS last_rep_date,
            l.closed_at::date AS closed_date,
            COALESCE(lt.emi_amount, l.outstanding_amount, 0)::numeric AS emi,
            COALESCE(l.total_repaid, 0)::numeric AS total_repaid,
            l.repayment_history
        FROM rapidmoney_loans_table l
        LEFT JOIN rapidmoney_loan_terms_table lt ON lt.loan_id = l.loan_id
        WHERE l.status IN ('active', 'overdue', 'closed')
          AND l.due_date IS NOT NULL
          AND (%(lender)s IS NULL OR l.lender_name = %(lender)s)
          AND l.due_date::date <= %(asof)s
    ),
    scoped AS (
        SELECT
            b.*,
            CASE
                WHEN b.due_date > LEAST(b.snap_d, %(asof)s) THEN 0::numeric
                ELSE b.emi
            END AS due_emi,
            CASE
                WHEN b.due_date > LEAST(b.snap_d, %(asof)s) THEN 0::numeric
                WHEN b.total_repaid <= 0 THEN
                    CASE WHEN b.status = 'closed' AND COALESCE(b.closed_date, b.due_date) <= LEAST(b.snap_d, %(asof)s) THEN b.emi ELSE 0 END
                WHEN COALESCE(b.last_rep_date, b.closed_date) <= LEAST(b.snap_d, %(asof)s) THEN LEAST(b.total_repaid, b.emi)
                WHEN jsonb_typeof(b.repayment_history) = 'array' THEN
                    LEAST(
                        b.emi,
                        b.total_repaid,
                        COALESCE((
                            SELECT SUM(NULLIF(x->>'amount', '')::numeric)
                            FROM jsonb_array_elements(b.repayment_history) x
                            WHERE x->>'status' = 'completed'
                              AND COALESCE(
                                    (NULLIF(x->>'completed_at', '')::timestamptz AT TIME ZONE 'Asia/Kolkata')::date,
                                    b.last_rep_date,
                                    b.closed_date
                                  ) <= LEAST(b.snap_d, %(asof)s)
                        ), 0)
                    )
                ELSE 0::numeric
            END AS paid_snap
        FROM base b
        WHERE b.due_date <= LEAST(b.snap_d, %(asof)s)
    )
    SELECT
        m AS month,
        MIN(snap_d)::text AS measured_asof,
        COUNT(*) AS count,
        COALESCE(SUM(due_emi), 0) AS amt,
        COALESCE(SUM(paid_snap), 0) AS paid_amt,
        COALESCE(SUM(GREATEST(0, due_emi - paid_snap)), 0) AS recv_amt
    FROM scoped
    GROUP BY m
    ORDER BY m
    """
    mom_raw = rpm_query(mom_sql, {"day_num": day_num, "asof": asof_d, "lender": lend})
    mom_rows = []
    for r in mom_raw:
        amt = _f(r["amt"])
        recv = _f(r["recv_amt"])
        paid = _f(r["paid_amt"])
        mom_rows.append({
            "month": r["month"],
            "measured_asof": min(r["measured_asof"], asof_d.isoformat()),
            "count": _i(r["count"]),
            "amt": round(amt, 2),
            "paid_amt": round(paid, 2),
            "recv_amt": round(recv, 2),
            "unpaid_pct": _pct(recv, amt),
            "paid_pct": _pct(paid, amt),
        })

    return {
        "asof": asof_d.isoformat(),
        "cur_month": cur_ms.strftime("%Y-%m"),
        "compare_month": pm_ms.strftime("%Y-%m"),
        "compare_asof": pm_asof.isoformat(),
        "day_num": day_num,
        "available_months": [m for m in avail_months if m < cur_ms.strftime("%Y-%m")],
        "day_on_day": {"rows": dod_rows, "cur_total": t_cur, "prev_total": t_prev, "change_pp": tot_diff},
        "month_on_month": mom_rows,
    }


def mis_recovery_progress(mode: str = "month", d0: str | None = None, d1: str | None = None, asof: str | None = None, lender: str | None = None) -> dict:
    """Cohort recovery matrix (% unpaid at each month-end / date snapshot)."""
    d0_d, d1_d, asof_d, lend = _defaults(d0, d1, asof, lender)
    eff_end = min(d1_d, asof_d)
    if d0_d > eff_end:
        return {"mode": mode, "asof": asof_d.isoformat(), "keys": [], "snapshots": [], "cells": []}

    if mode == "day":
        # Limit daily matrix to at most 31 columns so it renders crisply & executes in < 0.3s
        eff_start = max(d0_d, eff_end - dt.timedelta(days=30))
        keys = [(eff_start + dt.timedelta(days=i)).isoformat() for i in range((eff_end - eff_start).days + 1)]
        snaps = keys[:]
        due_expr = "l.due_date::date::text"
    else:
        eff_start = _month_start(d0_d)
        cur = eff_start
        keys = []
        snaps = []
        while cur <= eff_end:
            keys.append(cur.strftime("%Y-%m"))
            snaps.append(min(_month_end(cur), asof_d).isoformat())
            cur = _add_months(cur, 1)
        due_expr = "to_char(l.due_date, 'YYYY-MM')"

    # Fetch per-loan minimal settlement dates in Python or SQL aggregate cleanly:
    # ~14k-146k loans -> returning aggregated (cohort, first_pay_bucket) OR computing snapshot matrix
    # directly via one clean SQL query that emits (due_key, paid_date, paid_amt, emi).
    sql = f"""
    WITH loans AS (
        SELECT
            {due_expr} AS due_key,
            l.due_date::date AS due_date,
            l.status,
            l.last_repayment_date::date AS last_rep_date,
            l.closed_at::date AS closed_date,
            COALESCE(lt.emi_amount, l.outstanding_amount, 0)::numeric AS emi,
            COALESCE(l.total_repaid, 0)::numeric AS total_repaid,
            CASE
                WHEN l.status = 'closed' THEN COALESCE(l.last_repayment_date::date, l.closed_at::date, l.due_date::date)
                ELSE l.last_repayment_date::date
            END AS eff_paid_date
        FROM rapidmoney_loans_table l
        LEFT JOIN rapidmoney_loan_terms_table lt ON lt.loan_id = l.loan_id
        WHERE l.status IN {_DISB_SQL}
          AND l.due_date IS NOT NULL
          AND (%(lender)s IS NULL OR l.lender_name = %(lender)s)
          AND l.due_date::date BETWEEN %(d0)s AND %(d1)s
    )
    SELECT
        due_key,
        CASE
            WHEN eff_paid_date IS NULL THEN NULL
            WHEN %(mode)s = 'month' THEN to_char(eff_paid_date, 'YYYY-MM')
            ELSE eff_paid_date::text
        END AS paid_bucket,
        COALESCE(SUM(emi), 0) AS emi_sum,
        COALESCE(SUM(
            CASE
                WHEN eff_paid_date IS NULL THEN 0
                WHEN status = 'closed' THEN emi
                ELSE LEAST(total_repaid, emi)
            END
        ), 0) AS paid_emi_sum,
        COUNT(*) AS loan_cnt
    FROM loans
    GROUP BY 1, 2
    ORDER BY 1, 2
    """
    agg = rpm_query(sql, {"d0": eff_start, "d1": eff_end, "lender": lend, "mode": mode})

    cohort_total = {k: 0.0 for k in keys}
    cohort_loans = {k: 0 for k in keys}
    paid_by = {k: {} for k in keys}
    for r in agg:
        dk = r["due_key"]
        if dk not in cohort_total:
            continue
        cohort_total[dk] += _f(r["emi_sum"])
        cohort_loans[dk] += _i(r["loan_cnt"])
        pb = r["paid_bucket"]
        if pb:
            paid_by[dk][pb] = paid_by[dk].get(pb, 0.0) + _f(r["paid_emi_sum"])

    cells = []
    for i, dk in enumerate(keys):
        tot = cohort_total[dk]
        row = []
        # Pre-cohort early collections count as already collected at M+0 / D+0
        cum_paid = sum(amt for pb, amt in paid_by[dk].items() if pb <= dk)
        for j, sk in enumerate(keys):
            if j < i:
                row.append(None)
                continue
            if j > i:
                cum_paid += paid_by[dk].get(sk, 0.0)
            if tot <= 0:
                row.append(None)
            else:
                unpaid = max(0.0, tot - cum_paid)
                row.append(round(100.0 * unpaid / tot, 2))
        cells.append(row)

    return {
        "mode": mode,
        "from": eff_start.isoformat(),
        "to": eff_end.isoformat(),
        "asof": asof_d.isoformat(),
        "keys": keys,
        "snapshots": snaps,
        "cohort_amt": [round(cohort_total[k], 2) for k in keys],
        "cohort_count": [cohort_loans[k] for k in keys],
        "cells": cells,
    }


def mis_overdue_dpd(d0: str | None = None, d1: str | None = None, asof: str | None = None, lender: str | None = None) -> dict:
    d0_d, d1_d, asof_d, lend = _defaults(d0, d1, asof, lender)
    eff_end = min(d1_d, asof_d)

    def _run_dpd(start_d: dt.date, end_d: dt.date):
        if start_d > end_d:
            return []
        sql = _asof_cte(False) + """
        SELECT
            CASE
                WHEN (%(asof)s - due_date) <= 0 THEN '0 DPD (Due on as-of date)'
                WHEN (%(asof)s - due_date) BETWEEN 1 AND 7 THEN '1–7 days'
                WHEN (%(asof)s - due_date) BETWEEN 8 AND 15 THEN '8–15 days'
                WHEN (%(asof)s - due_date) BETWEEN 16 AND 30 THEN '16–30 days'
                WHEN (%(asof)s - due_date) BETWEEN 31 AND 60 THEN '31–60 days'
                WHEN (%(asof)s - due_date) BETWEEN 61 AND 74 THEN '61–74 days'
                WHEN (%(asof)s - due_date) BETWEEN 75 AND 90 THEN '75–90 days'
                ELSE '91+ days'
            END AS bucket,
            MIN(%(asof)s - due_date) AS min_dpd,
            COUNT(*) AS recv_count,
            COALESCE(SUM(emi_unpaid), 0) AS recv_amt,
            COALESCE(SUM(cur_outstanding), 0) AS outstanding_amt,
            COALESCE(SUM(ovd_charges), 0) AS charges_amt
        FROM enriched
        WHERE emi_unpaid > 0
        GROUP BY 1
        ORDER BY 2
        """
        return rpm_query(sql, {"d0": start_d, "d1": end_d, "asof": asof_d, "yday": asof_d - dt.timedelta(days=1), "lender": lend})

    win_raw = _run_dpd(d0_d, eff_end)
    all_raw = _run_dpd(dt.date(2025, 1, 1), asof_d)

    ORDER = [
        "0 DPD (Due on as-of date)",
        "1–7 days", "8–15 days", "16–30 days", "31–60 days",
        "61–74 days", "75–90 days", "91+ days",
    ]

    def _shape(raw):
        by_b = {r["bucket"]: r for r in raw}
        tot_amt = sum(_f(r["recv_amt"]) for r in raw)
        tot_cnt = sum(_i(r["recv_count"]) for r in raw)
        tot_out = sum(_f(r["outstanding_amt"]) for r in raw)
        tot_chg = sum(_f(r["charges_amt"]) for r in raw)
        rows = []
        npa_amt = 0.0
        npa_cnt = 0
        for b in ORDER:
            r = by_b.get(b, {})
            ra = round(_f(r.get("recv_amt")), 2)
            rc = _i(r.get("recv_count"))
            oa = round(_f(r.get("outstanding_amt")), 2)
            ca = round(_f(r.get("charges_amt")), 2)
            if b in ("75–90 days", "91+ days"):
                npa_amt += ra
                npa_cnt += rc
            rows.append({
                "bucket": b,
                "recv_count": rc,
                "recv_amt": ra,
                "outstanding_amt": oa,
                "charges_amt": ca,
                "share_pct": _pct(ra, tot_amt),
            })
        return {
            "rows": rows,
            "total": {"recv_count": tot_cnt, "recv_amt": round(tot_amt, 2), "outstanding_amt": round(tot_out, 2), "charges_amt": round(tot_chg, 2)},
            "npa_75_plus": {"recv_count": npa_cnt, "recv_amt": round(npa_amt, 2), "share_pct": _pct(npa_amt, tot_amt)},
        }

    return {
        "from": d0_d.isoformat(),
        "to": eff_end.isoformat(),
        "asof": asof_d.isoformat(),
        "lender": lend,
        "window": _shape(win_raw),
        "portfolio": _shape(all_raw),
    }


def mis_payments_and_mandates(kind: str = "month", d0: str | None = None, d1: str | None = None, asof: str | None = None, lender: str | None = None) -> dict:
    d0_d, d1_d, asof_d, lend = _defaults(d0, d1, asof, lender)
    eff_end = min(d1_d, asof_d)
    if d0_d > eff_end:
        return {"kind": kind, "rows": [], "timing_keys": [], "mode_keys": [], "mandate_statuses": []}

    key_expr = "to_char(due_date, 'YYYY-MM')" if kind == "month" else "due_date::text"
    sql = f"""
    WITH loans AS (
        SELECT
            {key_expr} AS key,
            l.loan_id,
            l.due_date::date AS due_date,
            l.status,
            l.last_repayment_date::date AS last_rep_date,
            l.closed_at::date AS closed_date,
            COALESCE(lt.emi_amount, l.outstanding_amount, 0)::numeric AS emi,
            COALESCE(l.total_repaid, 0)::numeric AS total_repaid,
            COALESCE(l.auto_debit_enabled, FALSE) AS auto_debit_enabled,
            COALESCE(l.mandate_active, FALSE) AS mandate_active,
            COALESCE(l.mandate_status, 'unknown') AS mandate_status,
            l.repayment_history
        FROM rapidmoney_loans_table l
        LEFT JOIN rapidmoney_loan_terms_table lt ON lt.loan_id = l.loan_id
        WHERE l.status IN {_DISB_SQL}
          AND l.due_date IS NOT NULL
          AND (%(lender)s IS NULL OR l.lender_name = %(lender)s)
          AND l.due_date::date BETWEEN %(d0)s AND %(d1)s
    ),
    pay_meta AS (
        SELECT
            lo.*,
            CASE
                WHEN lo.status = 'closed' AND lo.total_repaid <= 0 AND COALESCE(lo.closed_date, lo.due_date) <= %(asof)s
                    THEN lo.emi
                WHEN COALESCE(lo.last_rep_date, lo.closed_date) <= %(asof)s THEN lo.total_repaid
                WHEN jsonb_typeof(lo.repayment_history) = 'array' THEN
                    LEAST(
                        lo.total_repaid,
                        COALESCE((
                            SELECT SUM(NULLIF(x->>'amount', '')::numeric)
                            FROM jsonb_array_elements(lo.repayment_history) x
                            WHERE x->>'status' = 'completed'
                              AND COALESCE((NULLIF(x->>'completed_at', '')::timestamptz AT TIME ZONE 'Asia/Kolkata')::date, lo.last_rep_date, lo.closed_date) <= %(asof)s
                        ), 0)
                    )
                ELSE 0::numeric
            END AS cash_asof,
            COALESCE(ev.pay_date, lo.last_rep_date, lo.closed_date) AS eff_pay_date,
            COALESCE(ev.pm, 'unknown') AS raw_pm,
            COALESCE(ev.rt, CASE WHEN lo.status = 'closed' THEN 'full_payment' ELSE 'none' END) AS rep_type,
            COALESCE(ev.completed_attempts, 0) AS completed_attempts,
            COALESCE(ev.initiated_attempts, 0) AS initiated_attempts,
            COALESCE(ev.failed_attempts, 0) AS failed_attempts
        FROM loans lo
        LEFT JOIN LATERAL (
            SELECT
                MAX((NULLIF(x->>'completed_at', '')::timestamptz AT TIME ZONE 'Asia/Kolkata')::date) FILTER (WHERE x->>'status' = 'completed') AS pay_date,
                MAX(x->>'payment_method') FILTER (WHERE x->>'status' = 'completed' AND x->>'payment_method' IS NOT NULL) AS pm,
                MAX(x->>'repayment_type') FILTER (WHERE x->>'status' = 'completed') AS rt,
                COUNT(*) FILTER (WHERE x->>'status' = 'completed') AS completed_attempts,
                COUNT(*) FILTER (WHERE x->>'status' IN ('initiated', 'pending')) AS initiated_attempts,
                COUNT(*) FILTER (WHERE x->>'status' = 'failed') AS failed_attempts
            FROM jsonb_array_elements(CASE WHEN jsonb_typeof(lo.repayment_history) = 'array' THEN lo.repayment_history ELSE '[]'::jsonb END) x
        ) ev ON TRUE
    ),
    tagged AS (
        SELECT
            pm.*,
            LEAST(pm.cash_asof, pm.emi) AS emi_paid,
            CASE
                WHEN pm.cash_asof <= 0 AND pm.status = 'closed' THEN 'Closed without payment record'
                WHEN pm.cash_asof <= 0 THEN 'Unpaid'
                WHEN pm.eff_pay_date IS NULL THEN 'Closed without payment record'
                WHEN (pm.eff_pay_date - pm.due_date) < 0 THEN 'Before due date'
                WHEN (pm.eff_pay_date - pm.due_date) = 0 THEN 'On due date'
                WHEN (pm.eff_pay_date - pm.due_date) BETWEEN 1 AND 7 THEN '1–7 days late'
                WHEN (pm.eff_pay_date - pm.due_date) BETWEEN 8 AND 15 THEN '8–15 days late'
                WHEN (pm.eff_pay_date - pm.due_date) BETWEEN 16 AND 30 THEN '16–30 days late'
                WHEN (pm.eff_pay_date - pm.due_date) BETWEEN 31 AND 60 THEN '31–60 days late'
                WHEN (pm.eff_pay_date - pm.due_date) BETWEEN 61 AND 90 THEN '61–90 days late'
                ELSE '91+ days late'
            END AS timing_bucket,
            CASE
                WHEN pm.cash_asof <= 0 AND pm.status = 'closed' THEN 'Closed without payment record'
                WHEN LOWER(pm.raw_pm) = 'upi' THEN 'UPI'
                WHEN LOWER(pm.raw_pm) = 'debit_card' THEN 'Debit card'
                WHEN LOWER(pm.raw_pm) = 'net_banking' THEN 'Net banking'
                ELSE 'Direct / Mandate / Other'
            END AS pay_mode
        FROM pay_meta pm
    )
    SELECT
        key,
        timing_bucket,
        pay_mode,
        mandate_status,
        COUNT(*) AS loans_cnt,
        COALESCE(SUM(emi), 0) AS emi_amt,
        COALESCE(SUM(emi_paid), 0) AS paid_amt,
        COALESCE(SUM(cash_asof), 0) AS cash_amt,
        COUNT(*) FILTER (WHERE auto_debit_enabled) AS ad_enabled,
        COUNT(*) FILTER (WHERE mandate_active) AS mand_active,
        COUNT(*) FILTER (WHERE LOWER(mandate_status) IN ('accepted', 'success', 'authorized', 'active')) AS mand_ok,
        COUNT(*) FILTER (WHERE completed_attempts > 0 OR cash_asof > 0) AS rep_completed_loans,
        COUNT(*) FILTER (WHERE initiated_attempts > 0 AND cash_asof <= 0) AS rep_pending_only,
        COUNT(*) FILTER (WHERE failed_attempts > 0) AS rep_failed_loans,
        SUM(completed_attempts) AS completed_attempts,
        SUM(initiated_attempts) AS initiated_attempts,
        SUM(failed_attempts) AS failed_attempts
    FROM tagged
    GROUP BY 1, 2, 3, 4
    ORDER BY 1
    """
    raw = rpm_query(sql, {"d0": d0_d, "d1": eff_end, "asof": asof_d, "lender": lend})

    TIMING_ORDER = [
        "Before due date", "On due date", "1–7 days late", "8–15 days late",
        "16–30 days late", "31–60 days late", "61–90 days late", "91+ days late",
        "Closed without payment record",
    ]
    MODE_ORDER = ["UPI", "Debit card", "Net banking", "Direct / Mandate / Other", "Closed without payment record"]

    by_key = {}
    mandate_status_totals = {}
    for r in raw:
        k = r["key"]
        row = by_key.setdefault(k, {
            "key": k, "count": 0, "amt": 0.0, "paid_amt": 0.0, "cash_amt": 0.0,
            "timing": {t: 0.0 for t in TIMING_ORDER},
            "mode": {m: 0.0 for m in MODE_ORDER},
            "mandates": {"due": 0, "auto_debit_enabled": 0, "mandate_active": 0, "mandate_ok": 0,
                         "completed_loans": 0, "pending_only": 0, "failed_loans": 0,
                         "completed_attempts": 0, "initiated_attempts": 0, "failed_attempts": 0},
        })
        cnt = _i(r["loans_cnt"])
        amt = _f(r["emi_amt"])
        paid = _f(r["paid_amt"])
        cash = _f(r["cash_amt"])
        row["count"] += cnt
        row["amt"] += amt
        row["paid_amt"] += paid
        row["cash_amt"] += cash
        tb = r["timing_bucket"]
        if tb in row["timing"] and paid > 0:
            row["timing"][tb] += paid
        md = r["pay_mode"]
        if md in row["mode"] and paid > 0:
            row["mode"][md] += paid
        m_node = row["mandates"]
        m_node["due"] += cnt
        m_node["auto_debit_enabled"] += _i(r["ad_enabled"])
        m_node["mandate_active"] += _i(r["mand_active"])
        m_node["mandate_ok"] += _i(r["mand_ok"])
        m_node["completed_loans"] += _i(r["rep_completed_loans"])
        m_node["pending_only"] += _i(r["rep_pending_only"])
        m_node["failed_loans"] += _i(r["rep_failed_loans"])
        m_node["completed_attempts"] += _i(r["completed_attempts"])
        m_node["initiated_attempts"] += _i(r["initiated_attempts"])
        m_node["failed_attempts"] += _i(r["failed_attempts"])

        ms = r["mandate_status"]
        mandate_status_totals[ms] = mandate_status_totals.get(ms, 0) + cnt

    rows = []
    for k in sorted(by_key):
        row = by_key[k]
        row["amt"] = round(row["amt"], 2)
        row["paid_amt"] = round(row["paid_amt"], 2)
        row["cash_amt"] = round(row["cash_amt"], 2)
        row["timing"] = {t: round(v, 2) for t, v in row["timing"].items()}
        row["mode"] = {m: round(v, 2) for m, v in row["mode"].items()}
        row["mandates"]["mandate_ok_pct"] = _pct(row["mandates"]["mandate_ok"], row["mandates"]["due"])
        rows.append(row)

    active_timings = [t for t in TIMING_ORDER if any(r["timing"].get(t, 0) > 0 for r in rows)]
    active_modes = [m for m in MODE_ORDER if any(r["mode"].get(m, 0) > 0 for r in rows)]

    return {
        "kind": kind,
        "from": d0_d.isoformat(),
        "to": eff_end.isoformat(),
        "asof": asof_d.isoformat(),
        "timing_keys": active_timings,
        "mode_keys": active_modes,
        "rows": rows,
        "mandate_statuses": [
            {"status": k, "count": v}
            for k, v in sorted(mandate_status_totals.items(), key=lambda kv: -kv[1])
        ],
    }


def _npa_ledger_rows() -> list[dict]:
    _ensure_tables()
    rows = run_query(
        """
        SELECT id, month, lender, val::float8 AS val, created_by,
               created_at AT TIME ZONE 'Asia/Kolkata' AS created_at_ist
        FROM qcm.rpm_npa_ledger
        ORDER BY id
        """
    )
    return [
        {
            "id": r["id"],
            "month": r["month"].strip(),
            "lender": r["lender"],
            "val": round(float(r["val"] or 0), 2),
            "created_by": r["created_by"],
            "created_at": str(r["created_at_ist"])[:19],
        }
        for r in rows
    ]


def mis_npa_settlement(month: str | None = None, asof: str | None = None, lender: str | None = None, npa_days: int = 75) -> dict:
    """NPA settlement & local persistent ledger (5th-to-5th cycle, default 75+ DPD)."""
    _ensure_tables()
    _, _, asof_d, lend = _defaults(None, None, asof, lender)
    if month and re.fullmatch(r"\d{4}-\d{2}", month.strip()):
        m_start = dt.date.fromisoformat(f"{month.strip()}-01")
    else:
        m_start = _month_start(asof_d)
    m_str = m_start.strftime("%Y-%m")
    m_end = min(_month_end(m_start), asof_d)

    nx1 = _add_months(m_start, 1)
    nx2 = _add_months(m_start, 2)
    c1 = nx1.replace(day=min(5, _month_end(nx1).day))  # 5th of next month
    c2 = nx2.replace(day=min(5, _month_end(nx2).day))  # 5th of month+2
    # Cycle cutoffs in terms of due_date: due_date + npa_days <= cutoff
    due_c1 = c1 - dt.timedelta(days=npa_days)
    due_c2 = c2 - dt.timedelta(days=npa_days)
    due_prev_cycle = m_start.replace(day=min(5, _month_end(m_start).day)) - dt.timedelta(days=npa_days)

    sql = f"""
    WITH loans AS (
        SELECT
            l.lender_name,
            l.due_date::date AS due_date,
            l.status,
            l.last_repayment_date::date AS last_rep_date,
            l.closed_at::date AS closed_date,
            COALESCE(lt.emi_amount, l.outstanding_amount, 0)::numeric AS emi,
            COALESCE(l.total_repaid, 0)::numeric AS total_repaid,
            COALESCE((l.charges->'overdue'->>'total_charges')::numeric, 0) AS ovd_charges,
            COALESCE(l.outstanding_amount, 0)::numeric AS cur_outstanding
        FROM rapidmoney_loans_table l
        LEFT JOIN rapidmoney_loan_terms_table lt ON lt.loan_id = l.loan_id
        WHERE l.status IN {_DISB_SQL}
          AND l.due_date IS NOT NULL
          AND (%(lender)s IS NULL OR l.lender_name = %(lender)s)
          AND l.due_date::date <= %(due_c2)s
    )
    SELECT
        lender_name,
        -- Payable till 5th of month+1 (NPA loans whose due_date + npa_days <= c1, unpaid as of asof)
        COUNT(*) FILTER (WHERE due_date <= %(due_c1)s AND status <> 'closed') AS p1_open_cnt,
        COALESCE(SUM(emi) FILTER (WHERE due_date <= %(due_c1)s), 0) AS p1_emi,
        COALESCE(SUM(LEAST(total_repaid, emi)) FILTER (WHERE due_date <= %(due_c1)s), 0) AS p1_coll,
        COALESCE(SUM(GREATEST(0, emi - LEAST(total_repaid, emi))) FILTER (WHERE due_date <= %(due_c1)s AND status <> 'closed'), 0) AS p1_payable,
        COALESCE(SUM(ovd_charges) FILTER (WHERE due_date <= %(due_c1)s AND status <> 'closed'), 0) AS p1_charges,
        -- Cycle 2: 6th month+1 to 5th month+2
        COUNT(*) FILTER (WHERE due_date > %(due_c1)s AND due_date <= %(due_c2)s AND status <> 'closed') AS p2_open_cnt,
        COALESCE(SUM(emi) FILTER (WHERE due_date > %(due_c1)s AND due_date <= %(due_c2)s), 0) AS p2_emi,
        COALESCE(SUM(LEAST(total_repaid, emi)) FILTER (WHERE due_date > %(due_c1)s AND due_date <= %(due_c2)s), 0) AS p2_coll,
        COALESCE(SUM(GREATEST(0, emi - LEAST(total_repaid, emi))) FILTER (WHERE due_date > %(due_c1)s AND due_date <= %(due_c2)s AND status <> 'closed'), 0) AS p2_payable,
        -- NPA recovery in selected month (collections received in [m_start, m_end] on loans that already passed due_date + npa_days)
        COALESCE(SUM(total_repaid) FILTER (
            WHERE last_rep_date BETWEEN %(m_start)s AND %(m_end)s
              AND last_rep_date >= due_date + %(npa_days)s
        ), 0) AS recovery_in_month
    FROM loans
    GROUP BY 1
    ORDER BY 4 DESC
    """
    raw = rpm_query(
        sql,
        {
            "lender": lend, "due_c1": due_c1, "due_c2": due_c2,
            "m_start": m_start, "m_end": m_end, "npa_days": npa_days,
        },
    )
    ledger = _npa_ledger_rows()

    def _paid_before(l_name: str) -> float:
        total = 0.0
        for e in ledger:
            if e["lender"] == l_name and e["month"] < m_str:
                total = float(e["val"])  # cumulative entries before month or sum? Check ledger semantics: sum of prior months' latest value OR overwrite
        # Match ledger semantics: keep cumulative sum of latest entry per (month, lender) for months < m_str, plus explicit entry for month == prev_month if stored directly.
        latest_per_month = {}
        for e in ledger:
            if e["lender"] == l_name and e["month"] <= m_str:
                latest_per_month[e["month"]] = float(e["val"])
        # Return entry for this settlement month if saved, else carry last saved value
        if m_str in latest_per_month:
            return latest_per_month[m_str]
        prior = [latest_per_month[k] for k in sorted(latest_per_month) if k < m_str]
        return prior[-1] if prior else 0.0

    by_lender = []
    for r in raw:
        ln = r["lender_name"]
        p1_emi, p1_coll, p1_pay = _f(r["p1_emi"]), _f(r["p1_coll"]), _f(r["p1_payable"])
        p2_emi, p2_coll, p2_pay = _f(r["p2_emi"]), _f(r["p2_coll"]), _f(r["p2_payable"])
        rec = _f(r["recovery_in_month"])
        already_paid = _paid_before(ln)
        by_lender.append({
            "lender": ln,
            "already_paid": round(already_paid, 2),
            "recovery_in_month": round(rec, 2),
            "p1": {"open_count": _i(r["p1_open_cnt"]), "emi": round(p1_emi, 2), "coll": round(p1_coll, 2), "payable": round(p1_pay, 2), "charges": round(_f(r["p1_charges"]), 2)},
            "p2": {"open_count": _i(r["p2_open_cnt"]), "emi": round(p2_emi, 2), "coll": round(p2_coll, 2), "payable": round(p2_pay, 2)},
            "overall_payable": round(p1_pay + p2_pay, 2),
            "net_after_paid": round(max(0.0, p1_pay + p2_pay - already_paid), 2),
        })

    return {
        "month": m_str,
        "asof": asof_d.isoformat(),
        "npa_days": npa_days,
        "c1_date": c1.isoformat(),
        "c2_date": c2.isoformat(),
        "by_lender": by_lender,
        "ledger": [e for e in ledger if lend is None or e["lender"] == lend],
    }


def save_npa_ledger_entry(month: str, lender: str, val: float, username: str) -> dict:
    _ensure_tables()
    if not re.fullmatch(r"\d{4}-\d{2}", (month or "").strip()):
        raise ValueError("month must be YYYY-MM")
    l_clean = (lender or "").strip()
    if not l_clean:
        raise ValueError("lender is required")
    v = round(max(0.0, float(val)), 2)
    run_write(
        "INSERT INTO qcm.rpm_npa_ledger (month, lender, val, created_by) VALUES (%(m)s, %(l)s, %(v)s, %(u)s)",
        {"m": month.strip(), "l": l_clean, "v": v, "u": username},
    )
    return {"month": month.strip(), "lender": l_clean, "val": v, "created_by": username}


# ===========================================================================
# PAGE 2 — COLLECTIONS (Servicing & Collections)
# ===========================================================================

def _parse_buckets(spec: str | None) -> list[tuple[str, int, int | None]]:
    """Parse '1-30,31-60,61-90,90+' into ordered [(label, lo, hi)]."""
    if not spec:
        return [("1–30 DPD", 1, 30), ("31–60 DPD", 31, 60), ("61–90 DPD", 61, 90), ("90+ DPD", 91, None)]
    out = []
    for raw in spec.split(","):
        tok = raw.strip()
        if not tok:
            continue
        if tok.endswith("+"):
            lo = int(tok[:-1].replace("DPD", "").strip())
            out.append((f"{lo}+ DPD", lo, None))
        elif "-" in tok:
            a, b = tok.split("-", 1)
            lo, hi = int(a.strip()), int(b.replace("DPD", "").strip())
            out.append((f"{lo}–{hi} DPD", lo, hi))
    return out or [("1–30 DPD", 1, 30), ("31–60 DPD", 31, 60), ("61–90 DPD", 61, 90), ("90+ DPD", 91, None)]


def collections_servicing(
    d0: str | None = None,
    d1: str | None = None,
    lender: str | None = None,
    as_of: str = "now",
    buckets: str | None = None,
    npa_days: int = 90,
) -> dict:
    d0_d, d1_d, td, lend = _defaults(d0, d1, None, lender)
    snap_d = td if as_of == "now" else d1_d
    bucket_defs = _parse_buckets(buckets)

    # 1. Loans due in [d0, d1] — servicing cohort + by due date + by lender
    cohort_sql = f"""
    SELECT
        l.lender_name,
        l.due_date::date AS due_date,
        l.status,
        COALESCE(lt.emi_amount, l.outstanding_amount, 0)::numeric AS emi,
        COALESCE(l.total_repaid, 0)::numeric AS total_repaid,
        COALESCE(l.outstanding_amount, 0)::numeric AS cur_outstanding,
        COALESCE((l.charges->'overdue'->>'total_charges')::numeric, 0) AS ovd_charges,
        COALESCE(l.mandate_active, FALSE) AS mandate_active,
        l.last_repayment_date::date AS last_rep_date,
        l.closed_at::date AS closed_date
    FROM rapidmoney_loans_table l
    LEFT JOIN rapidmoney_loan_terms_table lt ON lt.loan_id = l.loan_id
    WHERE l.status IN {_DISB_SQL}
      AND l.due_date IS NOT NULL
      AND (%(lender)s IS NULL OR l.lender_name = %(lender)s)
      AND l.due_date::date BETWEEN %(d0)s AND %(d1)s
    """
    cohort_raw = rpm_query(cohort_sql, {"d0": d0_d, "d1": d1_d, "lender": lend})

    # 2. Cash repayments received inside [d0, d1] by payment date (early / on_due / late + mode)
    rep_sql = f"""
    WITH events AS (
        SELECT
            l.loan_id,
            l.lender_name,
            l.due_date::date AS due_date,
            COALESCE(lt.emi_amount, l.outstanding_amount, 0)::numeric AS emi,
            COALESCE(l.total_repaid, 0)::numeric AS total_repaid,
            COALESCE(
                (NULLIF(x->>'completed_at', '')::timestamptz AT TIME ZONE 'Asia/Kolkata')::date,
                l.last_repayment_date::date,
                l.closed_at::date
            ) AS pay_date,
            NULLIF(x->>'payment_method', '') AS pm,
            COALESCE(x->>'repayment_type', 'full_payment') AS rt,
            NULLIF(x->>'amount', '')::numeric AS ev_amt,
            ROW_NUMBER() OVER (
                PARTITION BY l.loan_id
                ORDER BY COALESCE((NULLIF(x->>'completed_at', '')::timestamptz AT TIME ZONE 'Asia/Kolkata')::date, l.last_repayment_date::date),
                         (x->>'repayment_id')
            ) AS rn,
            COUNT(*) OVER (PARTITION BY l.loan_id) AS ev_cnt
        FROM rapidmoney_loans_table l
        LEFT JOIN rapidmoney_loan_terms_table lt ON lt.loan_id = l.loan_id
        JOIN LATERAL jsonb_array_elements(
            CASE WHEN jsonb_typeof(l.repayment_history) = 'array' THEN l.repayment_history ELSE '[]'::jsonb END
        ) x ON x->>'status' = 'completed'
        WHERE l.status IN ('closed', 'overdue')
          AND COALESCE(l.total_repaid, 0) > 0
          AND (%(lender)s IS NULL OR l.lender_name = %(lender)s)
          AND COALESCE(l.last_repayment_date::date, l.closed_at::date) >= %(d0)s
    )
    SELECT
        pay_date,
        CASE
            WHEN due_date IS NULL OR pay_date < due_date THEN 'early'
            WHEN pay_date = due_date THEN 'on_due'
            ELSE 'late'
        END AS timing,
        CASE
            WHEN LOWER(pm) = 'upi' THEN 'UPI'
            WHEN LOWER(pm) = 'debit_card' THEN 'Debit card'
            WHEN LOWER(pm) = 'net_banking' THEN 'Net banking'
            ELSE 'Direct / Mandate / Other'
        END AS mode,
        CASE WHEN rt = 'part_payment' THEN 'part' ELSE 'full' END AS rep_type,
        COUNT(*) AS tx_count,
        -- Cap duplicate full_payment webhook duplicates by taking total_repaid on rn=1 when full_payment duplicated
        COALESCE(SUM(
            CASE WHEN ev_cnt > 1 AND rt = 'full_payment' THEN
                CASE WHEN rn = 1 THEN total_repaid ELSE 0 END
            ELSE LEAST(COALESCE(ev_amt, total_repaid), total_repaid)
            END
        ), 0) AS amt
    FROM events
    WHERE pay_date BETWEEN %(d0)s AND %(d1)s
    GROUP BY 1, 2, 3, 4
    ORDER BY 1
    """
    rep_raw = rpm_query(rep_sql, {"d0": d0_d, "d1": d1_d, "lender": lend})

    # 3. Live / as_of portfolio delinquency & DPD snapshot across open book (overdue + active as of snap_d)
    port_sql = f"""
    SELECT
        l.lender_name,
        l.status,
        l.due_date::date AS due_date,
        COALESCE(lt.principal_amount, 0)::numeric AS principal,
        COALESCE(lt.emi_amount, l.outstanding_amount, 0)::numeric AS emi,
        COALESCE(l.total_repaid, 0)::numeric AS total_repaid,
        COALESCE(l.outstanding_amount, 0)::numeric AS cur_outstanding,
        COALESCE((l.charges->'overdue'->>'total_charges')::numeric, 0) AS charges,
        COALESCE(l.mandate_active, FALSE) AS mandate_active,
        l.last_repayment_date::date AS last_rep_date,
        l.closed_at::date AS closed_date
    FROM rapidmoney_loans_table l
    LEFT JOIN rapidmoney_loan_terms_table lt ON lt.loan_id = l.loan_id
    WHERE l.status IN ('active', 'overdue', 'closed')
      AND l.due_date IS NOT NULL
      AND (%(lender)s IS NULL OR l.lender_name = %(lender)s)
      AND (
          l.status IN ('active', 'overdue')
          OR (l.status = 'closed' AND COALESCE(l.last_repayment_date::date, l.closed_at::date, l.due_date::date) > %(snap_d)s)
      )
      AND COALESCE(l.approved_at::date, l.created_at::date, l.due_date::date) <= %(snap_d)s
    """
    port_raw = rpm_query(port_sql, {"snap_d": snap_d, "lender": lend})

    # Compute KPIs for [d0, d1] due cohort
    due_cnt = len(cohort_raw)
    due_amt = sum(_f(r["emi"]) for r in cohort_raw)
    coll_on_due = sum(min(_f(r["total_repaid"]) if r["status"] != "closed" else max(_f(r["total_repaid"]), _f(r["emi"])), _f(r["emi"])) for r in cohort_raw)
    unpaid_on_due = max(0.0, due_amt - coll_on_due)
    mand_active_due = sum(1 for r in cohort_raw if r["mandate_active"])

    # Compute daily by due date & by lender from cohort_raw
    by_due_map = {}
    lender_map = {}
    for r in cohort_raw:
        emi = _f(r["emi"])
        paid = min(_f(r["total_repaid"]) if r["status"] != "closed" else max(_f(r["total_repaid"]), emi), emi)
        unp = max(0.0, emi - paid)
        dk = r["due_date"].isoformat()
        dnode = by_due_map.setdefault(dk, {"date": dk, "due_count": 0, "emi_due": 0.0, "collected": 0.0, "unpaid": 0.0})
        dnode["due_count"] += 1
        dnode["emi_due"] += emi
        dnode["collected"] += paid
        dnode["unpaid"] += unp

        ln = r["lender_name"] or "Unknown"
        lnode = lender_map.setdefault(ln, {"lender": ln, "due_loans": 0, "emi_due": 0.0, "collected": 0.0, "unpaid_emi": 0.0, "mand_active": 0, "open_overdue_count": 0, "open_outstanding": 0.0, "npa_count": 0, "npa_amt": 0.0})
        lnode["due_loans"] += 1
        lnode["emi_due"] += emi
        lnode["collected"] += paid
        lnode["unpaid_emi"] += unp
        if r["mandate_active"]:
            lnode["mand_active"] += 1

    by_due_date = [
        {**v, "emi_due": round(v["emi_due"], 2), "collected": round(v["collected"], 2), "unpaid": round(v["unpaid"], 2), "recovery_pct": _pct(v["collected"], v["emi_due"])}
        for v in sorted(by_due_map.values(), key=lambda x: x["date"])
    ]

    # Portfolio delinquency as of snap_d
    age_acc = {"Current (Not yet due)": {"bucket": "Current (Not yet due)", "count": 0, "principal": 0.0, "emi_unpaid": 0.0, "outstanding_amt": 0.0}}
    for lbl, _, _ in bucket_defs:
        age_acc[lbl] = {"bucket": lbl, "count": 0, "principal": 0.0, "emi_unpaid": 0.0, "outstanding_amt": 0.0}

    open_ovd_cnt = 0
    open_ovd_amt = 0.0
    npa_cnt = 0
    npa_amt = 0.0
    total_open_out = 0.0
    for r in port_raw:
        emi = _f(r["emi"])
        prin = _f(r["principal"])
        # If closed AFTER snap_d, at snap_d it had remaining EMI unpaid
        out_amt = _f(r["cur_outstanding"]) if r["status"] != "closed" else emi
        emi_unp = max(0.0, emi - (_f(r["total_repaid"]) if r["status"] != "closed" else 0.0))
        dpd = (snap_d - r["due_date"]).days
        total_open_out += out_amt
        ln = r["lender_name"] or "Unknown"
        if ln in lender_map and dpd >= 1:
            lender_map[ln]["open_overdue_count"] += 1
            lender_map[ln]["open_outstanding"] += out_amt
        if dpd <= 0:
            b = age_acc["Current (Not yet due)"]
        else:
            open_ovd_cnt += 1
            open_ovd_amt += out_amt
            b = age_acc[bucket_defs[-1][0]]
            for lbl, lo, hi in bucket_defs:
                if (hi is None and dpd >= lo) or (hi is not None and lo <= dpd <= hi):
                    b = age_acc[lbl]
                    break
        b["count"] += 1
        b["principal"] += prin
        b["emi_unpaid"] += emi_unp
        b["outstanding_amt"] += out_amt

        if dpd >= npa_days:
            npa_cnt += 1
            npa_amt += out_amt
            if ln in lender_map:
                lender_map[ln]["npa_count"] += 1
                lender_map[ln]["npa_amt"] += out_amt

    ageing_buckets = []
    for k, b in age_acc.items():
        ageing_buckets.append({
            "bucket": k,
            "count": b["count"],
            "principal": round(b["principal"], 2),
            "emi_unpaid": round(b["emi_unpaid"], 2),
            "outstanding_amt": round(b["outstanding_amt"], 2),
            "share_pct": _pct(b["outstanding_amt"], total_open_out),
        })

    # Repayments by payment date in [d0, d1]
    rep_daily_map = {}
    mode_map = {}
    type_map = {"full": {"type": "Full payment", "count": 0, "amt": 0.0}, "part": {"type": "Part payment", "count": 0, "amt": 0.0}}
    cash_in_win = 0.0
    for r in rep_raw:
        pd = r["pay_date"].isoformat()
        amt = _f(r["amt"])
        cnt = _i(r["tx_count"])
        cash_in_win += amt
        dn = rep_daily_map.setdefault(pd, {"date": pd, "early": 0.0, "on_due": 0.0, "late": 0.0, "total": 0.0, "count": 0})
        dn[r["timing"]] += amt
        dn["total"] += amt
        dn["count"] += cnt
        mn = mode_map.setdefault(r["mode"], {"mode": r["mode"], "count": 0, "amt": 0.0})
        mn["count"] += cnt
        mn["amt"] += amt
        tn = type_map[r["rep_type"]]
        tn["count"] += cnt
        tn["amt"] += amt

    repayments_daily = [
        {k: (round(v, 2) if isinstance(v, float) else v) for k, v in row.items()}
        for row in sorted(rep_daily_map.values(), key=lambda x: x["date"])
    ]
    modes = [
        {**v, "amt": round(v["amt"], 2), "share_pct": _pct(v["amt"], cash_in_win)}
        for v in sorted(mode_map.values(), key=lambda x: -x["amt"])
    ]
    repayment_types = [{**v, "amt": round(v["amt"], 2)} for v in type_map.values()]

    # Collection target from local qcm.rpm_daily_targets / qcm.rpm_monthly_targets (created by Performance page)
    target_amt = None
    try:
        t_row = run_query(
            """
            SELECT COALESCE(SUM(coll_target), 0)::float8 AS tgt, COUNT(*) AS days_set
            FROM qcm.rpm_daily_targets
            WHERE day BETWEEN %(d0)s AND %(d1)s AND COALESCE(lender, '') = ''
            """,
            {"d0": d0_d, "d1": d1_d},
        )
        if t_row and _i(t_row[0]["days_set"]) > 0:
            target_amt = round(_f(t_row[0]["tgt"]), 2)
        else:
            m_row = run_query(
                "SELECT coll_amount::float8 AS tgt FROM qcm.rpm_monthly_targets WHERE month = %(m)s",
                {"m": d0_d.strftime("%Y-%m")},
            )
            if m_row and _f(m_row[0]["tgt"]) > 0:
                target_amt = round(_f(m_row[0]["tgt"]), 2)
    except Exception:
        target_amt = None

    by_lender = []
    for ln in sorted(lender_map.values(), key=lambda x: -x["emi_due"]):
        by_lender.append({
            "lender": ln["lender"],
            "due_loans": ln["due_loans"],
            "emi_due": round(ln["emi_due"], 2),
            "collected": round(ln["collected"], 2),
            "recovery_pct": _pct(ln["collected"], ln["emi_due"]),
            "unpaid_emi": round(ln["unpaid_emi"], 2),
            "open_overdue_count": ln["open_overdue_count"],
            "open_outstanding": round(ln["open_outstanding"], 2),
            "npa_count": ln["npa_count"],
            "npa_amt": round(ln["npa_amt"], 2),
            "mandate_active_pct": _pct(ln["mand_active"], ln["due_loans"]),
        })

    return {
        "from": d0_d.isoformat(),
        "to": d1_d.isoformat(),
        "as_of": as_of,
        "asof_date": snap_d.isoformat(),
        "lender": lend,
        "npa_days": npa_days,
        "kpis": {
            "due_count": due_cnt,
            "due_amt": round(due_amt, 2),
            "collected_on_due": round(coll_on_due, 2),
            "unpaid_on_due": round(unpaid_on_due, 2),
            "recovery_rate_pct": _pct(coll_on_due, due_amt),
            "cash_collected_in_window": round(cash_in_win, 2),
            "full_payments_amt": round(type_map["full"]["amt"], 2),
            "part_payments_amt": round(type_map["part"]["amt"], 2),
            "open_book_outstanding": round(total_open_out, 2),
            "open_overdue_count": open_ovd_cnt,
            "open_overdue_amt": round(open_ovd_amt, 2),
            "npa_count": npa_cnt,
            "npa_amt": round(npa_amt, 2),
            "mandate_active_pct": _pct(mand_active_due, due_cnt),
        },
        "target_vs_actual": {
            "target_amt": target_amt,
            "actual_cash_amt": round(cash_in_win, 2),
            "achievement_pct": _pct(cash_in_win, target_amt) if target_amt else None,
        },
        "ageing_buckets": ageing_buckets,
        "repayments_by_payment_date": repayments_daily,
        "payment_modes": modes,
        "repayment_types": repayment_types,
        "by_due_date": by_due_date,
        "by_lender": by_lender,
    }


# ===========================================================================
# PAGE 3 — NPA
# ===========================================================================

def npa_overview(
    d0: str | None = None,
    d1: str | None = None,
    lender: str | None = None,
    npa_days: int = 90,
    grain: str = "monthly",
) -> dict:
    td = today_ist()
    d0_d = _d(d0) if d0 else dt.date(2026, 3, 1)
    d1_d = _d(d1) if d1 else td
    if d0_d > d1_d:
        d0_d, d1_d = d1_d, d0_d
    lend = lender or None
    npa_days = max(1, min(int(npa_days), 365))

    period_expr = (
        "d::text" if grain == "daily"
        else ("to_char(d, 'YYYY')" if grain == "yearly" else "to_char(d, 'YYYY-MM')")
    )

    base_cte = f"""
    WITH loans AS (
        SELECT
            l.lender_name,
            l.status,
            l.due_date::date AS due_date,
            (l.due_date::date + %(npa_days)s) AS npa_date,
            (%(td)s - l.due_date::date) AS cur_dpd,
            COALESCE(lt.principal_amount, 0)::numeric AS principal,
            COALESCE(lt.emi_amount, l.outstanding_amount, 0)::numeric AS emi,
            COALESCE(l.total_repaid, 0)::numeric AS total_repaid,
            COALESCE(l.outstanding_amount, 0)::numeric AS cur_outstanding,
            COALESCE((l.charges->'overdue'->>'total_charges')::numeric, 0) AS charges,
            COALESCE(l.last_repayment_date::date, l.closed_at::date) AS settled_date
        FROM rapidmoney_loans_table l
        LEFT JOIN rapidmoney_loan_terms_table lt ON lt.loan_id = l.loan_id
        WHERE l.status IN ('active', 'overdue', 'closed')
          AND l.due_date IS NOT NULL
          AND (%(lender)s IS NULL OR l.lender_name = %(lender)s)
    ),
    flagged AS (
        SELECT
            *,
            (npa_date <= %(td)s AND (status <> 'closed' OR COALESCE(settled_date, due_date) > npa_date)) AS crossed_npa,
            (status <> 'closed' AND cur_dpd >= %(npa_days)s) AS is_cur_npa,
            GREATEST(0::numeric, emi - total_repaid) AS emi_unpaid_now,
            CASE WHEN settled_date IS NOT NULL AND settled_date > npa_date THEN total_repaid ELSE 0::numeric END AS post_npa_rec
        FROM loans
    )
    """

    agg_sql = base_cte + """
    SELECT
        lender_name,
        COALESCE(SUM(cur_outstanding) FILTER (WHERE status <> 'closed'), 0) AS open_book_out,
        COUNT(*) FILTER (WHERE status <> 'closed' AND cur_dpd BETWEEN %(npa_days)s - 7 AND %(npa_days)s - 1) AS soon_7_cnt,
        COALESCE(SUM(cur_outstanding) FILTER (WHERE status <> 'closed' AND cur_dpd BETWEEN %(npa_days)s - 7 AND %(npa_days)s - 1), 0) AS soon_7_amt,
        COUNT(*) FILTER (WHERE status <> 'closed' AND cur_dpd BETWEEN %(npa_days)s - 30 AND %(npa_days)s - 1) AS soon_30_cnt,
        COALESCE(SUM(cur_outstanding) FILTER (WHERE status <> 'closed' AND cur_dpd BETWEEN %(npa_days)s - 30 AND %(npa_days)s - 1), 0) AS soon_30_amt,
        COUNT(*) FILTER (WHERE crossed_npa) AS ever_npa_loans,
        COALESCE(SUM(post_npa_rec) FILTER (WHERE crossed_npa), 0) AS ever_npa_rec,
        COUNT(*) FILTER (WHERE is_cur_npa) AS cur_npa_loans,
        COALESCE(SUM(cur_outstanding) FILTER (WHERE is_cur_npa), 0) AS cur_npa_out,
        COALESCE(SUM(emi_unpaid_now) FILTER (WHERE is_cur_npa), 0) AS cur_npa_emi_unp,
        COALESCE(SUM(principal) FILTER (WHERE is_cur_npa), 0) AS cur_npa_prin,
        COALESCE(SUM(charges) FILTER (WHERE is_cur_npa), 0) AS cur_npa_chg,
        COUNT(*) FILTER (WHERE crossed_npa AND npa_date BETWEEN %(d0)s AND %(d1)s) AS win_new_cnt,
        COALESCE(SUM(emi) FILTER (WHERE crossed_npa AND npa_date BETWEEN %(d0)s AND %(d1)s), 0) AS win_new_emi,
        COALESCE(SUM(total_repaid) FILTER (WHERE crossed_npa AND settled_date IS NOT NULL AND settled_date > npa_date AND settled_date BETWEEN %(d0)s AND %(d1)s), 0) AS win_rec_amt,
        COUNT(*) FILTER (WHERE is_cur_npa AND cur_dpd <= %(npa_days)s + 30) AS b1_cnt,
        COALESCE(SUM(cur_outstanding) FILTER (WHERE is_cur_npa AND cur_dpd <= %(npa_days)s + 30), 0) AS b1_amt,
        COUNT(*) FILTER (WHERE is_cur_npa AND cur_dpd BETWEEN %(npa_days)s + 31 AND %(npa_days)s + 90) AS b2_cnt,
        COALESCE(SUM(cur_outstanding) FILTER (WHERE is_cur_npa AND cur_dpd BETWEEN %(npa_days)s + 31 AND %(npa_days)s + 90), 0) AS b2_amt,
        COUNT(*) FILTER (WHERE is_cur_npa AND cur_dpd > %(npa_days)s + 90) AS b3_cnt,
        COALESCE(SUM(cur_outstanding) FILTER (WHERE is_cur_npa AND cur_dpd > %(npa_days)s + 90), 0) AS b3_amt
    FROM flagged
    GROUP BY lender_name
    """
    lender_rows = rpm_query(agg_sql, {"npa_days": npa_days, "td": td, "lender": lend, "d0": d0_d, "d1": d1_d})

    trend_sql = base_cte + f"""
    SELECT
        ev.kind,
        ({period_expr.replace('d', 'ev.ev_date')}) AS period,
        COUNT(*) AS cnt,
        COALESCE(SUM(ev.amt), 0) AS amt,
        COALESCE(SUM(ev.emi_amt), 0) AS emi_amt
    FROM (
        SELECT 'new'::text AS kind, npa_date AS ev_date, emi AS amt, emi AS emi_amt
        FROM flagged WHERE crossed_npa
        UNION ALL
        SELECT 'rec'::text AS kind, settled_date AS ev_date, total_repaid AS amt, LEAST(total_repaid, emi) AS emi_amt
        FROM flagged WHERE crossed_npa AND settled_date IS NOT NULL AND settled_date > npa_date AND total_repaid > 0
    ) ev
    GROUP BY 1, 2
    ORDER BY 2
    """
    trend_raw = rpm_query(trend_sql, {"npa_days": npa_days, "td": td, "lender": lend})

    cur_npa_loans = sum(_i(r["cur_npa_loans"]) for r in lender_rows)
    cur_npa_out = sum(_f(r["cur_npa_out"]) for r in lender_rows)
    cur_npa_emi_unp = sum(_f(r["cur_npa_emi_unp"]) for r in lender_rows)
    cur_npa_prin = sum(_f(r["cur_npa_prin"]) for r in lender_rows)
    cur_npa_chg = sum(_f(r["cur_npa_chg"]) for r in lender_rows)
    open_book_out = sum(_f(r["open_book_out"]) for r in lender_rows)
    ever_npa_loans = sum(_i(r["ever_npa_loans"]) for r in lender_rows)
    ever_npa_rec = sum(_f(r["ever_npa_rec"]) for r in lender_rows)
    win_new_cnt = sum(_i(r["win_new_cnt"]) for r in lender_rows)
    win_new_emi = sum(_f(r["win_new_emi"]) for r in lender_rows)
    win_rec_amt = sum(_f(r["win_rec_amt"]) for r in lender_rows)
    soon_7_cnt = sum(_i(r["soon_7_cnt"]) for r in lender_rows)
    soon_7_amt = sum(_f(r["soon_7_amt"]) for r in lender_rows)
    soon_30_cnt = sum(_i(r["soon_30_cnt"]) for r in lender_rows)
    soon_30_amt = sum(_f(r["soon_30_amt"]) for r in lender_rows)

    dpd_sub = [
        {"bucket": f"{npa_days}–{npa_days+30} DPD", "count": sum(_i(r["b1_cnt"]) for r in lender_rows), "outstanding_amt": round(sum(_f(r["b1_amt"]) for r in lender_rows), 2)},
        {"bucket": f"{npa_days+31}–{npa_days+90} DPD", "count": sum(_i(r["b2_cnt"]) for r in lender_rows), "outstanding_amt": round(sum(_f(r["b2_amt"]) for r in lender_rows), 2)},
        {"bucket": f"{npa_days+91}+ DPD", "count": sum(_i(r["b3_cnt"]) for r in lender_rows), "outstanding_amt": round(sum(_f(r["b3_amt"]) for r in lender_rows), 2)},
    ]

    trend_map = {}
    if grain == "daily" and (d1_d - d0_d).days <= 95:
        c = d0_d
        while c <= d1_d:
            trend_map[c.isoformat()] = {"period": c.isoformat(), "new_npa_loans": 0, "new_npa_emi": 0.0, "recovered_loans": 0, "recovered_amt": 0.0, "rec_emi": 0.0}
            c += dt.timedelta(days=1)
    elif grain == "monthly":
        c = _month_start(d0_d)
        while c <= d1_d:
            trend_map[c.strftime("%Y-%m")] = {"period": c.strftime("%Y-%m"), "new_npa_loans": 0, "new_npa_emi": 0.0, "recovered_loans": 0, "recovered_amt": 0.0, "rec_emi": 0.0}
            c = _add_months(c, 1)
    elif grain == "yearly":
        for y in range(d0_d.year, d1_d.year + 1):
            trend_map[str(y)] = {"period": str(y), "new_npa_loans": 0, "new_npa_emi": 0.0, "recovered_loans": 0, "recovered_amt": 0.0, "rec_emi": 0.0}

    prior_new = 0.0
    prior_rec = 0.0
    periods_sorted = sorted(trend_map.keys())
    first_p = periods_sorted[0] if periods_sorted else "9999"

    for r in trend_raw:
        p = r["period"]
        k = r["kind"]
        cnt = _i(r["cnt"])
        amt = _f(r["amt"])
        eamt = _f(r["emi_amt"])
        if p < first_p:
            if k == "new":
                prior_new += eamt
            else:
                prior_rec += eamt
        if p in trend_map:
            if k == "new":
                trend_map[p]["new_npa_loans"] += cnt
                trend_map[p]["new_npa_emi"] += amt
            else:
                trend_map[p]["recovered_loans"] += cnt
                trend_map[p]["recovered_amt"] += amt
                trend_map[p]["rec_emi"] += eamt
        elif not periods_sorted:
            node = trend_map.setdefault(p, {"period": p, "new_npa_loans": 0, "new_npa_emi": 0.0, "recovered_loans": 0, "recovered_amt": 0.0, "rec_emi": 0.0})
            if k == "new":
                node["new_npa_loans"] += cnt
                node["new_npa_emi"] += amt
            else:
                node["recovered_loans"] += cnt
                node["recovered_amt"] += amt
                node["rec_emi"] += eamt

    cum_stock = max(0.0, prior_new - prior_rec)
    trend = []
    for p in sorted(trend_map.keys()):
        row = trend_map[p]
        cum_stock = max(0.0, cum_stock + row["new_npa_emi"] - row["rec_emi"])
        trend.append({
            "period": p,
            "new_npa_loans": row["new_npa_loans"],
            "new_npa_emi": round(row["new_npa_emi"], 2),
            "recovered_loans": row["recovered_loans"],
            "recovered_amt": round(row["recovered_amt"], 2),
            "net_addition": round(row["new_npa_emi"] - row["rec_emi"], 2),
            "cumulative_npa_emi": round(cum_stock, 2),
        })

    by_lender = []
    for r in sorted(lender_rows, key=lambda x: -_f(x["cur_npa_out"])):
        if _i(r["ever_npa_loans"]) == 0 and _i(r["cur_npa_loans"]) == 0:
            continue
        emi_u = _f(r["cur_npa_emi_unp"])
        rec_t = _f(r["ever_npa_rec"])
        by_lender.append({
            "lender": r["lender_name"] or "Unknown",
            "npa_loans": _i(r["cur_npa_loans"]),
            "ever_npa_loans": _i(r["ever_npa_loans"]),
            "principal": round(_f(r["cur_npa_prin"]), 2),
            "emi_unpaid": round(emi_u, 2),
            "charges": round(_f(r["cur_npa_chg"]), 2),
            "outstanding_amt": round(_f(r["cur_npa_out"]), 2),
            "recovered_total": round(rec_t, 2),
            "recovery_rate_pct": _pct(rec_t, emi_u + rec_t),
        })

    return {
        "from": d0_d.isoformat(),
        "to": d1_d.isoformat(),
        "today_ist": td.isoformat(),
        "npa_days": npa_days,
        "grain": grain,
        "summary": {
            "current_npa_loans": cur_npa_loans,
            "current_npa_outstanding": round(cur_npa_out, 2),
            "current_npa_emi_unpaid": round(cur_npa_emi_unp, 2),
            "current_npa_principal": round(cur_npa_prin, 2),
            "current_npa_charges": round(cur_npa_chg, 2),
            "open_book_outstanding": round(open_book_out, 2),
            "npa_share_of_open_book_pct": _pct(cur_npa_out, open_book_out),
            "ever_npa_loans": ever_npa_loans,
            "total_npa_recovered_amt": round(ever_npa_rec, 2),
            "new_npa_in_window_loans": win_new_cnt,
            "new_npa_in_window_emi": round(win_new_emi, 2),
            "recovery_in_window_amt": round(win_rec_amt, 2),
            "turning_npa_7d_loans": soon_7_cnt,
            "turning_npa_7d_amt": round(soon_7_amt, 2),
            "turning_npa_30d_loans": soon_30_cnt,
            "turning_npa_30d_amt": round(soon_30_amt, 2),
        },
        "dpd_distribution": [
            {**v, "share_pct": _pct(v["outstanding_amt"], cur_npa_out)}
            for v in dpd_sub
        ],
        "by_lender": by_lender,
        "trend": trend,
    }


def _active_alloc_map(loan_numbers: list[str] | None = None) -> dict[str, dict]:
    _ensure_tables()
    td = today_ist()
    if loan_numbers is not None and not loan_numbers:
        return {}
    where = "WHERE valid_from <= %(td)s AND (valid_to IS NULL OR valid_to >= %(td)s)"
    params: dict = {"td": td}
    if loan_numbers is not None:
        where += " AND loan_number = ANY(%(lns)s)"
        params["lns"] = loan_numbers
    rows = run_query(
        f"""
        SELECT DISTINCT ON (loan_number)
            loan_number, alloc_type, agency_name, agent_name, valid_from, valid_to, note
        FROM qcm.rpm_collection_allocations
        {where}
        ORDER BY loan_number, id DESC
        """,
        params,
    )
    return {r["loan_number"]: r for r in rows}


def npa_accounts(
    lender: str | None = None,
    npa_days: int = 90,
    status_filter: str = "open",
    q: str | None = None,
    page: int = 1,
    page_size: int = 25,
) -> dict:
    td = today_ist()
    npa_days = max(1, min(int(npa_days), 365))
    lend = lender or None
    q_clean = (q or "").strip() or None
    page = max(1, int(page))
    page_size = max(10, min(int(page_size), 100))
    offset = (page - 1) * page_size

    if status_filter == "turning_soon":
        cond = "l.status <> 'closed' AND (%(td)s - l.due_date::date) BETWEEN %(npa_days)s - 30 AND %(npa_days)s - 1"
    elif status_filter == "recovered":
        cond = "l.status = 'closed' AND l.due_date::date + %(npa_days)s <= %(td)s AND COALESCE(l.last_repayment_date::date, l.closed_at::date) > l.due_date::date + %(npa_days)s"
    elif status_filter == "all":
        cond = "l.due_date::date + %(npa_days)s <= %(td)s AND (l.status <> 'closed' OR COALESCE(l.last_repayment_date::date, l.closed_at::date) > l.due_date::date + %(npa_days)s)"
    else:
        cond = "l.status <> 'closed' AND (%(td)s - l.due_date::date) >= %(npa_days)s"

    q_sql = "AND (l.loan_number ILIKE %(pat)s OR l.customer_id = %(exact_q)s)" if q_clean else ""
    params = {
        "td": td, "npa_days": npa_days, "lender": lend,
        "pat": f"%{q_clean}%" if q_clean else "", "exact_q": q_clean or "",
        "lim": page_size, "off": offset,
    }

    total_row = rpm_one(
        f"""
        SELECT COUNT(*) AS n
        FROM rapidmoney_loans_table l
        WHERE l.status IN {_DISB_SQL}
          AND l.due_date IS NOT NULL
          AND (%(lender)s IS NULL OR l.lender_name = %(lender)s)
          AND {cond}
          {q_sql}
        """,
        params,
    ) or {"n": 0}

    rows = rpm_query(
        f"""
        SELECT
            l.loan_number,
            l.customer_id,
            l.lender_name,
            COALESCE(l.approved_at::date, l.created_at::date) AS disbursed_date,
            l.due_date::date AS due_date,
            (l.due_date::date + %(npa_days)s) AS npa_date,
            (%(td)s - l.due_date::date) AS dpd,
            l.status,
            COALESCE(lt.principal_amount, 0)::numeric AS principal,
            COALESCE(lt.emi_amount, l.outstanding_amount, 0)::numeric AS emi_amount,
            COALESCE(l.total_repaid, 0)::numeric AS total_repaid,
            COALESCE((l.charges->'overdue'->>'total_charges')::numeric, 0) AS charges_total,
            COALESCE(l.outstanding_amount, 0)::numeric AS outstanding_amount,
            l.last_repayment_date::date AS last_repayment_date
        FROM rapidmoney_loans_table l
        LEFT JOIN rapidmoney_loan_terms_table lt ON lt.loan_id = l.loan_id
        WHERE l.status IN {_DISB_SQL}
          AND l.due_date IS NOT NULL
          AND (%(lender)s IS NULL OR l.lender_name = %(lender)s)
          AND {cond}
          {q_sql}
        ORDER BY dpd DESC, outstanding_amount DESC
        LIMIT %(lim)s OFFSET %(off)s
        """,
        params,
    )

    alloc_map = _active_alloc_map([r["loan_number"] for r in rows if r.get("loan_number")])
    items = []
    for r in rows:
        al = alloc_map.get(r["loan_number"]) or {}
        items.append({
            "loan_number": r["loan_number"],
            "customer_id": r["customer_id"],
            "lender_name": r["lender_name"],
            "disbursed_date": str(r["disbursed_date"]) if r["disbursed_date"] else None,
            "due_date": str(r["due_date"]) if r["due_date"] else None,
            "npa_date": str(r["npa_date"]) if r["npa_date"] else None,
            "dpd": _i(r["dpd"]),
            "status": r["status"],
            "principal": round(_f(r["principal"]), 2),
            "emi_amount": round(_f(r["emi_amount"]), 2),
            "total_repaid": round(_f(r["total_repaid"]), 2),
            "charges_total": round(_f(r["charges_total"]), 2),
            "outstanding_amount": round(_f(r["outstanding_amount"]), 2),
            "last_repayment_date": str(r["last_repayment_date"]) if r["last_repayment_date"] else None,
            "alloc_type": al.get("alloc_type") or "Unallocated",
            "agency_name": al.get("agency_name") or "",
            "agent_name": al.get("agent_name") or "",
        })

    return {
        "total": _i(total_row["n"]),
        "page": page,
        "page_size": page_size,
        "status_filter": status_filter,
        "npa_days": npa_days,
        "rows": items,
    }


# ===========================================================================
# PAGE 4 — COLLECTION ALLOCATION
# ===========================================================================

def alloc_overview(d0: str | None = None, d1: str | None = None, lender: str | None = None, grain: str = "monthly") -> dict:
    _ensure_tables()
    td = today_ist()
    d0_d = _d(d0) if d0 else dt.date(2026, 10, 1)
    d1_d = _d(d1) if d1 else td
    if d0_d > d1_d:
        d0_d, d1_d = d1_d, d0_d
    lend = lender or None

    # Open due/overdue book metrics from rpm_db
    open_summary = rpm_one(
        f"""
        SELECT
            COUNT(*) AS open_cases,
            COUNT(*) FILTER (WHERE l.status = 'overdue') AS overdue_cases,
            COALESCE(SUM(l.outstanding_amount), 0)::numeric AS open_outstanding,
            COALESCE(SUM(l.outstanding_amount) FILTER (WHERE l.status = 'overdue'), 0)::numeric AS overdue_outstanding
        FROM rapidmoney_loans_table l
        WHERE l.status IN ('active', 'overdue')
          AND (%(lender)s IS NULL OR l.lender_name = %(lender)s)
        """,
        {"lender": lend},
    ) or {}

    intervals = run_query(
        """
        SELECT id, loan_number, alloc_type, agency_name, agent_name,
               valid_from, valid_to, batch_id, uploaded_by,
               uploaded_at AT TIME ZONE 'Asia/Kolkata' AS uploaded_at_ist,
               note
        FROM qcm.rpm_collection_allocations
        ORDER BY id DESC
        """
    )

    uploads = run_query(
        """
        SELECT batch_id, filename, rows_total, rows_applied, uploaded_by,
               uploaded_at AT TIME ZONE 'Asia/Kolkata' AS uploaded_at_ist,
               note
        FROM qcm.rpm_alloc_upload_log
        ORDER BY uploaded_at DESC
        LIMIT 25
        """
    )

    loan_map = {}
    if intervals:
        all_lns = sorted({r["loan_number"] for r in intervals})
        lrows = rpm_query(
            f"""
            SELECT
                l.loan_number, l.customer_id, l.lender_name, l.status,
                l.due_date::date AS due_date,
                COALESCE(lt.emi_amount, l.outstanding_amount, 0)::numeric AS emi_amount,
                COALESCE(l.total_repaid, 0)::numeric AS total_repaid,
                COALESCE(l.outstanding_amount, 0)::numeric AS outstanding_amount,
                l.last_repayment_date::date AS last_rep_date,
                l.closed_at::date AS closed_date
            FROM rapidmoney_loans_table l
            LEFT JOIN rapidmoney_loan_terms_table lt ON lt.loan_id = l.loan_id
            WHERE l.loan_number = ANY(%(lns)s)
              AND (%(lender)s IS NULL OR l.lender_name = %(lender)s)
            """,
            {"lns": all_lns, "lender": lend},
        )
        loan_map = {r["loan_number"]: r for r in lrows}

    # Evaluate active allocations & team/agency stats (filtered to selected lender if set)
    team_acc = {
        "Self": {"team": "Internal team", "alloc_type": "Self", "cases": 0, "open_cases": 0, "closed_cases": 0, "emi_due": 0.0, "outstanding_amt": 0.0, "recovered_amt": 0.0, "tats": []},
        "Agency": {"team": "External agency", "alloc_type": "Agency", "cases": 0, "open_cases": 0, "closed_cases": 0, "emi_due": 0.0, "outstanding_amt": 0.0, "recovered_amt": 0.0, "tats": []},
    }
    agency_acc = {}
    active_cases = set()
    internal_cases = set()
    agency_cases = set()
    recent_rows = []
    trend_map = {}

    for iv in intervals:
        ln = iv["loan_number"]
        linfo = loan_map.get(ln)
        if lend is not None and not linfo:
            continue
        vf = iv["valid_from"]
        vt = iv["valid_to"]
        is_active_now = vf <= td and (vt is None or vt >= td)
        st = (linfo or {}).get("status", "unknown")
        is_open = st in ("active", "overdue")
        is_closed = st == "closed"
        emi = _f((linfo or {}).get("emi_amount"))
        out_amt = _f((linfo or {}).get("outstanding_amount"))
        rep_amt = _f((linfo or {}).get("total_repaid"))
        due_d = (linfo or {}).get("due_date")
        set_d = (linfo or {}).get("last_rep_date") or (linfo or {}).get("closed_date")

        if is_active_now:
            active_cases.add(ln)
            if iv["alloc_type"] == "Self":
                internal_cases.add(ln)
            else:
                agency_cases.add(ln)

        # Resolution TAT if settled on or after allocation valid_from
        tat = None
        attributed_rec = 0.0
        if rep_amt > 0 and set_d and set_d >= vf and (vt is None or set_d <= vt):
            attributed_rec = rep_amt
            if is_closed:
                tat = max(0, (set_d - vf).days)

        t = team_acc[iv["alloc_type"]]
        t["cases"] += 1
        if is_open:
            t["open_cases"] += 1
        elif is_closed:
            t["closed_cases"] += 1
        t["emi_due"] += emi
        t["outstanding_amt"] += out_amt
        t["recovered_amt"] += attributed_rec
        if tat is not None:
            t["tats"].append(tat)

        ag_key = (iv["alloc_type"], iv["agency_name"] or ("Internal" if iv["alloc_type"] == "Self" else "Unassigned"), iv["agent_name"] or "—")
        ag = agency_acc.setdefault(ag_key, {
            "alloc_type": iv["alloc_type"], "agency_name": ag_key[1], "agent_name": ag_key[2],
            "cases": 0, "open_cases": 0, "closed_cases": 0,
            "emi_due": 0.0, "outstanding_amt": 0.0, "recovered_amt": 0.0, "tats": [],
        })
        ag["cases"] += 1
        if is_open:
            ag["open_cases"] += 1
        elif is_closed:
            ag["closed_cases"] += 1
        ag["emi_due"] += emi
        ag["outstanding_amt"] += out_amt
        ag["recovered_amt"] += attributed_rec
        if tat is not None:
            ag["tats"].append(tat)

        if d0_d <= vf <= d1_d:
            pk = vf.isoformat() if grain == "daily" else (str(vf.year) if grain == "yearly" else vf.strftime("%Y-%m"))
            tn = trend_map.setdefault(pk, {"period": pk, "self_cases": 0, "agency_cases": 0, "recovered_amt": 0.0})
            if iv["alloc_type"] == "Self":
                tn["self_cases"] += 1
            else:
                tn["agency_cases"] += 1
            tn["recovered_amt"] += attributed_rec

        if len(recent_rows) < 200:
            recent_rows.append({
                "id": iv["id"],
                "loan_number": ln,
                "customer_id": (linfo or {}).get("customer_id") or "—",
                "lender_name": (linfo or {}).get("lender_name") or "—",
                "loan_status": st,
                "due_date": str(due_d) if due_d else None,
                "dpd": max(0, (td - due_d).days) if (due_d and is_open) else 0,
                "outstanding_amount": round(out_amt, 2),
                "total_repaid": round(rep_amt, 2),
                "alloc_type": iv["alloc_type"],
                "agency_name": iv["agency_name"],
                "agent_name": iv["agent_name"],
                "valid_from": str(vf),
                "valid_to": str(vt) if vt else None,
                "is_active": is_active_now,
                "uploaded_by": iv["uploaded_by"],
                "uploaded_at": str(iv["uploaded_at_ist"])[:19],
                "note": iv["note"],
            })

    def _median(vals: list[int]) -> float | None:
        if not vals:
            return None
        s = sorted(vals)
        n = len(s)
        return round((s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2.0), 1)

    open_total = _i(open_summary.get("open_cases"))
    ovd_total = _i(open_summary.get("overdue_cases"))
    active_cnt = len(active_cases)
    all_rec_amt = sum(t["recovered_amt"] for t in team_acc.values())
    all_emi_due = sum(t["emi_due"] for t in team_acc.values())
    all_tats = team_acc["Self"]["tats"] + team_acc["Agency"]["tats"]

    by_team = []
    for k in ("Self", "Agency"):
        t = team_acc[k]
        by_team.append({
            "team": t["team"],
            "alloc_type": t["alloc_type"],
            "cases": t["cases"],
            "open_cases": t["open_cases"],
            "closed_cases": t["closed_cases"],
            "emi_due": round(t["emi_due"], 2),
            "outstanding_amt": round(t["outstanding_amt"], 2),
            "recovered_amt": round(t["recovered_amt"], 2),
            "recovery_pct": _pct(t["recovered_amt"], t["emi_due"]),
            "median_tat_days": _median(t["tats"]),
        })

    by_agency = [
        {
            "alloc_type": a["alloc_type"],
            "agency_name": a["agency_name"],
            "agent_name": a["agent_name"],
            "cases": a["cases"],
            "open_cases": a["open_cases"],
            "closed_cases": a["closed_cases"],
            "emi_due": round(a["emi_due"], 2),
            "outstanding_amt": round(a["outstanding_amt"], 2),
            "recovered_amt": round(a["recovered_amt"], 2),
            "recovery_pct": _pct(a["recovered_amt"], a["emi_due"]),
            "median_tat_days": _median(a["tats"]),
        }
        for a in sorted(agency_acc.values(), key=lambda x: (-x["cases"], -x["recovered_amt"]))
    ]

    return {
        "from": d0_d.isoformat(),
        "to": d1_d.isoformat(),
        "today_ist": td.isoformat(),
        "lender": lend,
        "grain": grain,
        "kpis": {
            "open_cases": open_total,
            "overdue_cases": ovd_total,
            "open_outstanding": round(_f(open_summary.get("open_outstanding")), 2),
            "overdue_outstanding": round(_f(open_summary.get("overdue_outstanding")), 2),
            "allocated_active_cases": active_cnt,
            "unmapped_open_cases": max(0, open_total - sum(1 for ln in active_cases if (loan_map.get(ln) or {}).get("status") in ("active", "overdue"))),
            "internal_cases": len(internal_cases),
            "agency_cases": len(agency_cases),
            "total_allocations_logged": sum(t["cases"] for t in team_acc.values()),
            "allocated_recovered_amt": round(all_rec_amt, 2),
            "recovery_rate_pct": _pct(all_rec_amt, all_emi_due),
            "median_resolution_tat_days": _median(all_tats),
        },
        "by_team": by_team,
        "by_agency": by_agency,
        "trend": [
            {**v, "recovered_amt": round(v["recovered_amt"], 2)}
            for v in sorted(trend_map.values(), key=lambda x: x["period"])
        ],
        "allocations": recent_rows,
        "upload_log": [
            {
                "batch_id": u["batch_id"],
                "filename": u["filename"],
                "rows_total": u["rows_total"],
                "rows_applied": u["rows_applied"],
                "uploaded_by": u["uploaded_by"],
                "uploaded_at": str(u["uploaded_at_ist"])[:19],
                "note": u["note"],
            }
            for u in uploads
        ],
    }


def alloc_template_csv() -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["loan_number", "alloc_type", "agency_name", "agent_name", "valid_from", "valid_to", "note"])
    td = today_ist().isoformat()
    w.writerow(["LNF2026000001", "Self", "In-house Ops", "Agent_A", td, "", "Internal follow-up"])
    w.writerow(["LN2026000002", "Agency", "Alpha Recovery Services", "Field_1", td, "", "90+ DPD external"])
    w.writerow(["LN2026000003", "Unassign", "", "", td, "", "Close open allocation"])
    return buf.getvalue()


def alloc_unmapped_csv(lender: str | None = None, min_dpd: int = 1, limit: int = 5000) -> str:
    """Download overdue/due loans without a currently active allocation (zero PII)."""
    _ensure_tables()
    td = today_ist()
    lend = lender or None
    active = set(_active_alloc_map().keys())
    rows = rpm_query(
        f"""
        SELECT
            l.loan_number,
            l.customer_id,
            l.lender_name,
            l.status,
            l.due_date::date AS due_date,
            GREATEST(0, %(td)s - l.due_date::date) AS dpd,
            COALESCE(l.outstanding_amount, 0)::numeric AS outstanding_amount
        FROM rapidmoney_loans_table l
        WHERE l.status IN ('overdue', 'active')
          AND l.due_date IS NOT NULL
          AND (%(lender)s IS NULL OR l.lender_name = %(lender)s)
          AND (%(td)s - l.due_date::date) >= %(min_dpd)s
        ORDER BY dpd DESC, outstanding_amount DESC
        LIMIT %(lim)s
        """,
        {"td": td, "lender": lend, "min_dpd": max(0, int(min_dpd)), "lim": max(100, min(int(limit), 10000))},
    )
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["loan_number", "customer_id", "lender_name", "status", "due_date", "dpd", "outstanding_amount", "alloc_type", "agency_name", "agent_name", "valid_from", "valid_to", "note"])
    td_s = td.isoformat()
    for r in rows:
        ln = r["loan_number"]
        if ln in active:
            continue
        w.writerow([ln, r["customer_id"], r["lender_name"], r["status"], str(r["due_date"]), r["dpd"], round(_f(r["outstanding_amount"]), 2), "", "", "", td_s, "", ""])
    return buf.getvalue()


def _parse_alloc_rows(raw_bytes: bytes, filename: str) -> list[dict]:
    name_low = (filename or "").lower()
    if name_low.endswith((".xlsx", ".xlsm")):
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(raw_bytes), data_only=True, read_only=True)
        ws = wb.active
        it = ws.iter_rows(values_only=True)
        headers = [str(c or "").strip().lower() for c in next(it, [])]
        rows = []
        for row in it:
            if not any(row):
                continue
            rows.append({headers[i]: ("" if i >= len(row) or row[i] is None else str(row[i]).strip()) for i in range(len(headers))})
        return rows
    text = raw_bytes.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    return [{(k or "").strip().lower(): (v or "").strip() for k, v in r.items()} for r in reader]


def _apply_alloc_records(records: list[dict], username: str, filename: str, note_override: str = "") -> dict:
    _ensure_tables()
    if not records:
        raise ValueError("No allocation rows supplied")
    if len(records) > 20000:
        raise ValueError("Maximum 20,000 rows per upload")

    td = today_ist()
    parsed = []
    errors = []
    lns_to_check = set()

    for idx, r in enumerate(records, start=2):
        ln = (r.get("loan_number") or "").strip()
        if not ln:
            continue
        at_raw = (r.get("alloc_type") or "").strip().lower()
        if not at_raw:
            continue  # Skip blank rows from unmapped export template
        if at_raw in ("self", "internal", "inhouse", "in-house"):
            at = "Self"
        elif at_raw in ("agency", "external"):
            at = "Agency"
        elif at_raw in ("unassign", "clear", "close", "none"):
            at = "Unassign"
        else:
            errors.append(f"Row {idx}: invalid alloc_type '{r.get('alloc_type')}' (use Self, Agency, or Unassign)")
            continue
        vf_str = (r.get("valid_from") or "").strip()
        vt_str = (r.get("valid_to") or "").strip()
        try:
            vf = dt.date.fromisoformat(vf_str[:10]) if vf_str else td
            vt = dt.date.fromisoformat(vt_str[:10]) if vt_str else None
        except ValueError:
            errors.append(f"Row {idx}: invalid date format (expected YYYY-MM-DD)")
            continue
        if vt is not None and vt < vf:
            errors.append(f"Row {idx}: valid_to cannot precede valid_from")
            continue
        lns_to_check.add(ln)
        parsed.append({
            "loan_number": ln,
            "alloc_type": at,
            "agency_name": (r.get("agency_name") or "").strip(),
            "agent_name": (r.get("agent_name") or "").strip(),
            "valid_from": vf,
            "valid_to": vt,
            "note": (r.get("note") or note_override or "").strip(),
        })

    if errors and not parsed:
        raise ValueError("; ".join(errors[:5]))
    if not parsed:
        raise ValueError("No rows with a non-empty alloc_type were found")

    # Validate loan numbers exist on rpm_db
    found_rows = rpm_query(
        f"SELECT loan_number FROM rapidmoney_loans_table WHERE loan_number = ANY(%(lns)s) AND status IN {_DISB_SQL}",
        {"lns": sorted(lns_to_check)},
    )
    known = {r["loan_number"] for r in found_rows}
    unknown = sorted(lns_to_check - known)
    valid_items = [p for p in parsed if p["loan_number"] in known]

    batch_id = f"RPM-{td.strftime('%Y%m%d')}-{uuid.uuid4().hex[:8]}"

    def _tx(cur):
        for p in valid_items:
            ln = p["loan_number"]
            vf = p["valid_from"]
            # Close any currently open allocation on the day before valid_from (or delete same-day duplicate)
            cur.execute(
                """
                UPDATE qcm.rpm_collection_allocations
                SET valid_to = LEAST(COALESCE(valid_to, %(prev_d)s), %(prev_d)s)
                WHERE loan_number = %(ln)s AND valid_from < %(vf)s AND (valid_to IS NULL OR valid_to >= %(vf)s)
                """,
                {"ln": ln, "vf": vf, "prev_d": vf - dt.timedelta(days=1)},
            )
            cur.execute(
                "DELETE FROM qcm.rpm_collection_allocations WHERE loan_number = %(ln)s AND valid_from >= %(vf)s",
                {"ln": ln, "vf": vf},
            )
            if p["alloc_type"] != "Unassign":
                cur.execute(
                    """
                    INSERT INTO qcm.rpm_collection_allocations
                        (loan_number, alloc_type, agency_name, agent_name, valid_from, valid_to, batch_id, uploaded_by, note)
                    VALUES (%(ln)s, %(at)s, %(ag)s, %(agt)s, %(vf)s, %(vt)s, %(bid)s, %(ub)s, %(nt)s)
                    """,
                    {
                        "ln": ln, "at": p["alloc_type"], "ag": p["agency_name"],
                        "agt": p["agent_name"], "vf": vf, "vt": p["valid_to"],
                        "bid": batch_id, "ub": username, "nt": p["note"],
                    },
                )
        cur.execute(
            """
            INSERT INTO qcm.rpm_alloc_upload_log (batch_id, filename, rows_total, rows_applied, uploaded_by, note)
            VALUES (%(bid)s, %(fn)s, %(rt)s, %(ra)s, %(ub)s, %(nt)s)
            """,
            {
                "bid": batch_id, "fn": filename[:180], "rt": len(parsed),
                "ra": len(valid_items), "ub": username, "nt": note_override[:240],
            },
        )

    run_write_tx(_tx)
    return {
        "ok": True,
        "batch_id": batch_id,
        "rows_total": len(parsed),
        "rows_applied": len(valid_items),
        "unmapped_loan_numbers": unknown[:50],
        "unknown_count": len(unknown),
        "errors": errors[:20],
    }


def alloc_upload(raw_bytes: bytes, filename: str, username: str, note: str = "") -> dict:
    records = _parse_alloc_rows(raw_bytes, filename)
    return _apply_alloc_records(records, username, filename, note_override=note)


def alloc_assign_single(payload: dict, username: str) -> dict:
    raw_lns = payload.get("loan_numbers") or payload.get("loan_number") or ""
    if isinstance(raw_lns, list):
        lns = [str(x).strip() for x in raw_lns if str(x).strip()]
    else:
        lns = [x.strip() for x in re.split(r"[\s,;]+", str(raw_lns)) if x.strip()]
    if not lns:
        raise ValueError("loan_number is required")
    rows = [
        {
            "loan_number": ln,
            "alloc_type": payload.get("alloc_type") or "Self",
            "agency_name": payload.get("agency_name") or "",
            "agent_name": payload.get("agent_name") or "",
            "valid_from": payload.get("valid_from") or today_ist().isoformat(),
            "valid_to": payload.get("valid_to") or "",
            "note": payload.get("note") or "",
        }
        for ln in lns
    ]
    return _apply_alloc_records(rows, username, filename="manual_assign", note_override=payload.get("note") or "")
