"""Channel × lender — Mis_portal_manish/intel/metrics.py:437-462 (page_matrix).

"Which channel–lender combinations convert best once sent?"

Submission grain: journeys sent to a lender, by signup date (cohort) or by
send date (event). Conversion = disbursed / sent.
"""
from app.core.database import run_query
from app.services import _intel_rules as R
from app.services._sql import intel as I


def page(f: dict) -> dict:
    rules = R.current()
    dim, dim_label = I.dim_col(f), f.get("dim_label", "Channel")
    b = I.Binder(I.base_params(f))
    date_col = "f.submitted_at" if f["basis"] == "event" else "f.signup_at"
    cte = I.enriched_cte(f, rules, b, where=I.in_range(date_col) + " AND f.submitted")
    sql = f"""
        WITH {cte},
        _g AS (
            SELECT {dim} AS name, lender,
                   COUNT(*) AS submitted,
                   COUNT(*) FILTER (WHERE approved) AS approved,
                   COUNT(*) FILTER (WHERE lender_rejected) AS rejected,
                   COUNT(*) FILTER (WHERE disbursed) AS disbursed,
                   COALESCE(SUM(principal_amount) FILTER (WHERE disbursed), 0) AS amount,
                   AVG(principal_amount) FILTER (WHERE disbursed) AS ats,
                   COALESCE(SUM(qm_commission) FILTER (WHERE disbursed), 0) AS commission,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY EXTRACT(EPOCH FROM disbursed_at - submitted_at) / 86400.0)
                       FILTER (WHERE disbursed) AS tat
            FROM _e WHERE {dim} IS NOT NULL AND lender IS NOT NULL
            GROUP BY 1, 2
        )
        SELECT 'g' AS kind, name, lender, submitted, approved, rejected, disbursed, amount, ats, commission, tat
        FROM _g
        UNION ALL
        SELECT 't', NULL, NULL, COUNT(*), NULL, NULL, COUNT(*) FILTER (WHERE disbursed), NULL,
               AVG(principal_amount) FILTER (WHERE disbursed), NULL, NULL
        FROM _e"""
    res = run_query(sql, b.params)
    tot = next(x for x in res if x["kind"] == "t")
    rows = []
    for g in sorted((x for x in res if x["kind"] == "g"), key=lambda x: (str(x["name"]), str(x["lender"]))):
        sub, dis = int(g["submitted"]), int(g["disbursed"])
        rows.append({"name": g["name"], "lender": g["lender"], "submitted": sub, "approved": int(g["approved"]),
                     "rejected": int(g["rejected"]), "disbursed": dis, "conv": I.r(dis, sub),
                     "amount": float(g["amount"] or 0), "ats": float(g["ats"]) if dis else None,
                     "commission": float(g["commission"] or 0),
                     "tat": float(g["tat"]) if g["tat"] is not None else None})
    ok = [x for x in rows if x["submitted"] >= 15]
    best = max(ok, key=lambda x: x["conv"] or 0, default=None)
    sent, disb = int(tot["submitted"]), int(tot["disbursed"])
    return {
        "kpis": [
            I.kpi("Strongest fit (≥15 sent)", best["conv"] if best else None, "pct",
                  f"{best['name']} × {best['lender'].split(' ')[0]}" if best else ""),
            I.kpi("Sent to lenders", sent), I.kpi("Disbursed", disb),
            I.kpi("Sent → disbursed", I.r(disb, sent), "pct"),
            I.kpi("ATS", float(tot["ats"]) if disb else None, "inr"),
        ],
        "sections": [I.table(
            "Channel × lender (submission grain)",
            [I.col("name", dim_label, "text"), I.col("lender", "Lender", "text"), I.col("submitted", "Sent"),
             I.col("approved", "Approved"), I.col("rejected", "Rejected"), I.col("disbursed", "Disbursed"),
             I.col("conv", "Sent→disbursed", "pct"), I.col("amount", "Disbursed ₹", "inr"),
             I.col("ats", "ATS ₹", "inr"), I.col("commission", "QM commission ₹", "inr"),
             I.col("tat", "Median sent→disbursal", "days")],
            sorted(rows, key=lambda x: -x["submitted"]),
            note=("Basis: applications SENT in the period" if f["basis"] == "event" else "Basis: signup cohort")
                 + ". Conversion here = disbursed / sent (differs from the Lender page, which divides by all signups).")],
    }
