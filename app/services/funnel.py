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


# A.F. paid cohort funnel (02-Dec-2026): the journey after the fee, in order. A row's step codes are the
# journey_workflows.current_step values that mean "sitting at this stage".
COHORT_STAGES = [
    ("AF",                   ("assessment_fee_payment",)),
    ("PAN Verification",     ("pan_verification",)),
    ("Professional Details", ("professional_details",)),
    ("Consent Terms",        ("consent_terms",)),
    ("Consent Signing",      ("consent_signing",)),
    ("eKYC / CKYC",          ("ekyc_ckyc",)),
    ("Selfie Match",         ("selfie_match",)),
    ("Address Submission",   ("address_submission",)),
    ("Credit Queue",         ("credit_queue",)),
    ("Loan Application",     ("loan_application",)),
    ("Bank Details",         ("bank_details",)),
    ("Agreement Signing",    ("agreement_signing",)),
    ("eNACH Mandate",        ("enach_mandate",)),
    ("PDQ Check",            ("pdq_check",)),
    ("Disbursement",         ("disbursement",)),
]


def cohort_funnel(rows) -> dict:
    """A.F. paid cohort funnel from the /standing rows (one row per current_step with
    applications / in_progress / rejected / completed for the A.F.-paid population).

    Every A.F.-paid application sits at exactly one step, so walking the journey in order:
      AF Base(stage)        = applications that reached this stage = previous stage's Passed Forward
      WIP / Rejected        = applications sitting at this stage, in progress / rejected
      Passed Forward(stage) = AF Base - WIP - Rejected (Disbursement: '-'; its completed = disbursed)
    All percentages are a share of the TOTAL A.F.-paid applications, so the table never exceeds 100%
    and never climbs back up. Applications whose step is not on the list (an earlier step such as
    personal_details, an unknown new step, or no journey row at all) are shown in their own first
    row, so that total = sum(WIP) + sum(Rejected) + Completed always holds."""
    total = sum(int(r.get("applications") or 0) for r in rows)
    listed = {c for _, codes in COHORT_STAGES for c in codes}
    def agg(codes):
        g = [r for r in rows if r.get("step_code") in codes]
        return (sum(int(r.get("in_progress") or 0) for r in g), sum(int(r.get("rejected") or 0) for r in g),
                sum(int(r.get("completed") or 0) for r in g), sum(int(r.get("applications") or 0) for r in g))
    out, base = [], total
    other = [r for r in rows if r.get("step_code") not in listed]
    o_apps = sum(int(r.get("applications") or 0) for r in other)
    if o_apps:   # earlier / unknown step or no journey: they never got to the post-fee journey
        o_rej = sum(int(r.get("rejected") or 0) for r in other)
        out.append({"stage": "Other / earlier step", "base": base, "passed": base - o_apps,
                    "wip": o_apps - o_rej, "rejected": o_rej, "completed": 0})
        base -= o_apps
    for i, (label, codes) in enumerate(COHORT_STAGES):
        wip, rej, comp, apps = agg(codes)
        last = i == len(COHORT_STAGES) - 1
        if last:   # sitting at disbursement: completed = disbursed, the rest still in progress
            wip = apps - rej - comp
        out.append({"stage": label, "base": base, "passed": None if last else base - wip - rej,
                    "wip": wip, "rejected": rej, "completed": comp if last else 0})
        base -= wip + rej
    for r in out:
        for k in ("base", "passed", "wip", "rejected", "completed"):
            r[f"{k}_pct"] = _pct(r[k], total) if r[k] is not None else None
    disbursed = out[-1]["completed"]
    return {"total": total, "disbursed": disbursed, "disbursed_pct": _pct(disbursed, total), "rows": out}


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

    total = int(rows[0].get("cohort_users") or 0) if rows else 0
    # E2 (11-Dec-2026): Ready For Disbursal = cohort journeys in progress AT the disbursement step
    # and not disbursed (AF is paid by then) — the admin export's "Ready For Disbursement"
    rfd = int(by_code.get("disbursement", {}).get("pending_here") or 0)
    for st in stages_list:
        if st["step_code"] == "disbursement":
            st["ready_for_disbursal"] = rfd
    return {
        "ready_for_disbursal": rfd,
        "stages": stages_list,
        "summary": _build_summary(stages_list, use_journeys=True),
        "cohort_table": signup_cohort_table({r["idx"]: r for r in rows}, total),
        "meta": {
            "date_from": date_from,
            "date_to": date_to,
            "split_from": SPLIT_FROM,
            "anchor_stage": "A.F. Paid",
            "mode": "cohort",
            "unit": "journeys",
            "source": "journeys started in range (MIS signup) at their furthest point: step, AF payment, disbursed loan",
            "cohort": "signup_day_ist",
        },
    }


def signup_cohort_table(by_idx: dict, total: int) -> dict:
    """Sign-up cohort funnel in the same layout as the A.F. paid cohort funnel
    (02-Dec-2026): the users who signed up in the range, walked down the
    journey. Base(stage) = previous stage's Passed Forward; Passed Forward =
    users past this stage; Rejected = rejected at this stage; WIP = the rest of
    the base sitting at this stage (in progress, or a journey we cannot place:
    no journey row / unknown step). Disbursed: Completed = disbursed.
    Every % is a share of the whole cohort, so the table never exceeds 100%
    and never climbs back up; sum(WIP) + sum(Rejected) + Completed = cohort."""
    out, base, n = [], total, len(STAGES)
    for i, (_code, label) in enumerate(STAGES, start=1):
        r = by_idx.get(i, {})
        rej = min(int(r.get("rejected_here") or 0), base)
        done = int(r.get("completed") or 0)
        if i == n:
            comp = min(done, base - rej)
            out.append({"stage": label, "base": base, "passed": None,
                        "wip": base - rej - comp, "rejected": rej, "completed": comp})
            break
        passed = max(min(done, base - rej), 0)
        out.append({"stage": label, "base": base, "passed": passed,
                    "wip": base - passed - rej, "rejected": rej, "completed": 0})
        base = passed
    for row in out:
        for k in ("base", "passed", "wip", "rejected", "completed"):
            row[f"{k}_pct"] = _pct(row[k], total) if row[k] is not None else None
    disbursed = out[-1]["completed"] if out else 0
    return {"total": total, "disbursed": disbursed, "disbursed_pct": _pct(disbursed, total), "rows": out}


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
        "cohort_funnel": cohort_funnel(rows),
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
