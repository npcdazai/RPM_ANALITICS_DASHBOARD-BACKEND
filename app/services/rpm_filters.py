"""Centralized multi-dimensional filter engine & saved presets for RapidMoney BI.

Provides one canonical filter contract shared across Executive, Funnel Stage
Inspector, Lender Comparison, Cohorts, Data Explorer, and Export services:
  - Date window (naive IST timestamps via _range / _day_bounds) + compare_mode
  - Multi-select dimensions: lenders, sources, campaigns, mediums, stages,
    wf_statuses, loan_statuses, states (ISO/name canonicalized), emp_types,
    platforms
  - Scalar/range filters: disb_status, customer_type (new/returning),
    rejection_reason, loan_amt_min/max, tenure_min/max, inc_min/max
  - Local saved presets stored in `qcm.rpm_bi_presets`
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from app.core.database import run_query, run_write, run_write_tx
from app.core.rpm_db import rpm_query

JOURNEY_STEPS: tuple[tuple[str, str], ...] = (
    ("login_signup", "Sign-up"),
    ("personal_details", "Personal details"),
    ("assessment_fee_payment", "Assessment fee"),
    ("pan_verification", "PAN verification"),
    ("professional_details", "Professional details"),
    ("consent_terms", "Consent & terms"),
    ("consent_signing", "Consent signing"),
    ("ekyc_ckyc", "eKYC / cKYC"),
    ("selfie_match", "Selfie match"),
    ("address_submission", "Address"),
    ("credit_queue", "Credit queue"),
    ("loan_application", "Loan application"),
    ("bank_details", "Bank details"),
    ("agreement_signing", "Agreement signing"),
    ("enach_mandate", "eNACH mandate"),
    ("pdq_check", "PDQ check"),
    ("disbursement", "Disbursement"),
)
STEP_ORDER: dict[str, int] = {k: i for i, (k, _) in enumerate(JOURNEY_STEPS)}
STEP_LABELS: dict[str, str] = dict(JOURNEY_STEPS)

DISBURSED_STATES = ("active", "closed", "overdue")
PRE_DISBURSAL_STATES = (
    "approved", "agreement_generated", "agreement_signed", "ready_for_disbursement"
)
ALL_LOAN_STATES = DISBURSED_STATES + PRE_DISBURSAL_STATES + ("rejected",)

LENDER_ID_TO_NAME: dict[str, str] = {
    "68fcfa4d6fd52e1c9f2d52b5": "RULOANS FINANCIAL SERVICES P LTD",
    "691c0a5e066f6dc19417f0b2": "RULOANS FINANCIAL SERVICES P LTD",
    "68afeb4077dfb5ac6fba59d7": "RULOANS FINANCIAL SERVICES P LTD",
    "6a4e7e9e235c8b40d6894cf3": "FINTREE FINANCE PRIVATE LIMITED",
    "6aad23d961277ed0dc5ab8e7": "EMKAY CONSULTANTS LIMITED",
}

STATE_CODE_MAP: dict[str, str] = {
    "AN": "Andaman and Nicobar Islands", "AP": "Andhra Pradesh",
    "AR": "Arunachal Pradesh", "AS": "Assam", "BR": "Bihar",
    "CG": "Chhattisgarh", "CH": "Chandigarh", "DD": "Dadra and Nagar Haveli",
    "DL": "Delhi", "GA": "Goa", "GJ": "Gujarat", "HP": "Himachal Pradesh",
    "HR": "Haryana", "JH": "Jharkhand", "JK": "Jammu and Kashmir",
    "KA": "Karnataka", "KL": "Kerala", "LA": "Ladakh", "MH": "Maharashtra",
    "ML": "Meghalaya", "MN": "Manipur", "MP": "Madhya Pradesh",
    "MZ": "Mizoram", "NL": "Nagaland", "OD": "Odisha", "OR": "Odisha",
    "PB": "Punjab", "PY": "Puducherry", "RJ": "Rajasthan", "SK": "Sikkim",
    "TG": "Telangana", "TS": "Telangana", "TN": "Tamil Nadu",
    "TR": "Tripura", "UK": "Uttarakhand", "UP": "Uttar Pradesh",
    "UT": "Uttarakhand", "WB": "West Bengal",
}


def state_norm_sql(col: str) -> str:
    """SQL expression normalizing state ISO codes and full names to Title Case."""
    cases = " ".join(
        f"WHEN UPPER(BTRIM({col})) = '{k}' THEN '{v}'"
        for k, v in STATE_CODE_MAP.items()
    )
    return (
        f"CASE WHEN NULLIF(BTRIM({col}), '') IS NULL THEN 'Unknown' "
        f"{cases} ELSE INITCAP(BTRIM({col})) END"
    )


def emp_norm_sql(col: str) -> str:
    """SQL expression unifying 'self-employed' / 'self_employed' etc."""
    return (
        f"CASE WHEN NULLIF(BTRIM({col}), '') IS NULL THEN 'Unknown' "
        f"WHEN LOWER(REPLACE(BTRIM({col}), '_', '-')) IN ('self-employed','selfemployed') THEN 'Self-Employed' "
        f"WHEN LOWER(BTRIM({col})) = 'salaried' THEN 'Salaried' "
        f"ELSE INITCAP(REPLACE(BTRIM({col}), '_', ' ')) END"
    )


def _split_csv(val: str | list[str] | None) -> tuple[str, ...]:
    if not val:
        return ()
    if isinstance(val, (list, tuple)):
        items = [str(x).strip() for x in val if x is not None and str(x).strip()]
    else:
        items = [x.strip() for x in str(val).split(",") if x.strip()]
    return tuple(dict.fromkeys(items))


def _valid_date_str(v: str | None) -> str | None:
    if not v:
        return None
    s = str(v).strip()[:10]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return None
    date.fromisoformat(s)
    return s


@dataclass(frozen=True)
class BiFilter:
    date_from: str | None = None
    date_to: str | None = None
    compare_mode: str = "prev_period"  # prev_period | prev_month | none
    lenders: tuple[str, ...] = ()
    sources: tuple[str, ...] = ()
    campaigns: tuple[str, ...] = ()
    mediums: tuple[str, ...] = ()
    stages: tuple[str, ...] = ()
    wf_statuses: tuple[str, ...] = ()
    loan_statuses: tuple[str, ...] = ()
    disb_status: str | None = None
    states: tuple[str, ...] = ()
    cities: tuple[str, ...] = ()
    emp_types: tuple[str, ...] = ()
    platforms: tuple[str, ...] = ()
    rejection_reason: str | None = None
    customer_type: str | None = None  # new | returning
    loan_amt_min: float | None = None
    loan_amt_max: float | None = None
    tenure_min: int | None = None
    tenure_max: int | None = None
    inc_min: float | None = None
    inc_max: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "date_from": self.date_from,
            "date_to": self.date_to,
            "compare_mode": self.compare_mode,
            "lenders": list(self.lenders),
            "sources": list(self.sources),
            "campaigns": list(self.campaigns),
            "mediums": list(self.mediums),
            "stages": list(self.stages),
            "wf_statuses": list(self.wf_statuses),
            "loan_statuses": list(self.loan_statuses),
            "disb_status": self.disb_status,
            "states": list(self.states),
            "cities": list(self.cities),
            "emp_types": list(self.emp_types),
            "platforms": list(self.platforms),
            "rejection_reason": self.rejection_reason,
            "customer_type": self.customer_type,
            "loan_amt_min": self.loan_amt_min,
            "loan_amt_max": self.loan_amt_max,
            "tenure_min": self.tenure_min,
            "tenure_max": self.tenure_max,
            "inc_min": self.inc_min,
            "inc_max": self.inc_max,
        }

    def cache_key(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))


def parse_bi_filter(
    date_from: str | None = None,
    date_to: str | None = None,
    compare_mode: str = "prev_period",
    lender: str | None = None,
    lenders: str | None = None,
    sources: str | None = None,
    campaigns: str | None = None,
    mediums: str | None = None,
    stages: str | None = None,
    wf_statuses: str | None = None,
    loan_statuses: str | None = None,
    disb_status: str | None = None,
    states: str | None = None,
    cities: str | None = None,
    emp_types: str | None = None,
    platforms: str | None = None,
    rejection_reason: str | None = None,
    customer_type: str | None = None,
    loan_amt_min: float | None = None,
    loan_amt_max: float | None = None,
    tenure_min: int | None = None,
    tenure_max: int | None = None,
    inc_min: float | None = None,
    inc_max: float | None = None,
) -> BiFilter:
    l_list = _split_csv(lenders) or _split_csv(lender)
    return BiFilter(
        date_from=_valid_date_str(date_from),
        date_to=_valid_date_str(date_to),
        compare_mode=compare_mode if compare_mode in ("prev_period", "prev_month", "none") else "prev_period",
        lenders=l_list,
        sources=_split_csv(sources),
        campaigns=_split_csv(campaigns),
        mediums=_split_csv(mediums),
        stages=_split_csv(stages),
        wf_statuses=_split_csv(wf_statuses),
        loan_statuses=_split_csv(loan_statuses),
        disb_status=(disb_status or "").strip() or None,
        states=_split_csv(states),
        cities=_split_csv(cities),
        emp_types=_split_csv(emp_types),
        platforms=_split_csv(platforms),
        rejection_reason=(rejection_reason or "").strip() or None,
        customer_type=customer_type if customer_type in ("new", "returning") else None,
        loan_amt_min=loan_amt_min,
        loan_amt_max=loan_amt_max,
        tenure_min=tenure_min,
        tenure_max=tenure_max,
        inc_min=inc_min,
        inc_max=inc_max,
    )


def comparison_window(f: BiFilter) -> tuple[str, str] | None:
    """Return prior baseline [p0, p1] for delta calculation, or None."""
    if f.compare_mode == "none" or not f.date_from or not f.date_to:
        return None
    d0 = date.fromisoformat(f.date_from)
    d1 = date.fromisoformat(f.date_to)
    span = (d1 - d0).days + 1
    if span <= 0:
        return None
    if f.compare_mode == "prev_month":
        # Shift back ~30 calendar days matching span length
        p1 = d0 - timedelta(days=1) if d0.day == 1 else d1 - timedelta(days=30)
        p0 = p1 - timedelta(days=span - 1)
        return p0.isoformat(), p1.isoformat()
    p1 = d0 - timedelta(days=1)
    p0 = p1 - timedelta(days=span - 1)
    return p0.isoformat(), p1.isoformat()


def base_sql_params(f: BiFilter, d0: str | None = None, d1: str | None = None) -> dict[str, Any]:
    return {
        "d0": d0 if d0 is not None else f.date_from,
        "d1": d1 if d1 is not None else f.date_to,
        "lenders": list(f.lenders) or None,
        "sources": list(f.sources) or None,
        "campaigns": list(f.campaigns) or None,
        "mediums": list(f.mediums) or None,
        "stages": list(f.stages) or None,
        "wf_statuses": list(f.wf_statuses) or None,
        "loan_statuses": list(f.loan_statuses) or None,
        "disb_status": f.disb_status,
        "states": list(f.states) or None,
        "cities": list(f.cities) or None,
        "emp_types": list(f.emp_types) or None,
        "platforms": list(f.platforms) or None,
        "rejection_reason": f.rejection_reason,
        "customer_type": f.customer_type,
        "loan_amt_min": f.loan_amt_min,
        "loan_amt_max": f.loan_amt_max,
        "tenure_min": f.tenure_min,
        "tenure_max": f.tenure_max,
        "inc_min": f.inc_min,
        "inc_max": f.inc_max,
        "disb_states": list(DISBURSED_STATES),
    }


def date_range_sql(col: str) -> str:
    return (
        f"(%(d0)s::date IS NULL OR {col} >= %(d0)s::date) "
        f"AND (%(d1)s::date IS NULL OR {col} < (%(d1)s::date + 1))"
    )


def wf_clauses(f: BiFilter, w: str = "w", date_col: str = "workflow_started_at") -> str:
    """Parameterized WHERE clauses against `rapidmoney_workflows_table w`."""
    parts = [date_range_sql(f"{w}.{date_col}")]
    if f.lenders:
        parts.append(f"{w}.lender_name = ANY(%(lenders)s)")
    if f.stages:
        parts.append(f"{w}.current_step = ANY(%(stages)s)")
    if f.wf_statuses:
        parts.append(f"{w}.overall_status = ANY(%(wf_statuses)s)")
    if f.platforms:
        parts.append(
            f"(COALESCE(LOWER({w}.signup_platform), LOWER({w}.assessment_fee_platform), "
            f"CASE WHEN {w}.source = 'mobile_app' THEN 'app' ELSE 'web' END) = ANY(%(platforms)s))"
        )
    if f.rejection_reason:
        parts.append(f"{w}.rejection_reason ILIKE '%%' || %(rejection_reason)s || '%%'")
    if f.sources or f.campaigns or f.mediums:
        u_sub = []
        if f.sources:
            u_sub.append("wu.utm_source = ANY(%(sources)s)")
        if f.campaigns:
            u_sub.append("wu.utm_campaign = ANY(%(campaigns)s)")
        if f.mediums:
            u_sub.append("wu.utm_medium = ANY(%(mediums)s)")
        parts.append(
            f"EXISTS (SELECT 1 FROM rapidmoney_workflow_utm wu WHERE wu.workflow_id = {w}.workflow_id AND {' AND '.join(u_sub)})"
        )
    if f.states or f.cities or f.emp_types:
        k_conds = [f"k.application_id = {w}.application_id"]
        if f.states:
            k_conds.append(
                f"EXISTS (SELECT 1 FROM rapidmoney_kyc_address_verification_table av "
                f"WHERE av.kyc_id = k.kyc_id AND {state_norm_sql('av.state')} = ANY(%(states)s))"
            )
        if f.cities:
            k_conds.append(
                "EXISTS (SELECT 1 FROM rapidmoney_kyc_address_verification_table av "
                "WHERE av.kyc_id = k.kyc_id AND INITCAP(BTRIM(av.city)) = ANY(%(cities)s))"
            )
        if f.emp_types:
            k_conds.append(
                f"EXISTS (SELECT 1 FROM rapidmoney_kyc_emp_details_table ke "
                f"WHERE ke.kyc_id = k.kyc_id AND {emp_norm_sql('ke.employment_type')} = ANY(%(emp_types)s))"
            )
        parts.append(
            f"({w}.application_id IS NOT NULL AND EXISTS (SELECT 1 FROM rapidmoney_kyc_table k WHERE {' AND '.join(k_conds)}))"
        )
    if f.loan_statuses or f.disb_status or f.loan_amt_min is not None or f.loan_amt_max is not None or f.inc_min is not None or f.inc_max is not None:
        l_sub = [f"l.application_id = {w}.application_id"]
        if f.loan_statuses:
            l_sub.append("l.status = ANY(%(loan_statuses)s)")
        if f.disb_status:
            l_sub.append("EXISTS (SELECT 1 FROM rapidmoney_loan_disbursement_table ld WHERE ld.loan_id = l.loan_id AND ld.status = %(disb_status)s)")
        if f.loan_amt_min is not None or f.loan_amt_max is not None or f.inc_min is not None or f.inc_max is not None:
            la_c = ["la.loan_id = l.loan_id"]
            if f.loan_amt_min is not None:
                la_c.append("la.requested_amount >= %(loan_amt_min)s")
            if f.loan_amt_max is not None:
                la_c.append("la.requested_amount <= %(loan_amt_max)s")
            if f.inc_min is not None:
                la_c.append("la.monthly_income >= %(inc_min)s")
            if f.inc_max is not None:
                la_c.append("la.monthly_income <= %(inc_max)s")
            l_sub.append(f"EXISTS (SELECT 1 FROM rapidmoney_loan_applications_table la WHERE {' AND '.join(la_c)})")
        parts.append(f"({w}.application_id IS NOT NULL AND EXISTS (SELECT 1 FROM rapidmoney_loans_table l WHERE {' AND '.join(l_sub)}))")
    if f.customer_type == "returning":
        parts.append(f"EXISTS (SELECT 1 FROM rapidmoney_loans_table pl WHERE pl.borrower_id = {w}.user_id AND pl.created_at < {w}.workflow_started_at AND pl.status = ANY(%(disb_states)s))")
    elif f.customer_type == "new":
        parts.append(f"NOT EXISTS (SELECT 1 FROM rapidmoney_loans_table pl WHERE pl.borrower_id = {w}.user_id AND pl.created_at < {w}.workflow_started_at AND pl.status = ANY(%(disb_states)s))")
    return " AND ".join(parts)


def loan_clauses(f: BiFilter, l: str = "l", date_col: str = "created_at", apply_date: bool = True) -> str:
    """Parameterized WHERE clauses against `rapidmoney_loans_table l`."""
    parts = [date_range_sql(f"{l}.{date_col}")] if apply_date else ["TRUE"]
    if f.lenders:
        parts.append(f"{l}.lender_name = ANY(%(lenders)s)")
    if f.loan_statuses:
        parts.append(f"{l}.status = ANY(%(loan_statuses)s)")
    if f.disb_status:
        parts.append(f"EXISTS (SELECT 1 FROM rapidmoney_loan_disbursement_table ld2 WHERE ld2.loan_id = {l}.loan_id AND ld2.status = %(disb_status)s)")
    if f.loan_amt_min is not None or f.loan_amt_max is not None or f.inc_min is not None or f.inc_max is not None:
        la_c = [f"la.loan_id = {l}.loan_id"]
        if f.loan_amt_min is not None:
            la_c.append("la.requested_amount >= %(loan_amt_min)s")
        if f.loan_amt_max is not None:
            la_c.append("la.requested_amount <= %(loan_amt_max)s")
        if f.inc_min is not None:
            la_c.append("la.monthly_income >= %(inc_min)s")
        if f.inc_max is not None:
            la_c.append("la.monthly_income <= %(inc_max)s")
        parts.append(f"EXISTS (SELECT 1 FROM rapidmoney_loan_applications_table la WHERE {' AND '.join(la_c)})")
    if f.tenure_min is not None or f.tenure_max is not None:
        lt_c = [f"lt2.loan_id = {l}.loan_id"]
        if f.tenure_min is not None:
            lt_c.append("lt2.tenure_days >= %(tenure_min)s")
        if f.tenure_max is not None:
            lt_c.append("lt2.tenure_days <= %(tenure_max)s")
        parts.append(f"EXISTS (SELECT 1 FROM rapidmoney_loan_terms_table lt2 WHERE {' AND '.join(lt_c)})")
    if f.sources or f.campaigns or f.mediums or f.stages or f.wf_statuses or f.platforms or f.rejection_reason:
        w_c = [f"w2.application_id = {l}.application_id"]
        if f.stages:
            w_c.append("w2.current_step = ANY(%(stages)s)")
        if f.wf_statuses:
            w_c.append("w2.overall_status = ANY(%(wf_statuses)s)")
        if f.rejection_reason:
            w_c.append("w2.rejection_reason ILIKE '%%' || %(rejection_reason)s || '%%'")
        if f.platforms:
            w_c.append(
                "(COALESCE(LOWER(w2.signup_platform), LOWER(w2.assessment_fee_platform), "
                "CASE WHEN w2.source = 'mobile_app' THEN 'app' ELSE 'web' END) = ANY(%(platforms)s))"
            )
        if f.sources or f.campaigns or f.mediums:
            u_c = ["wu2.workflow_id = w2.workflow_id"]
            if f.sources:
                u_c.append("wu2.utm_source = ANY(%(sources)s)")
            if f.campaigns:
                u_c.append("wu2.utm_campaign = ANY(%(campaigns)s)")
            if f.mediums:
                u_c.append("wu2.utm_medium = ANY(%(mediums)s)")
            w_c.append(f"EXISTS (SELECT 1 FROM rapidmoney_workflow_utm wu2 WHERE {' AND '.join(u_c)})")
        parts.append(f"EXISTS (SELECT 1 FROM rapidmoney_workflows_table w2 WHERE {' AND '.join(w_c)})")
    if f.states or f.cities or f.emp_types:
        k_c = [f"k2.application_id = {l}.application_id"]
        if f.states:
            k_c.append(
                f"EXISTS (SELECT 1 FROM rapidmoney_kyc_address_verification_table av2 "
                f"WHERE av2.kyc_id = k2.kyc_id AND {state_norm_sql('av2.state')} = ANY(%(states)s))"
            )
        if f.cities:
            k_c.append(
                "EXISTS (SELECT 1 FROM rapidmoney_kyc_address_verification_table av2 "
                "WHERE av2.kyc_id = k2.kyc_id AND INITCAP(BTRIM(av2.city)) = ANY(%(cities)s))"
            )
        if f.emp_types:
            k_c.append(
                f"EXISTS (SELECT 1 FROM rapidmoney_kyc_emp_details_table ke2 "
                f"WHERE ke2.kyc_id = k2.kyc_id AND {emp_norm_sql('ke2.employment_type')} = ANY(%(emp_types)s))"
            )
        parts.append(f"EXISTS (SELECT 1 FROM rapidmoney_kyc_table k2 WHERE {' AND '.join(k_c)})")
    if f.customer_type == "returning":
        parts.append(f"EXISTS (SELECT 1 FROM rapidmoney_loans_table pl WHERE pl.borrower_id = {l}.borrower_id AND pl.created_at < {l}.created_at AND pl.status = ANY(%(disb_states)s))")
    elif f.customer_type == "new":
        parts.append(f"NOT EXISTS (SELECT 1 FROM rapidmoney_loans_table pl WHERE pl.borrower_id = {l}.borrower_id AND pl.created_at < {l}.created_at AND pl.status = ANY(%(disb_states)s))")
    return " AND ".join(parts)


# ── Local BI filter presets (qcm.rpm_bi_presets) ─────────────────────────────

_PRESETS_DDL = """
CREATE TABLE IF NOT EXISTS qcm.rpm_bi_presets (
    id          BIGSERIAL PRIMARY KEY,
    name        TEXT NOT NULL,
    scope       TEXT NOT NULL DEFAULT 'global',
    filters     JSONB NOT NULL,
    created_by  TEXT NOT NULL,
    is_shared   BOOLEAN NOT NULL DEFAULT FALSE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""


def _ensure_presets_table() -> None:
    run_write_tx(lambda cur: cur.execute(_PRESETS_DDL))


def list_presets(username: str) -> list[dict]:
    _ensure_presets_table()
    rows = run_query(
        """
        SELECT id, name, scope, filters, created_by, is_shared, created_at
        FROM qcm.rpm_bi_presets
        WHERE is_shared = TRUE OR created_by = %(u)s
        ORDER BY is_shared DESC, created_at DESC
        """,
        {"u": username},
    )
    for r in rows:
        if r.get("created_at") is not None:
            r["created_at"] = str(r["created_at"])
    return rows


def save_preset(name: str, scope: str, filters: dict, username: str, is_shared: bool = False) -> dict:
    clean_name = (name or "").strip()[:80]
    if not clean_name:
        raise ValueError("Preset name is required")
    clean_scope = (scope or "global").strip()[:40]
    _ensure_presets_table()

    def _ins(cur):
        cur.execute(
            """
            INSERT INTO qcm.rpm_bi_presets (name, scope, filters, created_by, is_shared)
            VALUES (%(name)s, %(scope)s, %(filters)s::jsonb, %(u)s, %(shared)s)
            RETURNING id, name, scope, filters, created_by, is_shared, created_at
            """,
            {
                "name": clean_name,
                "scope": clean_scope,
                "filters": json.dumps(filters or {}),
                "u": username,
                "shared": bool(is_shared),
            },
        )
        cols = [d[0] for d in cur.description]
        return dict(zip(cols, cur.fetchone()))

    row = run_write_tx(_ins)
    row["created_at"] = str(row["created_at"])
    return row


def delete_preset(preset_id: int, username: str) -> bool:
    _ensure_presets_table()
    n = run_write(
        "DELETE FROM qcm.rpm_bi_presets WHERE id = %(id)s AND (created_by = %(u)s OR %(u)s = 'rpm_admin')",
        {"id": preset_id, "u": username},
    )
    return n > 0


# ── Filter Metadata Catalogue ────────────────────────────────────────────────

def bi_filter_meta() -> dict:
    """Rich centralized facet options derived via single-pass CTEs per table."""
    lenders = [
        r["lender_name"] for r in rpm_query(
            "SELECT DISTINCT lender_name FROM rapidmoney_loans_table "
            "WHERE lender_name IS NOT NULL ORDER BY 1"
        )
    ]
    geo_rows = rpm_query(
        f"""
        WITH st AS (
            SELECT 'state' AS kind, {state_norm_sql('state')} AS val, COUNT(*) n
            FROM rapidmoney_kyc_address_verification_table
            WHERE NULLIF(BTRIM(state), '') IS NOT NULL
            GROUP BY 2 ORDER BY 3 DESC LIMIT 40
        ),
        ct AS (
            SELECT 'city' AS kind, INITCAP(BTRIM(city)) AS val, COUNT(*) n
            FROM rapidmoney_kyc_address_verification_table
            WHERE NULLIF(BTRIM(city), '') IS NOT NULL
            GROUP BY 2 ORDER BY 3 DESC LIMIT 40
        )
        SELECT * FROM st UNION ALL SELECT * FROM ct
        """
    )
    states = [r["val"] for r in geo_rows if r["kind"] == "state"]
    cities = [r["val"] for r in geo_rows if r["kind"] == "city"]

    wf_facets = rpm_query(
        """
        WITH rw AS (
            SELECT workflow_id, overall_status, rejection_reason
            FROM rapidmoney_workflows_table
            WHERE workflow_started_at >= CURRENT_DATE - 30
        ),
        joined AS (
            SELECT rw.overall_status, rw.rejection_reason,
                   NULLIF(BTRIM(u.utm_source), '') AS utm_source,
                   NULLIF(BTRIM(u.utm_campaign), '') AS utm_campaign,
                   NULLIF(BTRIM(u.utm_medium), '') AS utm_medium
            FROM rw
            LEFT JOIN rapidmoney_workflow_utm u ON u.workflow_id = rw.workflow_id
        ),
        s_top AS (SELECT 'source' AS kind, utm_source AS val, COUNT(*) n FROM joined WHERE utm_source IS NOT NULL GROUP BY 2 ORDER BY 3 DESC LIMIT 35),
        c_top AS (SELECT 'campaign' AS kind, utm_campaign AS val, COUNT(*) n FROM joined WHERE utm_campaign IS NOT NULL GROUP BY 2 ORDER BY 3 DESC LIMIT 35),
        m_top AS (SELECT 'medium' AS kind, utm_medium AS val, COUNT(*) n FROM joined WHERE utm_medium IS NOT NULL GROUP BY 2 ORDER BY 3 DESC LIMIT 20),
        r_top AS (SELECT 'reason' AS kind, NULLIF(BTRIM(rejection_reason), '') AS val, COUNT(*) n FROM joined WHERE overall_status='rejected' AND NULLIF(BTRIM(rejection_reason), '') IS NOT NULL GROUP BY 2 ORDER BY 3 DESC LIMIT 25)
        SELECT * FROM s_top UNION ALL SELECT * FROM c_top UNION ALL SELECT * FROM m_top UNION ALL SELECT * FROM r_top
        """
    )
    sources = [r["val"] for r in wf_facets if r["kind"] == "source"]
    campaigns = [r["val"] for r in wf_facets if r["kind"] == "campaign"]
    mediums = [r["val"] for r in wf_facets if r["kind"] == "medium"]
    rej_reasons = [r["val"] for r in wf_facets if r["kind"] == "reason"]
    return {
        "lenders": lenders,
        "steps": [{"key": k, "label": lbl} for k, lbl in JOURNEY_STEPS],
        "wf_statuses": ["in_progress", "rejected", "completed"],
        "loan_statuses": list(ALL_LOAN_STATES),
        "disb_statuses": ["completed", "pending"],
        "states": states,
        "cities": cities,
        "emp_types": ["Salaried", "Self-Employed"],
        "platforms": ["web", "app", "mobile"],
        "sources": sources,
        "campaigns": campaigns,
        "mediums": mediums,
        "rejection_reasons": rej_reasons,
        "compare_modes": [
            {"value": "prev_period", "label": "Previous equal period"},
            {"value": "prev_month", "label": "Same span prior month"},
            {"value": "none", "label": "No comparison"},
        ],
        "unavailable_filters": {
            "credit_score": "Unavailable: CIBIL credit_score pulls returned HTTP 401 (score=0) across 3,584,511 checked records.",
        },
    }
