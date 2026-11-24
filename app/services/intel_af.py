"""AF & attribution — Mis_portal_manish/intel/metrics.py:595-644 (page_af).

"What was paid, and which partner is entitled to a share?"
"""
from app.core.database import run_query
from app.services import _intel_rules as R
from app.services._sql import intel as I

AF_LENDER_METRICS = [("af_paid", "AF paid", "int"), ("new_af", "AF paid — fresh users", "int"),
                     ("repeat_af", "AF paid — repeat users", "int"), ("af_amount", "AF ₹", "inr"),
                     ("partner_share", "Partner AF share ₹", "inr"), ("af_retained", "AF retained ₹", "inr"),
                     ("disbursed", "Loans disbursed", "int"), ("af_to_disb_period", "AF paid → disbursed %", "pct")]


def page(f: dict) -> dict:
    rules = R.current()
    dim, dim_label = I.dim_col(f), f.get("dim_label", "Channel")
    sel_where = (I.in_range("af_at") if f["basis"] == "event" else I.in_range("signup_at")) + " AND af_paid"
    b = I.Binder(I.base_params(f))
    cte = I.enriched_cte(f, rules, b)
    res = run_query(f"""
        WITH {cte},
        _s AS (SELECT * FROM _e WHERE {sel_where})
        SELECT
          (SELECT json_agg(x) FROM (
              SELECT g AS grp, COUNT(*) AS n, COALESCE(SUM(af_amount), 0) AS af,
                     COALESCE(SUM(partner_share), 0) AS share, COALESCE(SUM(af_retained), 0) AS retained,
                     AVG(af_lag_days) AS avg_lag
              FROM _s, LATERAL (VALUES ('e', partner_eligible), ('l', partner_late), ('d', is_direct)) v(g, m)
              WHERE m GROUP BY g) x) AS ledger,
          (SELECT row_to_json(x) FROM (
              SELECT COUNT(*) AS n, COALESCE(SUM(af_amount), 0) AS af, COALESCE(SUM(partner_share), 0) AS share,
                     COALESCE(SUM(af_retained), 0) AS retained, COUNT(*) FILTER (WHERE disbursed) AS disbursed
              FROM _s) x) AS tot,
          (SELECT row_to_json(x) FROM (
              SELECT COUNT(*) AS n, COUNT(*) FILTER (WHERE af_paid) AS af
              FROM _e WHERE {I.in_range('signup_at')}) x) AS coh,
          (SELECT json_agg(x ORDER BY x.amount) FROM (
              SELECT af_amount AS amount, COUNT(*) AS n, SUM(af_amount) AS af
              FROM _s WHERE af_amount IS NOT NULL GROUP BY 1) x) AS amt,
          (SELECT json_agg(x) FROM (
              SELECT {dim} AS name, COUNT(*) AS n, COUNT(*) FILTER (WHERE partner_eligible) AS eligible,
                     COUNT(*) FILTER (WHERE partner_late) AS late, COALESCE(SUM(af_amount), 0) AS af,
                     COALESCE(SUM(partner_share), 0) AS share, COALESCE(SUM(af_retained), 0) AS retained,
                     percentile_cont(0.5) WITHIN GROUP (ORDER BY af_lag_days) AS median_lag
              FROM _s WHERE {dim} IS NOT NULL GROUP BY 1) x) AS by_ch,
          (SELECT row_to_json(x) FROM (
              SELECT COUNT(*) FILTER (WHERE age <= 30) AS inside,
                     COUNT(*) FILTER (WHERE age >= 25 AND age <= 30) AS near,
                     COUNT(*) FILTER (WHERE age > 30) AS expired
              FROM (SELECT FLOOR(EXTRACT(EPOCH FROM now() - signup_at) / 86400) AS age FROM _e
                    WHERE NOT af_paid AND NOT is_direct AND NOT COALESCE(is_rejected, FALSE)) u) x) AS inv
        """, b.params)[0]

    led = {x["grp"]: x for x in res["ledger"] or []}

    def grp(code, name):
        x = led.get(code)
        if not x:
            return {"group": name, "n": 0, "af": 0.0, "share": 0.0, "retained": 0.0, "avg_lag": None}
        return {"group": name, "n": int(x["n"]), "af": float(x["af"]), "share": float(x["share"]),
                "retained": float(x["retained"]), "avg_lag": x["avg_lag"]}

    ledger = [grp("e", "Partner lead, AF within window"), grp("l", "Partner lead, AF after window"),
              grp("d", "Company direct")]
    t = res["tot"]
    tot = {"group": "Total", "n": int(t["n"]), "af": float(t["af"]), "share": float(t["share"]),
           "retained": float(t["retained"])}
    n_sel, n_dis = int(t["n"]), int(t["disbursed"])
    amt = [{"amount": float(x["amount"]), "n": int(x["n"]), "af": float(x["af"]), "share": I.r(int(x["n"]), n_sel)}
           for x in res["amt"] or []]
    by_ch = sorted(sorted(res["by_ch"] or [], key=lambda x: str(x["name"])), key=lambda x: -x["n"])
    inv = res["inv"]
    ac = [I.col("group", "Group", "text"), I.col("n", "AF payments"), I.col("af", "AF ₹", "inr"),
          I.col("share", "Partner share ₹", "inr"), I.col("retained", "QM retained ₹", "inr"),
          I.col("avg_lag", "Avg days signup→AF", "days")]
    return {
        "kpis": [
            I.kpi("AF collected", tot["af"], "inr", f"{tot['n']:,} payments"),
            I.kpi("Partner AF share", tot["share"], "inr"),
            I.kpi("AF retained", tot["retained"], "inr", "before costs — not profit"),
            I.kpi("Signup → AF (cohort)", I.r(int(res["coh"]["af"]), int(res["coh"]["n"])), "pct"),
            I.kpi("Avg AF paid", tot["af"] / tot["n"] if tot["n"] else None, "inr", "actual amounts, variable"),
            I.kpi("AF paid → disbursed", I.r(n_dis, n_sel), "pct",
                  f"{n_dis:,} of these {n_sel:,} AF payers disbursed so far"),
        ],
        "sections": [
            I.lender_split(f, rules, title="AF by lender", metrics=AF_LENDER_METRICS),
            I.table("AF entitlement ledger", ac, ledger, total=I.clean([tot])[0],
                    note="Partners share AF only (never lender commission). Eligibility: paid within the channel's "
                         "window of signup; rate picked by payment date from Commercial rules."),
            I.table(f"By {dim_label}", [I.col("name", dim_label, "text"), I.col("n", "AF paid"),
                                        I.col("eligible", "Within window"), I.col("late", "Late"),
                                        I.col("af", "AF ₹", "inr"), I.col("share", "Partner share ₹", "inr"),
                                        I.col("retained", "Retained ₹", "inr"),
                                        I.col("median_lag", "Median days to pay", "days")],
                    by_ch, link="channel"),
            I.table("AF amount actually paid", [I.col("amount", "AF amount ₹", "inr"), I.col("n", "Payments"),
                                                I.col("share", "% of payments", "pct"),
                                                I.col("af", "Total ₹", "inr")], amt),
            I.table("Unpaid partner leads (all history, as of now)",
                    [I.col("bucket", "Bucket", "text"), I.col("n", "Journeys")],
                    [{"bucket": "Inside window (≤30 days)", "n": int(inv["inside"])},
                     {"bucket": "Near expiry (day 25–30)", "n": int(inv["near"])},
                     {"bucket": "Expired (>30 days)", "n": int(inv["expired"])}]),
        ],
    }
