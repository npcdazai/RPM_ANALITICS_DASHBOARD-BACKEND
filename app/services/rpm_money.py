"""RapidMoney Money, Standards & Commercial Rules analytics.

Covers four sidebar pages on real RapidMoney production tables (read-only) +
local PostgreSQL tables (`qcm.rpm_rules`, `qcm.rpm_expenses`):
  1. Revenue & expenses (`/rapidmoney/economics`)
  2. Forecast & planning (`/rapidmoney/forecast`)
  3. Standards           (`/rapidmoney/standards`)
  4. Commercial rules    (`/rapidmoney/rules`)

No borrower PII is selected or returned.
"""

from __future__ import annotations

import copy
import datetime as dt
import json
import math
import re
from typing import Any

from app.core.database import run_query, run_write, run_write_tx
from app.core.rpm_db import rpm_one, rpm_query
from app.services.rpm_analytics import DISBURSED_STATES, _pct

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
_RULES_ENSURED = False

LENDER_LIST = [
    "RULOANS FINANCIAL SERVICES P LTD",
    "FINTREE FINANCE PRIVATE LIMITED",
    "EMKAY CONSULTANTS LIMITED",
]

STANDARDS_SPEC = [
    ("signup_to_af", "Workflow → AF paid %", "higher"),
    ("af_to_disb", "AF paid → Disbursed %", "higher"),
    ("signup_to_disb", "Workflow → Disbursed %", "higher"),
    ("sent_to_disb", "Approved loan → Disbursed %", "higher"),
    ("rej_rate", "Workflow rejection rate %", "lower"),
    ("coll_pct", "Collection % (due cohort)", "higher"),
    ("ontime_pct", "Paid on / before due date %", "higher"),
    ("npa_pct", "NPA % of disbursed book (90+ DPD)", "lower"),
    ("api_success", "Lender API success % (7d)", "higher"),
]

DEFAULT_RULES: dict[str, Any] = {
    "gst_pct": 18.0,
    "partner_payout_days": 15,
    "direct_channels": ["direct", "organic", "unknown"],
    "af_share": [
        {"channel": "*", "share_pct": 50.0, "window_days": 30, "effective_from": "2026-01-01"},
    ],
    "lenders": [
        {"lender": "RULOANS FINANCIAL SERVICES P LTD", "client_share_pct": 2.25, "effective_from": "2026-01-01", "settle_days": 7},
        {"lender": "FINTREE FINANCE PRIVATE LIMITED", "client_share_pct": 3.5, "effective_from": "2026-01-01", "settle_days": 14},
        {"lender": "EMKAY CONSULTANTS LIMITED", "client_share_pct": 2.5, "effective_from": "2026-01-01", "settle_days": 14},
    ],
    "gst": {
        "rate_pct": 18.0,
        "interest_classification": "TAXABLE_SERVICE",
        "lenders": [
            {"lender": "RULOANS FINANCIAL SERVICES P LTD", "af_mode": "direct", "pf_share_pct": 12.5, "interest_share_pct": 1.0},
            {"lender": "FINTREE FINANCE PRIVATE LIMITED", "af_mode": "via_lender", "pf_share_pct": 11.5, "interest_share_pct": 1.17},
            {"lender": "EMKAY CONSULTANTS LIMITED", "af_mode": "direct", "pf_share_pct": 12.0, "interest_share_pct": 1.0},
        ],
    },
    # Per-lender disbursal ceilings. Nothing in RapidMoney's database records
    # what a lender has agreed to fund -- that is a commercial arrangement, not
    # a system fact -- so it is configured here and compared against actuals.
    # 0 means "no ceiling agreed yet" and the page reports it as unset rather
    # than as a breach.
    "lender_limits": [
        {"lender": "RULOANS FINANCIAL SERVICES P LTD", "limit": 0.0, "effective_from": "2026-01-01"},
        {"lender": "FINTREE FINANCE PRIVATE LIMITED", "limit": 0.0, "effective_from": "2026-01-01"},
        {"lender": "EMKAY CONSULTANTS LIMITED", "limit": 0.0, "effective_from": "2026-01-01"},
    ],
    "charges_share": [
        {"lender": "RULOANS FINANCIAL SERVICES P LTD", "charge_type": "bounce", "rpm_share_pct": 100.0, "effective_from": "2026-01-01"},
        {"lender": "RULOANS FINANCIAL SERVICES P LTD", "charge_type": "penal", "rpm_share_pct": 100.0, "effective_from": "2026-01-01"},
        {"lender": "FINTREE FINANCE PRIVATE LIMITED", "charge_type": "bounce", "rpm_share_pct": 0.0, "effective_from": "2026-01-01"},
        {"lender": "FINTREE FINANCE PRIVATE LIMITED", "charge_type": "penal", "rpm_share_pct": 100.0, "effective_from": "2026-01-01"},
        {"lender": "EMKAY CONSULTANTS LIMITED", "charge_type": "bounce", "rpm_share_pct": 100.0, "effective_from": "2026-01-01"},
        {"lender": "EMKAY CONSULTANTS LIMITED", "charge_type": "penal", "rpm_share_pct": 100.0, "effective_from": "2026-01-01"},
    ],
    "costs": {
        "per_signup": 0.0,
        "per_af": 0.0,
        "per_disbursal": 0.0,
        "overhead_per_month": 0.0,
    },
    "standards": {
        "signup_to_af": {"direction": "higher", "value": 25.0},
        "af_to_disb": {"direction": "higher", "value": 30.0},
        "signup_to_disb": {"direction": "higher", "value": 8.0},
        "sent_to_disb": {"direction": "higher", "value": 75.0},
        "rej_rate": {"direction": "lower", "value": 30.0},
        "coll_pct": {"direction": "higher", "value": 85.0},
        "ontime_pct": {"direction": "higher", "value": 70.0},
        "npa_pct": {"direction": "lower", "value": 5.0},
        "api_success": {"direction": "higher", "value": 90.0},
    },
}


def today_ist() -> dt.date:
    return dt.datetime.now(IST).date()


def now_ist() -> dt.datetime:
    return dt.datetime.now(IST)


def _d(val: str | dt.date | None, fallback: dt.date) -> dt.date:
    if val is None or val == "":
        return fallback
    if isinstance(val, dt.date) and not isinstance(val, dt.datetime):
        return val
    return dt.date.fromisoformat(str(val)[:10])


def _f(v) -> float:
    return float(v or 0)


def _i(v) -> int:
    return int(v or 0)


def _ensure_tables() -> None:
    global _RULES_ENSURED
    if _RULES_ENSURED:
        return

    def _tx(cur):
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS qcm.rpm_rules (
                id          BIGSERIAL PRIMARY KEY,
                saved_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                saved_by    TEXT NOT NULL DEFAULT 'system',
                note        TEXT NOT NULL DEFAULT '',
                rules       JSONB NOT NULL
            );
            CREATE TABLE IF NOT EXISTS qcm.rpm_expenses (
                id          BIGSERIAL PRIMARY KEY,
                day         DATE NOT NULL,
                category    TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                amount      NUMERIC(14,2) NOT NULL DEFAULT 0,
                created_by  TEXT NOT NULL DEFAULT '',
                created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            CREATE INDEX IF NOT EXISTS idx_rpm_exp_day ON qcm.rpm_expenses (day DESC, id DESC);
            """
        )
        cur.execute("SELECT COUNT(*) AS n FROM qcm.rpm_rules")
        row = cur.fetchone()
        cnt = row[0] if isinstance(row, tuple) else row["n"]
        if cnt == 0:
            cur.execute(
                "INSERT INTO qcm.rpm_rules (saved_by, note, rules) VALUES (%s, %s, %s::jsonb)",
                ("seed", "Initial RapidMoney commercial rules & benchmark standards", json.dumps(DEFAULT_RULES)),
            )

    run_write_tx(_tx)
    _RULES_ENSURED = True


def current_rules() -> dict[str, Any]:
    _ensure_tables()
    rows = run_query(
        """
        SELECT id, saved_at AT TIME ZONE 'Asia/Kolkata' AS saved_at_ist, saved_by, note, rules
        FROM qcm.rpm_rules
        ORDER BY id DESC
        LIMIT 1
        """
    )
    if not rows:
        merged = copy.deepcopy(DEFAULT_RULES)
        merged["_version"] = 0
        merged["_saved_at"] = None
        merged["_saved_by"] = "default"
        return merged
    row = rows[0]
    raw = row["rules"] if isinstance(row["rules"], dict) else json.loads(row["rules"])
    merged = copy.deepcopy(DEFAULT_RULES)
    merged.update(raw)
    merged["_version"] = int(row["id"])
    merged["_saved_at"] = str(row["saved_at_ist"])[:19]
    merged["_saved_by"] = row["saved_by"]
    merged["_note"] = row["note"]
    return merged


def rules_history(limit: int = 25) -> list[dict]:
    _ensure_tables()
    rows = run_query(
        """
        SELECT id, saved_at AT TIME ZONE 'Asia/Kolkata' AS saved_at_ist, saved_by, note
        FROM qcm.rpm_rules
        ORDER BY id DESC
        LIMIT %s
        """,
        (limit,),
    )
    return [
        {"version": int(r["id"]), "saved_at": str(r["saved_at_ist"])[:19], "saved_by": r["saved_by"], "note": r["note"]}
        for r in rows
    ]


def _validate_rules(rules: dict) -> dict:
    clean = copy.deepcopy(DEFAULT_RULES)
    for key in ("gst_pct", "partner_payout_days", "direct_channels", "af_share", "lenders", "gst", "charges_share", "costs", "standards", "lender_limits"):
        if key in rules and rules[key] is not None:
            clean[key] = rules[key]

    gst_pct = float(clean.get("gst_pct", 18.0))
    if not (0 <= gst_pct <= 40):
        raise ValueError("gst_pct must be between 0 and 40")
    clean["gst_pct"] = round(gst_pct, 2)

    for row in clean.get("af_share") or []:
        sp = float(row.get("share_pct", 0))
        if not (0 <= sp <= 100):
            raise ValueError(f"AF share_pct must be 0–100 (got {sp})")
        row["share_pct"] = round(sp, 2)
        row["window_days"] = max(1, int(row.get("window_days") or 30))
        row["channel"] = (row.get("channel") or "*").strip() or "*"
        row["effective_from"] = (row.get("effective_from") or "2026-01-01")[:10]

    for row in clean.get("lenders") or []:
        cs = float(row.get("client_share_pct", 0))
        if not (0 <= cs <= 25):
            raise ValueError(f"Lender client_share_pct must be 0–25 (got {cs})")
        row["client_share_pct"] = round(cs, 3)
        row["settle_days"] = max(0, int(row.get("settle_days") or 7))
        row["lender"] = (row.get("lender") or "").strip()
        row["effective_from"] = (row.get("effective_from") or "2026-01-01")[:10]

    for row in clean.get("lender_limits") or []:
        lim = float(row.get("limit") or 0)
        if lim < 0:
            raise ValueError(f"Lender limit cannot be negative (got {lim})")
        row["limit"] = round(lim, 2)
        row["lender"] = (row.get("lender") or "").strip()
        row["effective_from"] = (row.get("effective_from") or "2026-01-01")[:10]

    for row in clean.get("charges_share") or []:
        rs = float(row.get("rpm_share_pct", 100))
        if not (0 <= rs <= 100):
            raise ValueError(f"Charges rpm_share_pct must be 0–100 (got {rs})")
        row["rpm_share_pct"] = round(rs, 2)
        row["charge_type"] = "bounce" if str(row.get("charge_type")).lower() == "bounce" else "penal"
        row["lender"] = (row.get("lender") or "").strip()
        row["effective_from"] = (row.get("effective_from") or "2026-01-01")[:10]

    gst_obj = clean.get("gst") or {}
    gst_obj["rate_pct"] = float(gst_obj.get("rate_pct", clean["gst_pct"]))
    for row in gst_obj.get("lenders") or []:
        pf = float(row.get("pf_share_pct", 0))
        intr = float(row.get("interest_share_pct", 0))
        if not (0 <= pf <= 25) or not (0 <= intr <= 10):
            raise ValueError("Invalid PF / interest share percentage")
        row["pf_share_pct"] = round(pf, 2)
        row["interest_share_pct"] = round(intr, 3)
        row["af_mode"] = "via_lender" if row.get("af_mode") == "via_lender" else "direct"
    clean["gst"] = gst_obj

    cst = clean.get("costs") or {}
    for ck in ("per_signup", "per_af", "per_disbursal", "overhead_per_month"):
        cst[ck] = max(0.0, round(float(cst.get(ck) or 0.0), 2))
    clean["costs"] = cst

    st = clean.get("standards") or {}
    for k, _, default_dir in STANDARDS_SPEC:
        cur_s = st.get(k) or {}
        val = cur_s.get("value")
        st[k] = {
            "direction": "lower" if cur_s.get("direction", default_dir) == "lower" else "higher",
            "value": round(float(val), 2) if val not in (None, "") else None,
        }
    clean["standards"] = st
    return clean


def save_rules(payload_rules: dict, username: str, note: str = "") -> dict:
    _ensure_tables()
    clean = _validate_rules(payload_rules)
    run_write(
        "INSERT INTO qcm.rpm_rules (saved_by, note, rules) VALUES (%s, %s, %s::jsonb)",
        (username, (note or "Updated commercial rules")[:240], json.dumps(clean)),
    )
    return rules_page()


def rules_page() -> dict:
    cur = current_rules()
    editable = {k: v for k, v in cur.items() if not k.startswith("_")}
    return {
        "rules": editable,
        "version": cur.get("_version"),
        "saved_at": cur.get("_saved_at"),
        "saved_by": cur.get("_saved_by"),
        "note": cur.get("_note", ""),
        "history": rules_history(),
        "lenders_known": LENDER_LIST,
    }


def _pick_effective(rows: list[dict], day: dt.date | None, key_fn, default_row: dict | None = None):
    d_s = day.isoformat() if day else "9999-12-31"
    cands = [r for r in rows if key_fn(r) and str(r.get("effective_from") or "1900-01-01") <= d_s]
    if not cands:
        return default_row
    cands.sort(key=lambda r: str(r.get("effective_from") or "1900-01-01"), reverse=True)
    return cands[0]


# ===========================================================================
# PAGE 1 — REVENUE & EXPENSES (/rapidmoney/economics)
# ===========================================================================

def _expenses_rows(d0: dt.date, d1: dt.date) -> list[dict]:
    _ensure_tables()
    rows = run_query(
        """
        SELECT id, day, category, description, amount::float8 AS amount, created_by,
               created_at AT TIME ZONE 'Asia/Kolkata' AS created_at_ist
        FROM qcm.rpm_expenses
        WHERE day BETWEEN %(d0)s AND %(d1)s
        ORDER BY day DESC, id DESC
        """,
        {"d0": d0, "d1": d1},
    )
    return [
        {
            "id": int(r["id"]),
            "day": str(r["day"]),
            "category": r["category"],
            "description": r["description"],
            "amount": round(_f(r["amount"]), 2),
            "created_by": r["created_by"],
            "created_at": str(r["created_at_ist"])[:19],
        }
        for r in rows
    ]


def add_expense(day: str, category: str, description: str, amount: float, username: str) -> dict:
    _ensure_tables()
    cat = (category or "").strip()
    if not cat:
        raise ValueError("category is required")
    amt = float(amount)
    if amt < 0:
        raise ValueError("amount must be >= 0")
    d = dt.date.fromisoformat(str(day)[:10])
    run_write(
        "INSERT INTO qcm.rpm_expenses (day, category, description, amount, created_by) VALUES (%s, %s, %s, %s, %s)",
        (d, cat[:80], (description or "").strip()[:300], round(amt, 2), username),
    )
    return {"day": str(d), "category": cat[:80], "amount": round(amt, 2)}


def delete_expense(exp_id: int) -> int:
    _ensure_tables()
    return run_write("DELETE FROM qcm.rpm_expenses WHERE id = %s", (int(exp_id),))


def economics_overview(d0: str | None = None, d1: str | None = None, lender: str | None = None) -> dict:
    td = today_ist()
    d1_d = _d(d1, td)
    d0_d = _d(d0, d1_d.replace(day=1))
    if d0_d > d1_d:
        d0_d, d1_d = d1_d, d0_d
    lend = lender or None
    rules = current_rules()

    gst_cfg = rules.get("gst") or DEFAULT_RULES["gst"]
    gst_rate = float(gst_cfg.get("rate_pct", rules.get("gst_pct", 18.0)))
    k_gst = 1.0 + gst_rate / 100.0
    taxable_int = gst_cfg.get("interest_classification", "TAXABLE_SERVICE") == "TAXABLE_SERVICE"
    gst_terms = {r["lender"]: r for r in gst_cfg.get("lenders") or []}
    direct_ch = {str(c).strip().lower() for c in (rules.get("direct_channels") or [])}

    # 1. Workflows count in window (for per-signup variable cost)
    wf_row = rpm_one(
        """
        SELECT COUNT(*) AS n
        FROM rapidmoney_workflows_table w
        WHERE w.workflow_started_at >= %(d0)s::date
          AND w.workflow_started_at < %(d1)s::date + 1
          AND (%(lender)s IS NULL OR w.lender_name = %(lender)s)
        """,
        {"d0": d0_d, "d1": d1_d, "lender": lend},
    ) or {}
    signups_n = _i(wf_row.get("n"))

    # 2. Assessment fees in window (aggregated by day, lender, sourcing, and within-window check)
    af_rows = rpm_query(
        """
        SELECT
            af.date::date AS day,
            COALESCE(af.lender_name, af.journey_start_lender, '(unassigned)') AS lender,
            COALESCE(NULLIF(TRIM(af.sourcing), ''), 'unknown') AS channel,
            COUNT(*) AS af_n,
            COALESCE(SUM(af.payable_amount), 0)::numeric AS af_amt
        FROM rapidmoney_assessment_fee_report af
        WHERE af.date::date BETWEEN %(d0)s AND %(d1)s
          AND (%(lender)s IS NULL OR COALESCE(af.lender_name, af.journey_start_lender) = %(lender)s)
        GROUP BY 1, 2, 3
        """,
        {"d0": d0_d, "d1": d1_d, "lender": lend},
    )

    # Top AF price tiers in range (for the customer-to-revenue unit breakdown table)
    af_prices = rpm_query(
        """
        SELECT ROUND(payable_amount)::numeric AS price, COUNT(*) AS n
        FROM rapidmoney_assessment_fee_report
        WHERE date::date BETWEEN %(d0)s AND %(d1)s
          AND (%(lender)s IS NULL OR COALESCE(lender_name, journey_start_lender) = %(lender)s)
        GROUP BY 1
        ORDER BY 2 DESC
        LIMIT 4
        """,
        {"d0": d0_d, "d1": d1_d, "lender": lend},
    )

    # 3. Disbursals, principal, actual PF & interest by day and lender
    disb_rows = rpm_query(
        """
        SELECT
            COALESCE(l.approved_at, l.created_at)::date AS day,
            COALESCE(l.lender_name, 'Unknown') AS lender,
            COUNT(*) AS loans,
            COALESCE(SUM(lt.principal_amount), 0)::numeric AS principal_amt,
            COALESCE(SUM(lt.processing_fee), 0)::numeric AS actual_pf,
            COALESCE(SUM(lt.gst_amount), 0)::numeric AS actual_pf_gst,
            COALESCE(SUM(lt.interest_amount), 0)::numeric AS actual_interest
        FROM rapidmoney_loans_table l
        LEFT JOIN rapidmoney_loan_terms_table lt ON lt.loan_id = l.loan_id
        WHERE l.status IN ('active', 'overdue', 'closed')
          AND COALESCE(l.approved_at, l.created_at) >= %(d0)s::date
          AND COALESCE(l.approved_at, l.created_at) < %(d1)s::date + 1
          AND (%(lender)s IS NULL OR l.lender_name = %(lender)s)
        GROUP BY 1, 2
        """,
        {"d0": d0_d, "d1": d1_d, "lender": lend},
    )

    # 4. Collected overdue charges (bounce + penal) in window
    chg_rows = rpm_query(
        """
        WITH paid_loans AS (
            SELECT
                l.lender_name AS lender,
                COALESCE(l.last_repayment_date::date, l.closed_at::date) AS pay_day,
                COALESCE(lt.emi_amount, 0)::numeric AS emi,
                COALESCE(l.total_repaid, 0)::numeric AS total_repaid,
                COALESCE(NULLIF((l.charges->'overdue'->>'bounce_charge'), '')::numeric, 0) AS b_chg,
                COALESCE(NULLIF((l.charges->'overdue'->>'penal_charge'), '')::numeric, 0) AS p_chg,
                COALESCE(NULLIF((l.charges->'overdue'->>'total_charges'), '')::numeric, 0) AS tot_chg
            FROM rapidmoney_loans_table l
            LEFT JOIN rapidmoney_loan_terms_table lt ON lt.loan_id = l.loan_id
            WHERE l.status IN ('closed', 'overdue')
              AND COALESCE(l.total_repaid, 0) > COALESCE(lt.emi_amount, 0)
              AND COALESCE(l.last_repayment_date::date, l.closed_at::date) BETWEEN %(d0)s AND %(d1)s
              AND (%(lender)s IS NULL OR l.lender_name = %(lender)s)
        )
        SELECT
            lender,
            pay_day,
            COUNT(*) AS chg_loans,
            COALESCE(SUM(GREATEST(0, total_repaid - emi)), 0) AS over_amt,
            COALESCE(SUM(
                CASE WHEN (b_chg + p_chg) > 0 THEN
                    LEAST(GREATEST(0, total_repaid - emi), b_chg + p_chg) * b_chg / (b_chg + p_chg)
                ELSE 0 END
            ), 0) AS bounce_coll,
            COALESCE(SUM(
                CASE WHEN (b_chg + p_chg) > 0 THEN
                    LEAST(GREATEST(0, total_repaid - emi), b_chg + p_chg) * p_chg / (b_chg + p_chg)
                ELSE LEAST(GREATEST(0, total_repaid - emi), tot_chg) END
            ), 0) AS penal_coll
        FROM paid_loans
        GROUP BY 1, 2
        """,
        {"d0": d0_d, "d1": d1_d, "lender": lend},
    )

    # Aggregate AF & Partner share
    lender_acc = {}
    daily_acc = {}

    def _dnode(day: dt.date):
        ks = day.isoformat()
        return daily_acc.setdefault(ks, {"date": ks, "af_gross": 0.0, "commission_gross": 0.0, "charges_gross": 0.0, "partner_share": 0.0, "expenses": 0.0})

    def _lnode(ln: str):
        return lender_acc.setdefault(ln, {
            "lender": ln, "af_n": 0, "af_customer": 0.0, "partner_share": 0.0,
            "loans": 0, "loan_amt": 0.0, "actual_pf": 0.0, "actual_interest": 0.0,
            "pf_gross": 0.0, "int_gross": 0.0, "client_comm_gross": 0.0,
        })

    af_share_rules = rules.get("af_share") or []
    for r in af_rows:
        day = r["day"]
        ln = r["lender"]
        ch = str(r["channel"] or "unknown").lower()
        cnt = _i(r["af_n"])
        amt = _f(r["af_amt"])

        # Partner AF share
        ps = 0.0
        if ch not in direct_ch:
            rule = _pick_effective(af_share_rules, day, lambda x: str(x.get("channel", "")).lower() == ch)
            if rule is None:
                rule = _pick_effective(af_share_rules, day, lambda x: x.get("channel") == "*")
            if rule:
                ps = amt * float(rule.get("share_pct") or 0) / 100.0

        node = _lnode(ln)
        node["af_n"] += cnt
        node["af_customer"] += amt
        node["partner_share"] += ps

        dn = _dnode(day)
        dn["af_gross"] += amt
        dn["partner_share"] += ps

    lender_comm_rules = rules.get("lenders") or []
    for r in disb_rows:
        day = r["day"]
        ln = r["lender"]
        cnt = _i(r["loans"])
        prin = _f(r["principal_amt"])
        node = _lnode(ln)
        node["loans"] += cnt
        node["loan_amt"] += prin
        node["actual_pf"] += _f(r["actual_pf"])
        node["actual_interest"] += _f(r["actual_interest"])

        # Lender commission & PF/interest sharing per rule
        lr = _pick_effective(lender_comm_rules, day, lambda x: x.get("lender") == ln)
        client_pct = float(lr.get("client_share_pct") or 0) if lr else 0.0
        # Client pays PF minus lender share, plus configured GST pf/int percentages on principal
        gt = gst_terms.get(ln) or {"af_mode": "direct", "pf_share_pct": 12.0, "interest_share_pct": 1.0}
        pf_g = prin * float(gt["pf_share_pct"]) / 100.0
        int_g = prin * float(gt["interest_share_pct"]) / 100.0
        comm_g = pf_g + int_g
        node["pf_gross"] += pf_g
        node["int_gross"] += int_g
        node["client_comm_gross"] += prin * client_pct / 100.0

        dn = _dnode(day)
        dn["commission_gross"] += comm_g

    # Charges split by lender
    chg_lender_map = {}
    chg_rules = rules.get("charges_share") or []
    for r in chg_rows:
        ln = r["lender"] or "Unknown"
        day = r["pay_day"]
        bc = _f(r["bounce_coll"])
        pc = _f(r["penal_coll"])
        ov = _f(r["over_amt"])

        rb = _pick_effective(chg_rules, day, lambda x: x.get("lender") == ln and x.get("charge_type") == "bounce")
        rp = _pick_effective(chg_rules, day, lambda x: x.get("lender") == ln and x.get("charge_type") == "penal")
        qb = float(rb["rpm_share_pct"]) / 100.0 if rb else 1.0
        qp = float(rp["rpm_share_pct"]) / 100.0 if rp else 1.0

        rpm_b = bc * qb
        rpm_p = pc * qp
        rpm_g = rpm_b + rpm_p
        cn = chg_lender_map.setdefault(ln, {
            "lender": ln, "loans": 0, "collected": 0.0, "bounce": 0.0, "penal": 0.0,
            "lender_share": 0.0, "rpm_gross": 0.0, "rpm_rev": 0.0, "rpm_gst": 0.0,
        })
        cn["loans"] += _i(r["chg_loans"])
        cn["bounce"] += bc
        cn["penal"] += pc
        cn["collected"] += bc + pc
        cn["lender_share"] += (bc - rpm_b) + (pc - rpm_p)
        cn["rpm_gross"] += rpm_g
        rev_g = rpm_g / k_gst
        cn["rpm_rev"] += rev_g
        cn["rpm_gst"] += rpm_g - rev_g
        if day:
            _dnode(day)["charges_gross"] += rpm_g

    # Format GST & revenue by lender table
    gst_table = []
    tot_af_cust = 0.0
    tot_af_gross = 0.0
    tot_af_rev = 0.0
    tot_pf_gross = 0.0
    tot_pf_rev = 0.0
    tot_int_gross = 0.0
    tot_int_rev = 0.0
    tot_partner_share = 0.0
    tot_actual_pf = 0.0
    tot_loans = 0
    tot_loan_amt = 0.0
    tot_af_n = 0

    for ln, n in sorted(lender_acc.items(), key=lambda kv: -(kv[1]["af_customer"] + kv[1]["loan_amt"])):
        gt = gst_terms.get(ln) or {"af_mode": "direct", "pf_share_pct": 12.0, "interest_share_pct": 1.0}
        af_g = n["af_customer"] if gt["af_mode"] == "direct" else (n["af_customer"] / k_gst)
        af_rev = af_g / k_gst
        af_gst = af_g - af_rev
        pf_rev = n["pf_gross"] / k_gst
        pf_gst = n["pf_gross"] - pf_rev
        int_rev = (n["int_gross"] / k_gst) if taxable_int else n["int_gross"]
        int_gst = (n["int_gross"] - int_rev) if taxable_int else 0.0
        net_rev = af_rev + pf_rev + int_rev
        gst_amt = af_gst + pf_gst + int_gst

        tot_af_cust += n["af_customer"]
        tot_af_gross += af_g
        tot_af_rev += af_rev
        tot_pf_gross += n["pf_gross"]
        tot_pf_rev += pf_rev
        tot_int_gross += n["int_gross"]
        tot_int_rev += int_rev
        tot_partner_share += n["partner_share"]
        tot_actual_pf += n["actual_pf"]
        tot_loans += n["loans"]
        tot_loan_amt += n["loan_amt"]
        tot_af_n += n["af_n"]

        gst_table.append({
            "lender": ln,
            "af_mode": "Direct" if gt["af_mode"] == "direct" else "Via lender (ex-GST)",
            "af_n": n["af_n"],
            "af_customer": round(n["af_customer"], 2),
            "af_gross": round(af_g, 2),
            "af_rev": round(af_rev, 2),
            "loans": n["loans"],
            "loan_amt": round(n["loan_amt"], 2),
            "actual_pf": round(n["actual_pf"], 2),
            "pf_rev": round(pf_rev, 2),
            "int_rev": round(int_rev, 2),
            "gst": round(gst_amt, 2),
            "net_rev": round(net_rev, 2),
            "gross_total": round(af_g + n["pf_gross"] + n["int_gross"], 2),
        })

    # Expenses & variable unit costs
    exp_rows = _expenses_rows(d0_d, d1_d)
    manual_exp_total = sum(e["amount"] for e in exp_rows)
    for e in exp_rows:
        ed = dt.date.fromisoformat(e["day"])
        _dnode(ed)["expenses"] += e["amount"]

    cst = rules.get("costs") or {}
    days_n = max(1, (d1_d - d0_d).days + 1)
    var_cost = (
        signups_n * float(cst.get("per_signup") or 0.0)
        + tot_af_n * float(cst.get("per_af") or 0.0)
        + tot_loans * float(cst.get("per_disbursal") or 0.0)
    )
    prorated_overhead = float(cst.get("overhead_per_month") or 0.0) * (days_n / 30.0)
    total_costs = tot_partner_share + var_cost + manual_exp_total + prorated_overhead

    tot_chg_rev = sum(c["rpm_rev"] for c in chg_lender_map.values())
    tot_chg_gross = sum(c["rpm_gross"] for c in chg_lender_map.values())
    tot_net_rev = tot_af_rev + tot_pf_rev + tot_int_rev + tot_chg_rev
    tot_gross_rev = tot_af_gross + tot_pf_gross + tot_int_gross + tot_chg_gross
    tot_gst = tot_gross_rev - tot_net_rev
    contribution = tot_net_rev - total_costs

    daily_series = []
    for k in sorted(daily_acc):
        dn = daily_acc[k]
        gross_d = dn["af_gross"] + dn["commission_gross"] + dn["charges_gross"]
        net_d = gross_d / k_gst
        cost_d = dn["partner_share"] + dn["expenses"]
        daily_series.append({
            "date": dn["date"],
            "af_gross": round(dn["af_gross"], 2),
            "commission_gross": round(dn["commission_gross"], 2),
            "charges_gross": round(dn["charges_gross"], 2),
            "net_revenue": round(net_d, 2),
            "partner_share": round(dn["partner_share"], 2),
            "manual_expenses": round(dn["expenses"], 2),
            "contribution": round(net_d - cost_d, 2),
        })

    # Expense breakdown by category
    cat_map = {}
    for e in exp_rows:
        cat_map[e["category"]] = round(cat_map.get(e["category"], 0.0) + e["amount"], 2)

    return {
        "from": d0_d.isoformat(),
        "to": d1_d.isoformat(),
        "lender": lend,
        "gst_rate_pct": gst_rate,
        "summary": {
            "workflows": signups_n,
            "af_payments": tot_af_n,
            "af_customer_paid": round(tot_af_cust, 2),
            "af_net_revenue": round(tot_af_rev, 2),
            "disbursed_loans": tot_loans,
            "principal_disbursed": round(tot_loan_amt, 2),
            "actual_processing_fee": round(tot_actual_pf, 2),
            "pf_net_revenue": round(tot_pf_rev, 2),
            "int_net_revenue": round(tot_int_rev, 2),
            "charges_collected_gross": round(tot_chg_gross, 2),
            "charges_net_revenue": round(tot_chg_rev, 2),
            "total_gross_revenue": round(tot_gross_rev, 2),
            "total_gst": round(tot_gst, 2),
            "total_net_revenue": round(tot_net_rev, 2),
            "partner_payouts": round(tot_partner_share, 2),
            "variable_costs": round(var_cost, 2),
            "manual_expenses": round(manual_exp_total, 2),
            "prorated_overhead": round(prorated_overhead, 2),
            "total_costs": round(total_costs, 2),
            "net_contribution": round(contribution, 2),
            "contribution_margin_pct": _pct(contribution, tot_net_rev),
        },
        "af_price_tiers": [{"price": _f(r["price"]), "count": _i(r["n"])} for r in af_prices],
        "gst_by_lender": gst_table,
        "charges_by_lender": [
            {k: (round(v, 2) if isinstance(v, float) else v) for k, v in row.items()}
            for row in sorted(chg_lender_map.values(), key=lambda x: -x["rpm_gross"])
        ],
        "daily_series": daily_series,
        "expenses": exp_rows,
        "expense_categories": [{"category": k, "amount": v} for k, v in sorted(cat_map.items(), key=lambda x: -x[1])],
        "rules_version": rules.get("_version"),
    }


# ===========================================================================
# PAGE 2 — FORECAST & PLANNING (/rapidmoney/forecast)
# ===========================================================================

def _bincount_lag(counts: dict[int, int], mat: int, denom: int) -> list[float]:
    out = [0.0] * 61
    for k, n in counts.items():
        if 0 <= k < mat and k <= 60:
            out[k] += n
    return [x / max(denom, 1) for x in out]


def _cumsum(xs: list[float]) -> list[float]:
    out, s = [], 0.0
    for x in xs:
        s += x
        out.append(s)
    return out


def _convolve(series: list[float], lag: list[float], horizon: int) -> list[float]:
    return [sum(series[i] * lag[k - i] for i in range(k + 1) if k - i <= 60) for k in range(horizon)]


def _pipeline_proj(age_counts: dict[int, int], lag: list[float], cum: list[float], horizon: int) -> list[float]:
    out = [0.0] * horizon
    for age, cnt in age_counts.items():
        rem = 1.0 - (cum[age - 1] if age > 0 else 0.0)
        if rem <= 1e-6:
            continue
        for k in range(horizon):
            if age + k <= 60:
                out[k] += cnt * lag[age + k] / rem
    return out


def forecast_overview(
    lender: str | None = None,
    horizon: int = 14,
    supply_adj: float = 0.0,
    price_adj: float = 0.0,
) -> dict:
    now = now_ist()
    td = now.date()
    lend = lender or None
    H = max(3, min(int(horizon), 60))
    sup_mult = 1.0 + float(supply_adj) / 100.0
    price_mult = 1.0 + float(price_adj) / 100.0
    rules = current_rules()

    # Use fast indexed transaction bounds instead of seq-scanning workflows/AF view
    b_row = rpm_one(
        """
        SELECT MAX(completed_at)::date AS max_day
        FROM rapidmoney_transactions_table
        WHERE transaction_type = 'assessment_fee' AND status = 'completed'
        """,
        {},
    ) or {}
    min_day = dt.date(2025, 10, 26)
    anchor_day = b_row.get("max_day") or td
    hist_days = min(28, max(7, (anchor_day - min_day).days))
    hstart = anchor_day - dt.timedelta(days=hist_days - 1)
    mat = min(10, max(3, hist_days // 3))
    cutoff = anchor_day - dt.timedelta(days=mat)

    # Single scan of rapidmoney_workflows_table + user-level AF lag
    wf_agg = rpm_query(
        """
        WITH tx_af AS MATERIALIZED (
            SELECT
                user_id,
                completed_at::date AS af_date
            FROM rapidmoney_transactions_table
            WHERE transaction_type = 'assessment_fee'
              AND status = 'completed'
              AND completed_at >= %(hstart)s::date
              AND completed_at < %(end)s::date + 1
        ),
        wf AS (
            SELECT
                w.workflow_id,
                w.user_id,
                COALESCE(NULLIF(TRIM(w.source), ''), 'direct') AS src,
                w.workflow_started_at::date AS start_d,
                w.last_activity_at::date AS act_d,
                w.overall_status,
                w.current_step,
                w.lender_name,
                (EXTRACT(ISODOW FROM w.workflow_started_at)::int - 1) AS wd
            FROM rapidmoney_workflows_table w
            WHERE w.workflow_started_at >= %(hstart)s::date
              AND w.workflow_started_at < %(end)s::date + 1
              AND (%(lender)s IS NULL OR w.lender_name = %(lender)s)
        ),
        wf_af AS (
            SELECT
                w.workflow_id,
                w.start_d,
                MIN(t.af_date) AS af_date
            FROM wf w
            JOIN tx_af t ON t.user_id = w.user_id
              AND t.af_date >= w.start_d
              AND t.af_date <= w.start_d + %(mat)s
            WHERE w.start_d <= %(cutoff)s::date
            GROUP BY 1, 2
        )
        SELECT 'wd'::text AS kind, src, wd::int AS bucket,
               COUNT(*) AS n,
               COUNT(*) FILTER (WHERE start_d <= %(cutoff)s::date) AS mat_n
        FROM wf GROUP BY 2, 3
        UNION ALL
        SELECT 'lag_af'::text, NULL, LEAST(60, GREATEST(0, af_date - start_d))::int, COUNT(*), 0
        FROM wf_af
        GROUP BY 3
        UNION ALL
        SELECT 'pre'::text, NULL, LEAST(60, GREATEST(0, %(end)s::date - start_d))::int, COUNT(*), 0
        FROM wf
        WHERE overall_status = 'in_progress'
          AND current_step IN ('login_signup', 'personal_details', 'assessment_fee_payment')
          AND start_d >= %(end)s::date - 28
        GROUP BY 3
        UNION ALL
        SELECT 'post'::text, NULL, LEAST(60, GREATEST(0, %(end)s::date - COALESCE(act_d, start_d)))::int, COUNT(*), 0
        FROM wf
        WHERE overall_status = 'in_progress'
          AND current_step NOT IN ('login_signup', 'personal_details', 'assessment_fee_payment', 'disbursement')
          AND start_d >= %(end)s::date - 28
        GROUP BY 3
        """,
        {"hstart": hstart, "end": anchor_day, "cutoff": cutoff, "mat": mat, "lender": lend},
    )

    wd_counts = {}
    for i in range(hist_days):
        w = (hstart + dt.timedelta(days=i)).weekday()
        wd_counts[w] = wd_counts.get(w, 0) + 1

    src_base: dict[str, dict[int, float]] = {}
    wf_matured = 0
    af_lag_counts: dict[int, int] = {}
    pre_age: dict[int, int] = {}
    post_age: dict[int, int] = {}

    for r in wf_agg:
        k = r["kind"]
        b_i = int(r["bucket"] or 0)
        n = _i(r["n"])
        if k == "wd":
            src_base.setdefault(r["src"], {})[b_i] = n / max(wd_counts.get(b_i, 1), 1)
            wf_matured += _i(r["mat_n"])
        elif k == "lag_af":
            af_lag_counts[b_i] = af_lag_counts.get(b_i, 0) + n
        elif k == "pre":
            pre_age[b_i] = pre_age.get(b_i, 0) + n
        elif k == "post":
            post_age[b_i] = post_age.get(b_i, 0) + n

    # Fast indexed AF stats (last 14d ARPU) & AF->Disbursal lag via borrower_id
    avg_start = anchor_day - dt.timedelta(days=13)
    af_stats = rpm_one(
        """
        SELECT
            COUNT(*) FILTER (WHERE completed_at::date BETWEEN %(hstart)s AND %(cutoff)s) AS af_matured,
            COALESCE(AVG(amount) FILTER (WHERE completed_at::date BETWEEN %(avg0)s AND %(end)s), 85)::float8 AS avg_af
        FROM rapidmoney_transactions_table
        WHERE transaction_type = 'assessment_fee'
          AND status = 'completed'
          AND completed_at >= %(hstart)s::date
          AND completed_at < %(end)s::date + 1
        """,
        {"hstart": hstart, "cutoff": cutoff, "avg0": avg_start, "end": anchor_day},
    ) or {}
    af_matured = _i(af_stats.get("af_matured"))
    avg_af = float(af_stats.get("avg_af") or 85.0) * price_mult

    lag_disb_rows = rpm_query(
        """
        WITH tx_af AS MATERIALIZED (
            SELECT user_id, MIN(completed_at::date) AS af_date
            FROM rapidmoney_transactions_table
            WHERE transaction_type = 'assessment_fee'
              AND status = 'completed'
              AND completed_at >= %(hstart)s::date
              AND completed_at <= %(cutoff)s::date + 1
            GROUP BY 1
        )
        SELECT LEAST(60, GREATEST(0, (COALESCE(l.approved_at, l.created_at)::date - t.af_date)))::int AS d,
               COUNT(*) AS n
        FROM rapidmoney_loans_table l
        JOIN tx_af t ON t.user_id = l.borrower_id
        WHERE l.status IN ('active', 'overdue', 'closed')
          AND COALESCE(l.approved_at, l.created_at) >= %(hstart)s::date
          AND (%(lender)s IS NULL OR l.lender_name = %(lender)s)
          AND COALESCE(l.approved_at, l.created_at)::date BETWEEN t.af_date AND t.af_date + %(mat)s
        GROUP BY 1
        """,
        {"hstart": hstart, "cutoff": cutoff, "mat": mat, "lender": lend},
    )
    disb_lag_counts = {int(r["d"]): _i(r["n"]) for r in lag_disb_rows}

    lag_af = _bincount_lag(af_lag_counts, mat, max(wf_matured, 1))
    lag_disb = _bincount_lag(disb_lag_counts, mat, max(af_matured, 1))
    cum_af = _cumsum(lag_af)
    cum_disb = _cumsum(lag_disb)

    disb_avg_row = rpm_one(
        """
        SELECT
            COALESCE(AVG(lt.principal_amount), 8800)::float8 AS avg_ticket,
            COALESCE(AVG(lt.processing_fee + lt.interest_amount), 1500)::float8 AS avg_gross_yield
        FROM rapidmoney_loans_table l
        JOIN rapidmoney_loan_terms_table lt ON lt.loan_id = l.loan_id
        WHERE l.status IN ('active', 'overdue', 'closed')
          AND COALESCE(l.approved_at, l.created_at)::date BETWEEN %(d0)s AND %(d1)s
          AND (%(lender)s IS NULL OR l.lender_name = %(lender)s)
        """,
        {"d0": avg_start, "d1": anchor_day, "lender": lend},
    ) or {}
    avg_ticket = float(disb_avg_row.get("avg_ticket") or 8800.0)
    # Estimate net commission per disbursal from rule PF% + interest% on avg ticket, ex GST
    gst_k = 1.0 + float((rules.get("gst") or {}).get("rate_pct", 18.0)) / 100.0
    lenders_g = (rules.get("gst") or {}).get("lenders") or DEFAULT_RULES["gst"]["lenders"]
    avg_pf_pct = sum(float(x.get("pf_share_pct") or 12.0) for x in lenders_g) / max(len(lenders_g), 1)
    avg_int_pct = sum(float(x.get("interest_share_pct") or 1.0) for x in lenders_g) / max(len(lenders_g), 1)
    avg_comm = (avg_ticket * (avg_pf_pct + avg_int_pct) / 100.0) / gst_k

    days = [td + dt.timedelta(days=k) for k in range(H)]
    leads_daily = [0.0] * H
    source_proj = []
    for src, wd_map in src_base.items():
        vals = [wd_map.get(d.weekday(), 0.0) * sup_mult for d in days]
        leads_daily = [a + b for a, b in zip(leads_daily, vals)]
        source_proj.append({"source": src, "expected_leads": round(sum(vals), 1), "avg_per_day": round(sum(vals) / H, 1)})
    source_proj.sort(key=lambda x: -x["expected_leads"])

    af_new = _convolve(leads_daily, lag_af, H)
    af_old = _pipeline_proj(pre_age, lag_af, cum_af, H)
    af_tot = [a + b for a, b in zip(af_new, af_old)]

    disb_new = _convolve(af_tot, lag_disb, H)
    disb_old = _pipeline_proj(post_age, lag_disb, cum_disb, H)
    disb_tot = [a + b for a, b in zip(disb_new, disb_old)]

    star = [r for r in sorted(rules.get("af_share") or [], key=lambda x: x.get("effective_from", ""), reverse=True) if r.get("channel") == "*"]
    share_rate = float(star[0]["share_pct"]) / 100.0 if star else 0.5

    daily_forecast = []
    for k, dd in enumerate(days):
        af_amt = af_tot[k] * (avg_af / gst_k)
        ps = af_tot[k] * avg_af * share_rate
        comm = disb_tot[k] * avg_comm
        prin = disb_tot[k] * avg_ticket
        daily_forecast.append({
            "date": dd.isoformat(),
            "label": dd.strftime("%a %d %b"),
            "leads": round(leads_daily[k], 1),
            "af_new": round(af_new[k], 1),
            "af_pipeline": round(af_old[k], 1),
            "af_total": round(af_tot[k], 1),
            "af_net_amt": round(af_amt, 2),
            "partner_share": round(ps, 2),
            "disbursed": round(disb_tot[k], 1),
            "principal": round(prin, 2),
            "commission_net": round(comm, 2),
            "contribution": round(af_amt + comm - ps, 2),
        })

    tot_leads = sum(r["leads"] for r in daily_forecast)
    tot_af = sum(r["af_total"] for r in daily_forecast)
    tot_af_amt = sum(r["af_net_amt"] for r in daily_forecast)
    tot_disb = sum(r["disbursed"] for r in daily_forecast)
    tot_prin = sum(r["principal"] for r in daily_forecast)
    tot_comm = sum(r["commission_net"] for r in daily_forecast)
    tot_ps = sum(r["partner_share"] for r in daily_forecast)
    tot_contrib = sum(r["contribution"] for r in daily_forecast)

    scenarios = [
        {
            "scenario": label,
            "multiplier": mult,
            "leads": round(tot_leads * mult),
            "af_payments": round(tot_af * mult),
            "af_net_amt": round(tot_af_amt * mult, 2),
            "disbursed": round(tot_disb * mult),
            "principal": round(tot_prin * mult, 2),
            "contribution": round(tot_contrib * mult, 2),
        }
        for label, mult in [("−20% supply", 0.8), ("Base case", 1.0), ("+20% supply", 1.2)]
    ]

    return {
        "today_ist": td.isoformat(),
        "anchor_day": anchor_day.isoformat(),
        "horizon": H,
        "maturity_days": mat,
        "supply_adj": supply_adj,
        "price_adj": price_adj,
        "assumptions": {
            "avg_af_gross": round(avg_af, 2),
            "avg_ticket": round(avg_ticket, 2),
            "avg_commission_net": round(avg_comm, 2),
            "partner_af_share_pct": round(share_rate * 100, 2),
            "learned_af_rate_pct": round(100.0 * sum(lag_af), 2),
            "learned_disb_rate_pct": round(100.0 * sum(lag_disb), 2),
            "pipeline_pre_af": sum(pre_age.values()),
            "pipeline_post_af": sum(post_age.values()),
        },
        "summary": {
            "leads": round(tot_leads),
            "af_total": round(tot_af),
            "af_from_pipeline": round(sum(af_old)),
            "af_net_amt": round(tot_af_amt, 2),
            "disbursed": round(tot_disb),
            "principal": round(tot_prin, 2),
            "commission_net": round(tot_comm, 2),
            "partner_share": round(tot_ps, 2),
            "contribution": round(tot_contrib, 2),
        },
        "daily": daily_forecast,
        "scenarios": scenarios,
        "top_sources": source_proj[:12],
    }


# ===========================================================================
# PAGE 3 — STANDARDS (/rapidmoney/standards)
# ===========================================================================

def standards_actuals(d0: str | None = None, d1: str | None = None, lender: str | None = None) -> dict:
    td = today_ist()
    d1_d = _d(d1, td)
    d0_d = _d(d0, d1_d - dt.timedelta(days=29))
    if d0_d > d1_d:
        d0_d, d1_d = d1_d, d0_d
    lend = lender or None

    wf = rpm_one(
        """
        SELECT
            COUNT(*) AS starts,
            COUNT(*) FILTER (WHERE overall_status = 'rejected') AS rej
        FROM rapidmoney_workflows_table
        WHERE workflow_started_at >= %(d0)s::date
          AND workflow_started_at < %(d1)s::date + 1
          AND (%(lender)s IS NULL OR lender_name = %(lender)s)
        """,
        {"d0": d0_d, "d1": d1_d, "lender": lend},
    ) or {}

    if lend is None:
        af_n = _i((rpm_one(
            """
            SELECT COUNT(*) AS n
            FROM rapidmoney_transactions_table
            WHERE transaction_type = 'assessment_fee' AND status = 'completed'
              AND completed_at::date BETWEEN %(d0)s AND %(d1)s
            """,
            {"d0": d0_d, "d1": d1_d},
        ) or {}).get("n"))
    else:
        af_n = _i((rpm_one(
            """
            SELECT COUNT(*) AS n
            FROM rapidmoney_assessment_fee_report
            WHERE date::date BETWEEN %(d0)s AND %(d1)s
              AND COALESCE(lender_name, journey_start_lender) = %(lender)s
            """,
            {"d0": d0_d, "d1": d1_d, "lender": lend},
        ) or {}).get("n"))

    loans = rpm_one(
        """
        SELECT
            COUNT(*) AS total_apps,
            COUNT(*) FILTER (WHERE status <> 'rejected') AS approved_apps,
            COUNT(*) FILTER (WHERE status IN ('active', 'overdue', 'closed')) AS disbursed
        FROM rapidmoney_loans_table
        WHERE COALESCE(approved_at, created_at) >= %(d0)s::date
          AND COALESCE(approved_at, created_at) < %(d1)s::date + 1
          AND (%(lender)s IS NULL OR lender_name = %(lender)s)
        """,
        {"d0": d0_d, "d1": d1_d, "lender": lend},
    ) or {}

    coll = rpm_one(
        """
        SELECT
            COUNT(*) AS book_cnt,
            COUNT(*) FILTER (WHERE l.status <> 'closed' AND (%(td)s - l.due_date::date) >= 90) AS npa_cnt,
            COALESCE(SUM(lt.emi_amount) FILTER (WHERE l.due_date::date BETWEEN %(d0)s AND %(d1)s), 0)::numeric AS due_amt,
            COALESCE(SUM(LEAST(COALESCE(l.total_repaid, 0), COALESCE(lt.emi_amount, 0))) FILTER (WHERE l.due_date::date BETWEEN %(d0)s AND %(d1)s), 0)::numeric AS coll_amt,
            COUNT(*) FILTER (WHERE l.status = 'closed' AND l.last_repayment_date IS NOT NULL) AS paid_cnt,
            COUNT(*) FILTER (WHERE l.status = 'closed' AND l.last_repayment_date IS NOT NULL AND l.last_repayment_date::date <= l.due_date::date) AS ontime_cnt
        FROM rapidmoney_loans_table l
        LEFT JOIN rapidmoney_loan_terms_table lt ON lt.loan_id = l.loan_id
        WHERE l.status IN ('active', 'overdue', 'closed')
          AND l.due_date IS NOT NULL
          AND (%(lender)s IS NULL OR l.lender_name = %(lender)s)
        """,
        {"d0": d0_d, "d1": d1_d, "td": td, "lender": lend},
    ) or {}

    api_row = rpm_one(
        """
        SELECT COUNT(*) AS calls, COUNT(*) FILTER (WHERE is_success) AS ok
        FROM rapidmoney_lender_response_calls_table
        WHERE called_at >= %(api0)s::date
          AND called_at < %(api1)s::date + 1
        """,
        {"api0": td - dt.timedelta(days=6), "api1": td},
    ) or {}

    starts = _i(wf.get("starts"))
    rej = _i(wf.get("rej"))
    disb = _i(loans.get("disbursed"))
    app_ok = _i(loans.get("approved_apps"))

    return {
        "from": d0_d.isoformat(),
        "to": d1_d.isoformat(),
        "lender": lend,
        "actuals": {
            "signup_to_af": _pct(af_n, starts),
            "af_to_disb": _pct(disb, af_n),
            "signup_to_disb": _pct(disb, starts),
            "sent_to_disb": _pct(disb, app_ok),
            "rej_rate": _pct(rej, starts),
            "coll_pct": _pct(coll.get("coll_amt"), coll.get("due_amt")),
            "ontime_pct": _pct(coll.get("ontime_cnt"), coll.get("paid_cnt")),
            "npa_pct": _pct(coll.get("npa_cnt"), coll.get("book_cnt")),
            "api_success": _pct(api_row.get("ok"), api_row.get("calls")),
        },
    }


def standards_format(actual_payload: dict) -> dict:
    rules = current_rules()
    st_cfg = rules.get("standards") or {}
    actuals = actual_payload.get("actuals") or {}
    rows = []
    met_n = 0
    short_n = 0
    for key, label, default_dir in STANDARDS_SPEC:
        entry = st_cfg.get(key) or {}
        direction = "lower" if entry.get("direction", default_dir) == "lower" else "higher"
        std_val = entry.get("value")
        act = actuals.get(key)
        gap = round(act - float(std_val), 2) if (act is not None and std_val is not None) else None
        ok = None if (act is None or std_val is None) else (act >= float(std_val) if direction == "higher" else act <= float(std_val))
        if ok is True:
            met_n += 1
        elif ok is False:
            short_n += 1
        rows.append({
            "key": key,
            "label": label,
            "direction": direction,
            "direction_label": "Higher is better" if direction == "higher" else "Lower is better",
            "standard": float(std_val) if std_val is not None else None,
            "actual": act,
            "gap_pp": gap,
            "status": None if ok is None else ("met" if ok else "short"),
        })

    return {
        "from": actual_payload["from"],
        "to": actual_payload["to"],
        "lender": actual_payload["lender"],
        "summary": {"total": len(rows), "met": met_n, "short": short_n, "unconfigured": len(rows) - met_n - short_n},
        "rows": rows,
        "rules_version": rules.get("_version"),
    }


def standards_overview(d0: str | None = None, d1: str | None = None, lender: str | None = None) -> dict:
    return standards_format(standards_actuals(d0, d1, lender))


def save_standards(standards_map: dict, username: str, note: str = "") -> dict:
    _ensure_tables()
    cur = current_rules()
    editable = {k: v for k, v in cur.items() if not k.startswith("_")}
    merged_st = copy.deepcopy(editable.get("standards") or DEFAULT_RULES["standards"])
    known = {k for k, *_ in STANDARDS_SPEC}
    for k, v in standards_map.items():
        if k not in known:
            raise ValueError(f"Unknown standard key '{k}'")
        merged_st[k] = {
            "direction": "lower" if (v or {}).get("direction") == "lower" else "higher",
            "value": round(float(v["value"]), 2) if (v or {}).get("value") not in (None, "") else None,
        }
    editable["standards"] = merged_st
    clean = _validate_rules(editable)
    run_write(
        "INSERT INTO qcm.rpm_rules (saved_by, note, rules) VALUES (%s, %s, %s::jsonb)",
        (username, (note or "Updated benchmark standards")[:240], json.dumps(clean)),
    )
    return {"ok": True, "standards": clean["standards"]}


def lender_limits_page(d0=None, d1=None) -> dict:
    """How much of each lender's agreed limit is left for disbursal.

    The limit is a commercial arrangement, not a system fact: nothing in
    RapidMoney's database says what a lender has agreed to fund. It is
    configured in the rules store and compared here against money actually
    disbursed, so the page is only as current as the last time someone updated
    the rules -- which is why an unset limit is reported as unset rather than
    silently treated as zero headroom.

    Used is gross disbursed in the window, counted on disbursed_at, so it lines
    up with the Disbursals page rather than with applications.
    """
    from app.services.rpm_analytics import DISBURSED_STATES, _range, _params

    rules = current_rules()
    limits = {
        (r.get("lender") or "").strip(): r
        for r in (rules.get("lender_limits") or [])
        if (r.get("lender") or "").strip()
    }

    rows = rpm_query(f"""
        SELECT l.lender_name                              AS lender,
               COUNT(*)                                   AS disbursals,
               COALESCE(SUM(d.amount), 0)                 AS used,
               COALESCE(SUM(d.net_disbursed_amount), 0)   AS net
        FROM rapidmoney_loan_disbursement_table d
        JOIN rapidmoney_loans_table l ON l.loan_id = d.loan_id
        WHERE d.status = 'completed' AND l.status = ANY(%(disb)s)
          AND d.disbursed_at IS NOT NULL AND {_range('d.disbursed_at')}
        GROUP BY 1
        ORDER BY 3 DESC
    """, {**_params(d0, d1), "disb": list(DISBURSED_STATES)})

    out, total_limit, total_used = [], 0.0, 0.0
    seen = set()
    for r in rows:
        name = r["lender"] or "(unnamed)"
        seen.add(name)
        cfg = limits.get(name)
        limit = float((cfg or {}).get("limit") or 0)
        used = float(r["used"] or 0)
        total_used += used
        total_limit += limit
        out.append({
            "lender": name,
            "limit": limit if limit else None,
            "configured": bool(cfg) and limit > 0,
            "effective_from": (cfg or {}).get("effective_from"),
            "disbursals": int(r["disbursals"] or 0),
            "used": used,
            "net": float(r["net"] or 0),
            "headroom": round(limit - used, 2) if limit else None,
            "utilisation_pct": round(used / limit * 100, 1) if limit else None,
            "breached": bool(limit) and used > limit,
        })

    # A lender with a limit but no disbursals in the window still belongs on
    # the page: nothing drawn is a fact about the lender, not a missing row.
    for name, cfg in limits.items():
        if name in seen:
            continue
        limit = float(cfg.get("limit") or 0)
        total_limit += limit
        out.append({
            "lender": name, "limit": limit if limit else None,
            "configured": limit > 0, "effective_from": cfg.get("effective_from"),
            "disbursals": 0, "used": 0.0, "net": 0.0,
            "headroom": limit if limit else None,
            "utilisation_pct": 0.0 if limit else None, "breached": False,
        })

    out.sort(key=lambda x: (-(x["utilisation_pct"] or -1), -x["used"]))
    configured = [x for x in out if x["configured"]]
    return {
        "rows": out,
        "total_limit": total_limit,
        "total_used": total_used,
        "total_headroom": round(total_limit - total_used, 2) if total_limit else None,
        "utilisation_pct": round(total_used / total_limit * 100, 1) if total_limit else None,
        "configured_count": len(configured),
        "unconfigured_count": len(out) - len(configured),
        "breached_count": sum(1 for x in out if x["breached"]),
        "rules_version": rules.get("_version"),
    }
