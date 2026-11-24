"""Standards — Mis_portal_manish/intel/ops.py:854-901 (STANDARDS, standards_meta,
page_standards) + its "What's needed" (metrics.ops_needs, metrics.py:1768-1770).

"What is a good ratio? Set the benchmarks that colour every tab green or red."
Reads analytics.journey_facts (cohort agg) and analytics.loan_book /
analytics.loan_payments (collection %, on-time %, NPA %).
"""
from app.core.database import run_query
from app.services import _intel_rules as R
from app.services._sql import intel as I
from app.services._sql.loan_book import loan_book_cte

# key, label, direction, column keys / KPI label words it applies to (ops.py:854-865)
STANDARDS = [
    ("signup_to_af", "Signup → AF %", "higher", ["signup_to_af", "af_rate", "af_pct", "signups_to_af"], ["signup → af", "signup→af"]),
    ("af_to_disb", "AF → disbursal %", "higher", ["af_to_disb", "af_to_disb_period", "af_disb"], ["af → disb", "af paid → disb", "af→disb"]),
    ("signup_to_disb", "Signup → disbursal %", "higher", ["signup_to_disb", "disb_rate", "disb_pct"], ["signup → disb", "signup→disb"]),
    ("sent_to_disb", "Sent to lender → disbursed %", "higher", ["conv"], ["sent → disb"]),
    ("lender_rej", "Lender rejected / signups %", "lower", ["rej_pct"], ["rejected / signups"]),
    ("coll_pct", "Collection %", "higher", ["coll_pct"], ["collection %"]),
    ("ontime_pct", "Paid on or before due date %", "higher", ["ontime_pct"], ["paid on or before"]),
    ("npa_pct", "NPA % of loans", "lower", ["npa_pct"], ["npa accounts"]),
    ("res_pct", "Collection resolution %", "higher", ["res_pct"], ["resolution"]),
    ("api_success", "API success %", "higher", ["success"], []),
]


def standards_meta(rules: dict) -> list[dict]:
    st = rules.get("standards") or {}
    return [{"key": k, "label": lab, "direction": st.get(k, {}).get("direction", dr),
             "value": st.get(k, {}).get("value"), "cols": cols, "kpis": kp}
            for k, lab, dr, cols, kp in STANDARDS]


def _book_filter(f: dict, b: I.Binder) -> str:
    """Global slicers on the loan book (it carries channel / campaign_family / lender)."""
    parts = ["TRUE"]
    if f.get("channel"):
        parts.append(f"lb.{I.dim_col(f)} = {b(f['channel'])}")
    if f.get("lf"):
        parts.append("lb.lender IS NULL" if f["lf"] == "none" else f"lb.lender = {b(f['lf'])}")
    return " AND ".join(parts)


def page(f: dict) -> dict:
    rules = R.current()
    a = I.agg(f, rules, basis="cohort")
    b = I.Binder(I.base_params(f))
    c = run_query(f"""
        SELECT COUNT(*) AS n, COUNT(*) FILTER (WHERE f.submitted) AS sent,
               COUNT(*) FILTER (WHERE f.submitted AND f.disbursed) AS sent_disb,
               COUNT(*) FILTER (WHERE f.lender_rejected) AS rej
        FROM {I.FACTS} f
        WHERE {I.filters_sql(f, b)} AND {I.in_range('f.signup_at')}""", b.params)[0]
    b2 = I.Binder({**I.base_params(f), "npa_days": int(rules.get("npa_days") or 90)})
    lbf = _book_filter(f, b2)
    book = run_query(f"""
        WITH {loan_book_cte()},
        lb AS (SELECT * FROM _lb)
        SELECT COUNT(*) AS loans,
               COUNT(*) FILTER (WHERE lb.is_npa) AS npa,
               SUM(lb.collected) FILTER (WHERE {I.in_range('lb.due_at')}) AS due_collected,
               SUM(lb.repay_amount) FILTER (WHERE {I.in_range('lb.due_at')}) AS due_amount,
               (SELECT COUNT(*) FROM analytics.loan_payments p JOIN lb x USING (loan_id)
                 WHERE {lbf.replace('lb.', 'x.')}) AS pays,
               (SELECT COUNT(*) FROM analytics.loan_payments p JOIN lb x USING (loan_id)
                 WHERE {lbf.replace('lb.', 'x.')} AND p.paid_at::date <= x.due_at::date) AS ontime
        FROM lb WHERE {lbf}""", b2.params)[0]
    actual = {"signup_to_af": a["signup_to_af"], "af_to_disb": a["af_to_disb"], "signup_to_disb": a["signup_to_disb"],
              "sent_to_disb": I.r(c["sent_disb"], c["sent"]), "lender_rej": I.r(c["rej"], c["n"]),
              "coll_pct": I.r(float(book["due_collected"] or 0), float(book["due_amount"] or 0)),
              "ontime_pct": I.r(book["ontime"], book["pays"]) if book["pays"] else None,
              "npa_pct": I.r(book["npa"], book["loans"]), "res_pct": None, "api_success": None}
    rows = []
    for s in standards_meta(rules):
        v, sv = actual.get(s["key"]), s["value"]
        ok = None if v is None or sv is None else (v >= sv if s["direction"] == "higher" else v <= sv)
        rows.append({"key": s["key"], "label": s["label"],
                     "direction": "Higher is better" if s["direction"] == "higher" else "Lower is better",
                     "standard": sv, "actual": v, "gap": None if v is None or sv is None else v - sv,
                     "status": None if ok is None else ("met" if ok else "short")})
    needs = []
    if not rules.get("standards"):
        needs.append(I.need("Standard ratios", "no ratio is coloured green / red on any tab yet",
                            "enter your standard % for each ratio above and Save"))
    return {"standards": standards_meta(rules), "kpis": [],
            "sections": [I.table("Standards vs actual (selected period, signup cohort)",
                                 [I.col("label", "Ratio", "text"), I.col("direction", "Rule", "text"),
                                  I.col("standard", "Standard %", "pct"), I.col("actual", "Actual %", "pct"),
                                  I.col("gap", "Gap (pp)", "pp"), I.col("status", "Status", "status")], rows,
                                 note="Set or change standards in the form above. Every tab then colours these ratios: green = meets the "
                                      "standard, red = below it (or above it for 'lower is better' ratios such as rejections and NPA).")],
            "needs": needs}
