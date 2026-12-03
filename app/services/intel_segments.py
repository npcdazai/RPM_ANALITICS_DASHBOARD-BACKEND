"""Customer segments — Mis_portal_manish/intel/metrics.py:683-724 (page_segments)
plus the wrapper at :1711 (the `needs` list).

"How do customer groups differ in conversion and revenue?"

Signup cohort, one segment dimension at a time (page parameter `segment`).
Only bands / categories are returned — never a raw date of birth or pincode.
"""
from app.core.database import run_query
from app.services import _intel_rules as R
from app.services._sql import intel as I

DIMS = {"employment_type": "Employment", "income_range": "Income", "gender": "Gender", "age_band": "Age",
        "state": "State", "repeat": "Customer history"}

_MISSING = {"employment_type": "Not captured yet (before professional details)",
            "income_range": "Not captured yet (before professional details)",
            "gender": "Not captured yet (personal details not filled)",
            "age_band": "Not captured yet (personal details not filled)",
            "state": "Not captured yet (before address step)"}

_INCOME_ORDER = {"upto-10000": 0, "10001-25000": 1, "25001-50000": 2, "50001-100000": 3, "above-100000": 4}

# Age in years exactly as the portal computes it: whole days between DOB and
# signup ÷ 365.25; bands (0,25], (25,35], (35,45], (45,55], (55,120].
_AGE = "(FLOOR(EXTRACT(EPOCH FROM signup_at - dob::timestamp) / 86400) / 365.25)"
_SEG_EXPR = {
    "employment_type": "NULLIF(employment_type, 'unknown')",
    "income_range": "NULLIF(income_range, 'unknown')",
    "gender": "NULLIF(gender, 'unknown')",
    "state": "NULLIF(state, 'unknown')",
    "age_band": (f"CASE WHEN {_AGE} > 0 AND {_AGE} <= 25 THEN '≤25' "
                 f"WHEN {_AGE} > 25 AND {_AGE} <= 35 THEN '26–35' "
                 f"WHEN {_AGE} > 35 AND {_AGE} <= 45 THEN '36–45' "
                 f"WHEN {_AGE} > 45 AND {_AGE} <= 55 THEN '46–55' "
                 f"WHEN {_AGE} > 55 AND {_AGE} <= 120 THEN '56+' END"),
    "repeat": (f"CASE WHEN signup_at > (SELECT MIN(a.signup_at) FROM {I.FACTS} a WHERE a.user_id = _e.user_id) "
               "THEN 'Re-application' ELSE 'First application' END"),
}

NEEDS = [I.need("Bureau score in the segments",   # 01-Dec-2026: scores exist now (56k KYCs since late Oct)
                "kyc_credit_scores now has real scores for ~56k KYCs, but journey_facts has no score column yet",
                "add kyc_credit_scores.score to journey_facts (rollup) and a 'Bureau score' segment, as on the QM portal"),
         I.need("Exact income amount", "only the income RANGE is captured; kyc_employment.monthly_income is empty for every customer",
                "backend to store the declared monthly income in kyc_employment.monthly_income"),
         I.need("Loan purpose", "every application says 'other' / 'Pre-approved limit utilization'",
                "capture the real purpose in the app")]


def page(f: dict) -> dict:
    rules = R.current()
    dim = f.get("segment") if f.get("segment") in DIMS else "employment_type"
    missing = _MISSING.get(dim, "unknown")
    b = I.Binder({**I.base_params(f), "missing": missing})
    cte = I.enriched_cte(f, rules, b, where=I.in_range("f.signup_at"))
    res = run_query(f"""
        WITH {cte}
        SELECT COALESCE({_SEG_EXPR[dim]}, %(missing)s) AS seg,
               COUNT(*) AS signups,
               COUNT(*) FILTER (WHERE af_paid) AS af_paid,
               COUNT(*) FILTER (WHERE lender_rejected) AS rejected,
               COUNT(*) FILTER (WHERE disbursed) AS disbursed,
               COUNT(*) FILTER (WHERE disbursed AND af_paid) AS af_disb_n,
               AVG(principal_amount) FILTER (WHERE disbursed) AS ticket,
               COALESCE(SUM(af_retained), 0) + COALESCE(SUM(qm_commission), 0) AS revenue,
               COUNT(employment_type) AS with_profile,
               COALESCE(SUM(principal_amount) FILTER (WHERE disbursed), 0) AS principal_sum
        FROM _e GROUP BY 1""", b.params)
    rows = []
    for g in sorted(res, key=lambda x: str(x["seg"])):
        s, af, dis = int(g["signups"]), int(g["af_paid"]), int(g["disbursed"])
        rows.append({"seg": g["seg"], "signups": s, "af_paid": af, "af_rate": I.r(af, s),
                     "rejected": int(g["rejected"]), "disbursed": dis, "disb_rate": I.r(dis, s),
                     "af_disb": I.r(int(g["af_disb_n"]), af),
                     "ticket": float(g["ticket"]) if dis else None, "revenue": float(g["revenue"] or 0)})
    if dim == "income_range":
        rows.sort(key=lambda x: (_INCOME_ORDER.get(x["seg"], 9), -x["signups"]))
    else:
        rows.sort(key=lambda x: -x["signups"])
    n = sum(int(g["signups"]) for g in res)
    af_n = sum(int(g["af_paid"]) for g in res)
    afd = sum(int(g["af_disb_n"]) for g in res)
    dis_n = sum(int(g["disbursed"]) for g in res)
    prin = sum(float(g["principal_sum"] or 0) for g in res)
    return {
        "segments": DIMS, "segment": dim,
        "kpis": [
            I.kpi("Cohort signups", n),
            I.kpi("With profile data", sum(int(g["with_profile"]) for g in res),
                  note="employment/gender/state captured at KYC"),
            I.kpi("AF paid → disbursed", I.r(afd, af_n), "pct"),
            I.kpi("ATS", prin / dis_n if dis_n else None, "inr"),
        ],
        "sections": [I.table(
            f"By {DIMS[dim].lower()}",
            [I.col("seg", DIMS[dim], "text"), I.col("signups", "Journeys started"), I.col("af_paid", "AF paid"),
             I.col("af_rate", "Signup→AF", "pct"), I.col("rejected", "Lender rejected"),
             I.col("disbursed", "Disbursed"), I.col("disb_rate", "Signup→disb.", "pct"),
             I.col("af_disb", "AF→disb.", "pct"), I.col("ticket", "ATS ₹", "inr"),
             I.col("revenue", "Retained AF + commission ₹", "inr")], rows[:60], control="segment",
            note="Income = monthly income range declared at KYC (employment step), so it is only known for "
                 "customers who reached KYC (professional-details step, ~7 min after AF) — 'Not captured yet' = "
                 "people who have not reached that step.  Bureau score is not populated yet; loan purpose is the "
                 "same for every application ('other' / 'Pre-approved limit utilization'), so it is not offered.")],
        "needs": NEEDS,
    }
