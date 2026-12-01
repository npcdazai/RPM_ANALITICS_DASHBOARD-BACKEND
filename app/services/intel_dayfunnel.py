"""Daily funnel — Mis_portal_manish/intel/metrics.py page_dayfunnel (1787-1844).

"For each application date, where does every application stand now — at which
step, rejected or disbursed?"

Rows = application (signup) date, columns = journey steps (STEP_ORDER).
`dview=current`: each application counted once at the step it is on now
(rejected and disbursed in their own columns); `dview=reached`: applications
that got to each step (current step or beyond).

Known, unavoidable difference: for the "Most waiting at" KPI, when two steps
tie on count the portal's value_counts() order is undefined; here the step
earliest in the journey wins.
"""
from __future__ import annotations

from app.core.database import run_query
from app.services._sql import intel as I
from app.services._sql.journeys import STEP_ORDER

STEP_LABELS = {"login_signup": "Signup", "personal_details": "Personal details", "assessment_fee_payment": "Assessment fee",
               "pan_verification": "PAN", "professional_details": "Professional details", "ekyc_ckyc": "eKYC",
               "selfie_match": "Selfie", "address_submission": "Address / lender decision", "credit_queue": "Credit team",
               "loan_application": "Loan offer", "bank_details": "Bank details", "agreement_signing": "Agreement",
               "enach_mandate": "eNACH", "pdq_check": "Pre-disbursal check", "disbursement": "Disbursement"}
_KEYS = [f"s{i}" for i in range(len(STEP_ORDER))]
_REJ = (("Internal (system checks)", "rej_int"), ("Manual (credit team)", "rej_man"), ("Lender", "rej_len"))


def page(f: dict) -> dict:
    view = "reached" if f.get("dview") == "reached" else "current"
    b = I.Binder(I.base_params(f))
    steps = []
    for i, s in enumerate(STEP_ORDER):
        if view == "current":
            steps.append(f"COUNT(*) FILTER (WHERE c.current_step = {b(s)} AND NOT c.rej AND NOT c.done) AS s{i}")
        else:
            steps.append(f"COUNT(*) FILTER (WHERE COALESCE(c.step_idx, 0) >= {i}) AS s{i}" if i else "COUNT(*) AS s0")
    rej = ", ".join(f"COUNT(*) FILTER (WHERE c.rej AND c.rej_category = {b(cat)}) AS {k}" for cat, k in _REJ)
    base = f"""
        WITH _c AS (
            SELECT f.*, COALESCE(f.is_rejected, FALSE) AS rej,
                   COALESCE(COALESCE(f.disbursed, FALSE)
                    OR (f.current_step = 'disbursement' AND NOT COALESCE(f.is_rejected, FALSE)
                        AND f.loan_status IN ('active', 'closed', 'overdue')), FALSE) AS done
            FROM {I.FACTS} f
            WHERE {I.filters_sql(f, b)} AND {I.in_range('f.signup_at')}
        )"""
    data = run_query(f"""{base}
        SELECT c.signup_at::date AS day, GROUPING(c.signup_at::date) AS is_total, COUNT(*) AS apps,
               {', '.join(steps)},
               COUNT(*) FILTER (WHERE c.rej) AS rejected, {rej},
               COUNT(*) FILTER (WHERE c.done) AS disbursed,
               COUNT(*) FILTER (WHERE c.af_paid) AS af_paid,
               COUNT(*) FILTER (WHERE c.af_paid AND c.done) AS af_done,
               COUNT(*) FILTER (WHERE c.af_paid AND c.rej) AS af_rej,
               COUNT(*) FILTER (WHERE NOT c.rej AND NOT c.done) AS live
        FROM _c c GROUP BY ROLLUP (c.signup_at::date)""", b.params)
    waiting = run_query(f"""{base}
        SELECT c.current_step, COUNT(*) AS n FROM _c c
        WHERE NOT c.rej AND NOT c.done GROUP BY 1""", b.params)

    def row(x, label):
        r = {"day": label, "apps": int(x["apps"])}
        for k in _KEYS:
            r[k] = int(x[k])
        r["rejected"] = int(x["rejected"])
        for _, k in _REJ:
            r[k] = int(x[k])
        r["disbursed"] = int(x["disbursed"])
        r["af_paid"] = int(x["af_paid"])
        r["af_pct"], r["disb_pct"] = I.r(r["af_paid"], r["apps"]), I.r(r["disbursed"], r["apps"])
        r["af_disb_pct"], r["af_rej_pct"] = I.r(int(x["af_done"]), r["af_paid"]), I.r(int(x["af_rej"]), r["af_paid"])
        return r

    total = next((x for x in data if x["is_total"]), None)
    n = int(total["apps"]) if total else 0
    rows = [row(total, "Total")] if n else []
    for x in sorted((x for x in data if not x["is_total"]), key=lambda x: x["day"], reverse=True):
        rows.append(row(x, x["day"].strftime("%Y-%m-%d")))

    pre = "At " if view == "current" else "Reached "
    cols = [I.col("day", "Application date", "text"), I.col("apps", "Applications")] + \
           [I.col(_KEYS[i], f"{i + 1}. {pre}{STEP_LABELS.get(s, s)}") for i, s in enumerate(STEP_ORDER)] + \
           [I.col("rejected", "Rejected"), I.col("rej_int", "Rejected · Internal"), I.col("rej_man", "Rejected · Manual"),
            I.col("rej_len", "Rejected · Lender"), I.col("disbursed", "Disbursed"), I.col("af_paid", "AF paid"),
            I.col("af_pct", "App→AF", "pct"), I.col("disb_pct", "App→Disb.", "pct"),
            I.col("af_disb_pct", "AF→Disb.", "pct"), I.col("af_rej_pct", "AF→Reject", "pct")]
    live = int(total["live"]) if total else 0
    rejected = int(total["rejected"]) if total else 0
    done = int(total["disbursed"]) if total else 0
    k = [I.kpi("Applications", n),
         I.kpi("In progress now", live, note=f"{I.r(live, n) or 0}% of applications"),
         I.kpi("Rejected", rejected, note=f"{I.r(rejected, n) or 0}%"),
         I.kpi("Disbursed", done, note=f"{I.r(done, n) or 0}%")]
    order = {s: i for i, s in enumerate(STEP_ORDER)}
    top = sorted(waiting, key=lambda x: (-int(x["n"]), order.get(x["current_step"], 99), str(x["current_step"])))
    if top:
        s0 = top[0]["current_step"]
        k.append(I.kpi("Most waiting at", int(top[0]["n"]), note=STEP_LABELS.get(s0, s0)))
    note = ("Each application counted once, at the step it is on now (in progress); rejected and disbursed applications "
            "are in their own columns, so At-steps + Rejected + Disbursed = Applications. Status is as of the last refresh."
            if view == "current" else
            "Applications that got to each step (current step or beyond), counting rejected ones up to the step where they were "
            "rejected — so the numbers only fall left to right.")
    return {"kpis": k, "view": view,
            "sections": [I.table(f"Daily funnel by application date — {'current status' if view == 'current' else 'steps reached'}",
                                 cols, rows, note=note)],
            "needs": []}
