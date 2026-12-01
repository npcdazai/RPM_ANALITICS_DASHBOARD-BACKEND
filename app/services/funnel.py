"""Funnel — Python logic. See docs/architecture/three-layer-refactor.md §5.

Domain constants (STAGES, SPLIT_FROM, _SPLIT_INDEX) live here, not in
repositories/, because the ordering drives all the downstream Python
derivations (fresh/repeat split, overall conversion, anchor stage). The
`.index()` lookup is order-dependent (POR §5, Phase 4 risk note) — do not
reorder STAGES without a payload baseline.

Route→route call fix (POR §5 trap 2):
  /data was a thin alias calling the /counts route function. The alias
  now lives in the router and calls `svc.counts(...)` so the HTTP layer
  is not re-entered.
"""
from app.repositories import funnel as repo


# ── Domain constants ─────────────────────────────────────────────────────────
# (step_code, display label). Order is the business-defined journey.
STAGES = [
    ("login_signup",            "Login/Sign-up"),
    ("personal_details",        "Basic Details"),
    ("assessment_fee_payment",  "A.F. Paid"),
    ("pan_verification",        "PAN Verification"),
    ("professional_details",    "Professional Details"),
    ("ekyc_ckyc",               "KYC"),
    ("selfie_match",            "Selfie"),
    ("address_submission",      "Address"),
    ("credit_queue",            "Credit Queue"),
    ("loan_application",        "Loan Offer"),
    ("bank_details",            "Bank Details"),
    ("agreement_signing",       "Agreement"),
    ("enach_mandate",           "NACH"),
    ("pdq_check",               "PDQ Check"),
    ("disbursement",            "Disbursed"),
]

# Fresh/Repeat is known only once a user has paid an assessment fee.
SPLIT_FROM = "assessment_fee_payment"
_SPLIT_INDEX = [c for c, _ in STAGES].index(SPLIT_FROM)


def _pct(num, den):
    return round(num / den * 100, 2) if den else None


# ── /stages — dispatch ───────────────────────────────────────────────────────
def stages(date_from, date_to, mode: str) -> dict:
    """Mode-based dispatch. Router has already validated `mode`."""
    if mode == "cohort":
        return _stages_cohort(date_from, date_to)
    return _activity(date_from, date_to)


def _stages_cohort(date_from, date_to) -> dict:
    codes = [c for c, _ in STAGES]
    rows = repo.fetch_stages_cohort(date_from, date_to, codes)
    by_code = {codes[r["idx"] - 1]: r for r in rows}

    stages_list, prev = [], None
    top = by_code.get(STAGES[0][0], {}).get("completed", 0)

    for i, (code, label) in enumerate(STAGES):
        r = by_code.get(code, {})
        users = r.get("completed", 0)
        splittable = i >= _SPLIT_INDEX
        stages_list.append({
            "stage": label,
            "step_code": code,
            "journeys": users,
            "fresh": r.get("fresh", 0) if splittable else None,
            "repeat": r.get("repeat_n", 0) if splittable else None,
            "splittable": splittable,
            "unmatched": r.get("unmatched", 0),
            "rejected_here": r.get("rejected_here", 0),
            "pending_here": r.get("pending_here", 0),
            "stage_conversion": _pct(users, prev) if prev is not None else None,
            "overall_conversion": _pct(users, top),
        })
        prev = users

    return {
        "stages": stages_list,
        "summary": _build_summary(stages_list, use_journeys=True),
        "meta": {
            "date_from": date_from,
            "date_to": date_to,
            "split_from": SPLIT_FROM,
            "anchor_stage": "A.F. Paid",
            "mode": "cohort",
            "unit": "users",
            "source": "v_total_application_report",
            "cohort": "signup_day_ist",
        },
    }


def _activity(date_from, date_to) -> dict:
    rows = repo.fetch_activity(date_from, date_to)

    # The three card-backed stages take precedence over the steps table.
    counts, rejected = {}, {}
    for r in rows:
        if r["k"] == "rejected":
            rejected[r["code"]] = r["n"]
        elif r["k"] == "step" and r["code"] in counts:
            continue
        else:
            counts[r["code"]] = r

    stages_list, prev = [], None
    top = counts.get(STAGES[0][0], {}).get("n", 0)

    for i, (code, label) in enumerate(STAGES):
        r = counts.get(code, {})
        n, rep = r.get("n", 0), r.get("rep", 0)
        splittable = i >= _SPLIT_INDEX
        stages_list.append({
            "stage": label,
            "step_code": code,
            "journeys": n,
            "fresh": (n - rep) if splittable else None,
            "repeat": rep if splittable else None,
            "splittable": splittable,
            "unmatched": 0,
            "rejected_here": rejected.get(code, 0),
            "pending_here": 0,
            "stage_conversion": _pct(n, prev) if prev is not None else None,
            "overall_conversion": _pct(n, top),
        })
        prev = n

    return {
        "stages": stages_list,
        "summary": _build_summary(stages_list, use_journeys=True),
        "meta": {
            "date_from": date_from,
            "date_to": date_to,
            "split_from": SPLIT_FROM,
            "anchor_stage": "A.F. Paid",
            "mode": "activity",
            "unit": "events",
            "source": "core_users / billing_assessment_fees / "
                      "lending_loan_disbursements + journey_workflow_steps",
        },
    }


def _build_summary(stages_list, *, use_journeys: bool) -> dict:
    """Shared total/fresh/repeat summary builder for both modes."""
    by_stage = {s["step_code"]: s for s in stages_list}

    def _at(code, field):
        return by_stage.get(code, {}).get(field) or 0

    af, kyc, disb = SPLIT_FROM, "ekyc_ckyc", "disbursement"
    j = "journeys" if use_journeys else "journeys"
    return {
        "total": {
            "signups":   _at("login_signup", j),
            "af_paid":   _at(af, j),
            "kyc":       _at(kyc, j),
            "disbursed": _at(disb, j),
            "overall":   _pct(_at(disb, j), _at("login_signup", j)),
            "anchor":    "Sign-ups",
        },
        "fresh": {
            "signups":   None,
            "af_paid":   _at(af, "fresh"),
            "kyc":       _at(kyc, "fresh"),
            "disbursed": _at(disb, "fresh"),
            "overall":   _pct(_at(disb, "fresh"), _at(af, "fresh")),
            "anchor":    "A.F. Paid",
        },
        "repeat": {
            "signups":   None,
            "af_paid":   _at(af, "repeat"),
            "kyc":       _at(kyc, "repeat"),
            "disbursed": _at(disb, "repeat"),
            "overall":   _pct(_at(disb, "repeat"), _at(af, "repeat")),
            "anchor":    "A.F. Paid",
        },
    }


# ── /standing ────────────────────────────────────────────────────────────────
def standing(date_from, date_to) -> dict:
    rows = repo.fetch_standing(date_from, date_to)

    by_code = {r["step_code"]: r for r in rows if r["step_code"] is not None}
    unmatched = next((r["applications"] for r in rows if r["step_code"] is None), 0)
    unknown = sum(r["applications"] for c, r in by_code.items()
                  if c not in {code for code, _ in STAGES})

    placed = sum(r["applications"] for r in by_code.values())
    total = placed + unmatched

    stages_list = []
    for code, label in STAGES:
        r = by_code.get(code, {})
        apps = r.get("applications", 0)
        stages_list.append({
            "stage": label,
            "step_code": code,
            "applications": apps,
            "in_progress": r.get("in_progress", 0),
            "rejected": r.get("rejected", 0),
            "completed": r.get("completed", 0),
            "share": round(apps / placed * 100, 2) if placed else None,
        })

    return {
        "stages": stages_list,
        "summary": {
            "total": total,
            "placed": placed,
            "in_progress": sum(r.get("in_progress", 0) for r in by_code.values()),
            "rejected": sum(r.get("rejected", 0) for r in by_code.values()),
            "completed": sum(r.get("completed", 0) for r in by_code.values()),
            "unmatched": unmatched,
            "unknown_step": unknown,
        },
        "meta": {
            "date_from": date_from,
            "date_to": date_to,
            "mode": "standing",
            "unit": "applications",
            "source": "v_af_report_export + journey_workflows",
            "cohort": "payment_day_ist",
        },
    }


# ── /counts ──────────────────────────────────────────────────────────────────
def counts(date_from, date_to) -> dict:
    """Stage-wise funnel counts with optional date range filter."""
    signups = repo.fetch_counts_signups(date_from, date_to)
    kyc_initiated = repo.fetch_counts_kyc(date_from, date_to)
    fees_paid = repo.fetch_counts_fees(date_from, date_to)
    loans = repo.fetch_counts_loans(date_from, date_to)
    steps = repo.fetch_counts_steps(date_from, date_to)

    return {
        "signups":          signups,
        "kyc_initiated":    kyc_initiated,
        "fees_paid":        fees_paid,
        "kyc_verified":     steps["kyc_verified"],
        "loans_applied":    loans["loans_applied"],
        "bank_details":     steps["bank_details"],
        "agreement_signed": steps["agreement_signed"],
        "enach_done":       steps["enach_done"],
        "disbursed":        loans["disbursed"],
    }


# ── /months and /monthly ─────────────────────────────────────────────────────
def months() -> list[str]:
    rows = repo.fetch_months()
    return [r["month"] for r in rows]


def monthly() -> list[dict]:
    """Monthly funnel comparison — signups, kyc, fees_paid, loans per month."""
    signups_rows = repo.fetch_monthly_signups()
    kyc_rows = repo.fetch_monthly_kyc()
    fees_rows = repo.fetch_monthly_fees()
    loans_rows = repo.fetch_monthly_loans()
    disb_rows = repo.fetch_monthly_disbursed()

    kyc_map = {r["month"]: r["cnt"] for r in kyc_rows}
    fees_map = {r["month"]: r["cnt"] for r in fees_rows}
    loans_map = {r["month"]: r["cnt"] for r in loans_rows}
    disb_map = {r["month"]: r["cnt"] for r in disb_rows}

    return [
        {
            "month":     r["month"],
            "signups":   r["cnt"],
            "kyc":       kyc_map.get(r["month"], 0),
            "fees_paid": fees_map.get(r["month"], 0),
            "loans":     loans_map.get(r["month"], 0),
            "disbursed": disb_map.get(r["month"], 0),
        }
        for r in signups_rows
    ]
