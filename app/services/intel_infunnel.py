"""In-funnel now — who is in the funnel RIGHT NOW (11-Dec-2026).

"Who signed up and is still waiting — to pay the assessment fee, or to be
disbursed after paying it?"

Same lists as the MIS portal's in-funnel campaign files
(Mis_portal/campaigns/lists.py: af_not_paid, af_paid_pending;
campaigns/infunnel_export.py), built on analytics.journey_facts:

  (a) AF not paid   the customer's LATEST journey sits at the assessment-fee
                    step (current_step = 'assessment_fee_payment'), no AF paid
                    on it, not rejected, not disbursed.
  (b) AF paid, pending
                    AF paid on the journey, not rejected (screening or lender),
                    not disbursed (loan not active / closed / overdue). One row
                    per customer (newest journey), like the portal's de-dupe on
                    the mobile number.
  (c) Ready for disbursal (RFD)
                    a sub-count of (b): the journey is at the disbursement step
                    and has a loan (same rule as the Disbursements page's
                    "Ready for Disbursement" card).

State is the journey's state NOW (journey facts, refreshed every few
minutes) — the facts keep no history, so an earlier "as of" cannot be
rebuilt. The date range is the SIGNUP window (journey start date):
`win` = '5d' (default: the 5 days ending on the selected end date, like the
portal's export), 'range' (the selected from → to) or 'all' (every signup up
to the end date). Days waiting: since signup for (a), since the AF payment
for (b).

Customer names and mobiles are read from the operational tables for the
returned rows only, masked unless the caller has `dash.leads.pii`
(f["pii"], set by the router like the Lead explorer).
"""
from __future__ import annotations

import re
from datetime import date, timedelta

from app.core.database import run_query
from app.services import _paging as PG
from app.services._sql import intel as I

WINDOWS = ("5d", "range", "all")
LISTS = ("all", "af_not_paid", "af_paid_pending", "rfd")
DEFAULT_WINDOW_DAYS = 5
AGE_BUCKETS = [("0–1 days", 0, 1), ("2–3 days", 2, 3), ("4–7 days", 4, 7), ("8–15 days", 8, 15),
               ("16+ days", 16, None)]
BUCKET_LABEL = {"af_not_paid": "Signed up — AF not paid", "af_paid_pending": "AF paid — not disbursed"}


def window(f: dict) -> tuple[str | None, str]:
    """(first signup day or None = no lower bound, last signup day)."""
    d1 = f["d1"]
    w = f.get("win") or "5d"
    if w == "all":
        return None, d1
    if w == "range":
        return f["d0"], d1
    return (date.fromisoformat(d1) - timedelta(days=DEFAULT_WINDOW_DAYS - 1)).isoformat(), d1


def _not(col: str) -> str:
    return f"NOT COALESCE({col}, FALSE)"


AF_NOT_PAID = (f"f.current_step = 'assessment_fee_payment' AND {_not('f.af_paid')} AND {_not('f.is_rejected')} "
               f"AND {_not('f.disbursed')} "
               f"AND NOT EXISTS (SELECT 1 FROM {I.FACTS} g WHERE g.ckey = f.ckey AND g.signup_at > f.signup_at)")
AF_PAID_PENDING = (f"COALESCE(f.af_paid, FALSE) AND {_not('f.is_rejected')} AND {_not('f.lender_rejected')} "
                   f"AND {_not('f.disbursed')} AND COALESCE(f.loan_status, '') NOT IN ('active', 'closed', 'overdue')")
RFD = "(x.bucket = 'af_paid_pending' AND x.current_step = 'disbursement' AND x.loan_id IS NOT NULL)"


def base_cte(f: dict, b: I.Binder) -> str:
    """CTE `_inf`: one row per customer and bucket, with bucket, rfd flag and
    days waiting. Binds d0/d1 through `b`."""
    lo, hi = window(f)
    win = f"f.signup_at < ({b(hi)}::date + 1)" + (f" AND f.signup_at >= {b(lo)}::date" if lo else "")
    flt = I.filters_sql(f, b, "f")
    return f"""
    _inf_c AS (
        SELECT f.journey_id, f.user_id, f.ckey, f.customer_id, f.application_id, f.signup_at, f.af_at,
               f.current_step, f.lender, f.channel, f.loan_id, COALESCE(f.repeat_cust, FALSE) AS repeat_cust,
               CASE WHEN {AF_NOT_PAID} THEN 'af_not_paid' ELSE 'af_paid_pending' END AS bucket
        FROM {I.FACTS} f
        WHERE {win} AND {flt} AND (({AF_NOT_PAID}) OR ({AF_PAID_PENDING}))
    ),
    _inf_0 AS (
        SELECT DISTINCT ON (c.bucket, c.ckey) c.*
        FROM _inf_c c
        ORDER BY c.bucket, c.ckey, c.signup_at DESC, c.journey_id DESC
    ),
    _inf AS (
        SELECT x.*, {RFD} AS rfd,
               (CURRENT_DATE - (CASE WHEN x.bucket = 'af_not_paid' THEN x.signup_at ELSE x.af_at END)::date)
                   AS days_waiting
        FROM _inf_0 x
    )"""


def _list_where(f: dict) -> str:
    lst = f.get("list") or "all"
    if lst == "rfd":
        return "x.rfd"
    if lst in ("af_not_paid", "af_paid_pending"):
        return f"x.bucket = '{lst}'"
    return "TRUE"


def age_bucket(days) -> str | None:
    if days is None:
        return None
    for label, lo, hi in AGE_BUCKETS:
        if days >= lo and (hi is None or days <= hi):
            return label
    return AGE_BUCKETS[0][0]          # negative (clock skew) = just now


# The journey as the product runs it, not as the counts fall (15-Dec-2026).
# Reading the table top to bottom now follows a customer's path, so a queue
# building up early is visible next to the step before it. Raw current_step
# values; anything not listed sorts to the end, largest first, as before.
JOURNEY_STEP_ORDER = [
    "login_signup",             # Login / Sign-up
    "personal_details",         # Basic details
    "assessment_fee_payment",   # A.F. paid
    "pan_verification",         # PAN verification
    "professional_details",     # Professional details
    "ekyc_ckyc",                # KYC
    "selfie_match",             # Selfie
    "address_submission",       # Address
    "credit_queue",             # Credit queue
    "loan_application",         # Loan offer
    "bank_details",             # Bank details
    "agreement_signing",        # Agreement
    "consent_signing",          # ... kept separate: the warehouse records
    "consent_terms",            #     three distinct consent/agreement steps
    "enach_mandate",            # NACH
    "pdq_check",                # PDQ check
    "disbursement",             # Disbursed
]


def step_order_index(label: str) -> int:
    """Position of a step label in the journey, or 99 for anything unmapped."""
    return _STEP_ORDER.get(label, 99)


# The product's own wording for each step (15-Dec-2026), so the dashboard
# reads the way the app and the ops team talk about the journey. Derived
# titles are kept as the fallback for any step not listed here, which also
# makes a new step obvious rather than silently mislabelled.
STEP_LABELS: dict[str, str] = {
    "login_signup": "Login/Sign-up",
    "personal_details": "Basic Details",
    "assessment_fee_payment": "A.F. Paid",
    "pan_verification": "PAN Verification",
    "professional_details": "Professional Details",
    "ekyc_ckyc": "KYC",
    "selfie_match": "Selfie",
    "address_submission": "Address",
    "credit_queue": "Credit Queue",
    "loan_application": "Loan Offer",
    "bank_details": "Bank Details",
    "agreement_signing": "Agreement",
    # Not in the product's stage list, which shows one "Agreement". The
    # warehouse records these two separately, so they stay separate rows
    # next to it rather than being folded in and lost.
    "consent_signing": "Consent Signing",
    "consent_terms": "Consent Terms",
    "enach_mandate": "NACH",
    "pdq_check": "PDQ Check",
    "disbursement": "Disbursed",
}


def step_label(step: str | None) -> str:
    """Display name for a raw current_step."""
    if step in STEP_LABELS:
        return STEP_LABELS[step]
    return (step or "unknown").replace("_", " ").capitalize()


_STEP_ORDER = {step_label(k): i for i, k in enumerate(JOURNEY_STEP_ORDER)}


# ── aggregates ───────────────────────────────────────────────────────────────

def summary_rows(f: dict) -> list[dict]:
    b = I.Binder(I.base_params(f))
    return run_query(f"""
        WITH {base_cte(f, b)}
        SELECT bucket, rfd, current_step, lender, channel, repeat_cust, days_waiting, COUNT(*) AS n
        FROM _inf GROUP BY 1, 2, 3, 4, 5, 6, 7""", b.params)


def breakdown(rows: list[dict], key) -> list[dict]:
    """[{name, af_not_paid, af_paid_pending, rfd, total}] grouped by key(row),
    largest first."""
    out: dict = {}
    for r in rows:
        k = key(r)
        o = out.setdefault(k, {"name": k, "af_not_paid": 0, "af_paid_pending": 0, "rfd": 0, "total": 0})
        n = int(r["n"])
        o[r["bucket"]] += n
        o["total"] += n
        if r["rfd"]:
            o["rfd"] += n
    return sorted(out.values(), key=lambda o: (-o["total"], str(o["name"])))


def totals(rows: list[dict]) -> dict:
    t = {"af_not_paid": 0, "af_paid_pending": 0, "rfd": 0, "repeat_a": 0, "repeat_b": 0, "old_a": 0, "old_b": 0}
    for r in rows:
        n = int(r["n"])
        t[r["bucket"]] += n
        if r["rfd"]:
            t["rfd"] += n
        if r["repeat_cust"]:
            t["repeat_a" if r["bucket"] == "af_not_paid" else "repeat_b"] += n
        if (r["days_waiting"] or 0) >= 8:
            t["old_a" if r["bucket"] == "af_not_paid" else "old_b"] += n
    return t


# ── the paged list ───────────────────────────────────────────────────────────

TABLE_ID = "list"
TABLE_COLS = [I.col("bucket_label", "In funnel as", "text"), I.col("customer_id", "Customer", "text"),
              I.col("application_id", "Application", "text"), I.col("name", "Name", "text"),
              I.col("phone", "Mobile", "text"), I.col("step", "Current step", "text"),
              I.col("rfd_label", "RFD", "text"), I.col("lender_name", "Lender", "text"),
              I.col("channel", "Channel", "text"), I.col("ctype", "Customer", "text"),
              I.col("signup_at", "Signup", "text"), I.col("af_at", "AF paid", "text"),
              I.col("days_waiting", "Days waiting"), I.col("age", "Waiting bucket", "text")]
TABLE_SPEC = PG.TableSpec(
    sortable={"signup_at": "x.signup_at", "af_at": "x.af_at", "days_waiting": "x.days_waiting",
              "customer_id": "x.customer_id", "application_id": "x.application_id", "step": "x.current_step",
              "lender_name": "x.lender", "channel": "x.channel", "bucket_label": "x.bucket"},
    default_sort="signup_at", default_dir="desc", tiebreak="x._id",
    search=("x.customer_id", "x.application_id", "x.channel", "x.current_step", "x.lender"))


def _mask_phone(phone: str | None, pii: bool) -> str:
    ph = re.sub(r"\D", "", phone or "")[-10:]
    if not ph:
        return ""
    return ph if pii else "******" + ph[-4:]


def mask_name(name: str | None, pii: bool) -> str:
    """'Ravi Kumar' → 'R*** K****' unless pii."""
    name = " ".join(str(name or "").split())
    if pii or not name:
        return name
    return " ".join(w[0] + "*" * min(len(w) - 1, 6) for w in name.split(" "))


def _people(user_ids: list[str]) -> dict:
    """{user_id: (phone, name)} for the page's rows only. Name: latest KYC
    details, else the name typed on the personal-details step."""
    if not user_ids:
        return {}
    rows = run_query("""
        SELECT u.user_id, u.phone_number, COALESCE(NULLIF(kd.full_name, ''), NULLIF(pd.full_name, '')) AS name
        FROM core_users u
        LEFT JOIN LATERAL (
            SELECT d.full_name FROM kyc_profiles k JOIN kyc_user_details d ON d.kyc_id = k.kyc_id
            WHERE k.user_id = u.user_id ORDER BY k.created_at DESC LIMIT 1) kd ON TRUE
        LEFT JOIN LATERAL (
            SELECT s.step_data ->> 'full_name' AS full_name
            FROM journey_workflows w JOIN journey_workflow_steps s ON s.workflow_id = w.workflow_id
            WHERE w.user_id = u.user_id AND s.step_name = 'personal_details' AND jsonb_typeof(s.step_data) = 'object'
            ORDER BY s.completed_at DESC NULLS LAST LIMIT 1) pd ON TRUE
        WHERE u.user_id = ANY(%(u)s::bpchar[])""", {"u": list(set(user_ids))})
    return {r["user_id"]: (r["phone_number"], r["name"]) for r in rows}


def shape_row(r: dict, people: dict, pii: bool) -> dict:
    phone, name = people.get(r["user_id"], (None, None))
    return {"_id": (r["_id"] or "").strip(), "bucket_label": BUCKET_LABEL.get(r["bucket"], r["bucket"]),
            "customer_id": r["customer_id"], "application_id": r["application_id"],
            "name": mask_name(name, pii), "phone": _mask_phone(phone, pii), "step": step_label(r["current_step"]),
            "rfd_label": "Yes" if r["rfd"] else "", "lender_name": I.lender_name(r["lender"]),
            "channel": r["channel"], "ctype": "Repeat" if r["repeat_cust"] else "Fresh",
            "signup_at": r["signup_at"], "af_at": r["af_at"], "days_waiting": r["days_waiting"],
            "age": age_bucket(r["days_waiting"])}


def table_page(f: dict, req: PG.PageReq) -> dict:
    b = I.Binder(I.base_params(f))
    cte = base_cte(f, b)
    base = (f"SELECT x.*, x.journey_id AS _id FROM _inf x WHERE {_list_where(f)}")
    out = PG.paged_query(base, b.params, TABLE_SPEC, req, run=run_query, ctes=cte)
    people = _people([r["user_id"] for r in out["rows"]])
    out["rows"] = I.clean([shape_row(r, people, bool(f.get("pii"))) for r in out["rows"]])
    return out


# ── page ─────────────────────────────────────────────────────────────────────

def page(f: dict) -> dict:
    rows = summary_rows(f)
    T = totals(rows)
    lo, hi = window(f)
    wtxt = (f"signups {date.fromisoformat(lo).strftime('%d %b')} – {date.fromisoformat(hi).strftime('%d %b %Y')}"
            if lo else f"every signup up to {date.fromisoformat(hi).strftime('%d %b %Y')}")
    size = PG.DEFAULT_PAGE_SIZE
    first = table_page(f, PG.PageReq(page=1, page_size=size, sort=TABLE_SPEC.default_sort,
                                      dir=TABLE_SPEC.default_dir))
    bcols = [I.col("af_not_paid", "AF not paid"), I.col("af_paid_pending", "AF paid — pending"),
             I.col("rfd", "…of which RFD"), I.col("total", "Total")]

    def total_row(rs):
        return {"name": "Total", **{k: sum(r[k] for r in rs) for k in ("af_not_paid", "af_paid_pending", "rfd", "total")}}

    # Journey order, not count order -- same idiom as by_age below.
    by_step = sorted(breakdown(rows, lambda r: step_label(r["current_step"])),
                     key=lambda o: step_order_index(o["name"]))
    by_lender = breakdown(rows, lambda r: I.lender_name(r["lender"]))
    by_channel = breakdown(rows, lambda r: r["channel"] or "unknown")
    order = {lab: i for i, (lab, _, _) in enumerate(AGE_BUCKETS)}
    by_age = sorted(breakdown(rows, lambda r: age_bucket(r["days_waiting"]) or "unknown"),
                    key=lambda o: order.get(o["name"], 99))
    lst = f.get("list") or "all"
    list_title = {"all": "Customers in the funnel", "af_not_paid": "Signed up — AF not paid",
                  "af_paid_pending": "AF paid — not disbursed", "rfd": "Ready for disbursal"}[lst]
    note = (f"Window: {wtxt} (journey start date, IST). State: now (journey facts). One row per customer and list.")
    return {
        "window": {"from": lo, "to": hi, "win": f.get("win") or "5d"},
        "kpis": [
            I.kpi("Signed up — AF not paid", T["af_not_paid"], note=f"waiting at the AF step · {wtxt}",
                  group="In the funnel now"),
            I.kpi("AF paid — not disbursed", T["af_paid_pending"], note="not rejected, loan not active / closed"),
            I.kpi("…of which ready for disbursal", T["rfd"], note="at the disbursement step with a loan"),
            I.kpi("Waiting 8+ days — AF not paid", T["old_a"], note="since signup", group="Ageing"),
            I.kpi("Waiting 8+ days — AF paid", T["old_b"], note="since the AF payment"),
            I.kpi("Repeat customers in the lists", T["repeat_a"] + T["repeat_b"],
                  note=f"AF not paid {T['repeat_a']:,} · AF paid {T['repeat_b']:,}"),
        ],
        "sections": [
            I.table("By current journey step", [I.col("name", "Step", "text"), *bcols], by_step,
                    total=total_row(by_step), note=note),
            I.table("By lender", [I.col("name", "Lender", "text"), *bcols], by_lender, total=total_row(by_lender),
                    note="Lender assigned on the journey / KYC. 'No lender' = not assigned yet (typical before the AF step)."),
            I.table("By channel", [I.col("name", "Channel", "text"), *bcols], by_channel, total=total_row(by_channel)),
            I.table("By days waiting", [I.col("name", "Waiting", "text"), *bcols], by_age, total=total_row(by_age),
                    note="AF not paid: days since signup. AF paid: days since the AF payment. Today = 0."),
            I.paged_table(list_title, TABLE_COLS, first, TABLE_ID, TABLE_SPEC,
                          note=note + " Name and mobile are masked unless you have the 'unmasked phone & name' "
                                      "permission. CSV downloads every matching row.",
                          empty="Nobody is in this list for the selected window and filters."),
        ],
        "needs": [],
    }
