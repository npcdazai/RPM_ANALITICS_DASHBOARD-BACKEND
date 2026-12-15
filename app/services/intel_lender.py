"""Lender — Mis_portal_manish/intel/metrics.py:369-434 (page_lender).

"For one lender, which channels give the most disbursals — and the most rejections?"

Signup cohort. The lender slicer picks WHICH lender's outcomes are counted; it
never shrinks the all-signup denominator of a channel. Page parameters:
top_mode / bottom_mode = count | pct.
"""
from app.core.database import run_query
from app.services import _intel_rules as R
from app.services._sql import intel as I


def page(f: dict) -> dict:
    rules = R.current()
    dim, dim_label = I.dim_col(f), f.get("dim_label", "Channel")
    fc = {k: v for k, v in f.items() if k != "lf"}           # channel slicer only

    # 15-Dec-2026: one lender can reach journey_facts under two legal
    # spellings, so the picker lists canonical names and every predicate
    # below matches each spelling behind the chosen one.
    col_expr, col_params = I.canonical_lender_expr("f.lender")
    b = I.Binder(dict(col_params))
    lenders = [x["lender"] for x in run_query(
        f"SELECT DISTINCT {col_expr} AS lender FROM {I.FACTS} f WHERE f.lender IS NOT NULL AND "
        f"{I.filters_sql(fc, b)} ORDER BY 1", b.params)]
    L = f.get("lf") if f.get("lf") in lenders else (lenders[0] if lenders else None)
    L_NAMES = R.lender_spellings(L)

    b = I.Binder({**I.base_params(f), "L": L_NAMES})
    grp = run_query(f"""
        SELECT f.{dim} AS name,
               COUNT(*) AS signups,
               COUNT(*) FILTER (WHERE f.lender = ANY(%(L)s) AND f.af_paid)         AS af,
               COUNT(*) FILTER (WHERE f.lender = ANY(%(L)s) AND f.submitted)       AS submitted,
               COUNT(*) FILTER (WHERE f.lender = ANY(%(L)s) AND f.disbursed)       AS disbursed,
               COUNT(*) FILTER (WHERE f.lender = ANY(%(L)s) AND f.lender_rejected) AS rejected,
               COALESCE(SUM(f.principal_amount) FILTER (WHERE f.lender = ANY(%(L)s) AND f.disbursed), 0) AS amount
        FROM {I.FACTS} f
        WHERE {I.filters_sql(fc, b)} AND {I.in_range('f.signup_at')} AND f.{dim} IS NOT NULL
        GROUP BY 1 ORDER BY 1""", b.params)
    rows = []
    for g in grp:
        s, af, sub, dis, rej = (int(g[k]) for k in ("signups", "af", "submitted", "disbursed", "rejected"))
        amt = float(g["amount"] or 0)
        rows.append({"name": g["name"], "signups": s, "af": af, "af_pct": I.r(af, s), "submitted": sub,
                     "disbursed": dis, "disb_pct": I.r(dis, s), "af_disb": I.r(dis, af), "amount": amt,
                     "ats": amt / dis if dis else None, "rejected": rej, "rej_pct": I.r(rej, s)})

    def rank(metric, count_key, mode):
        if mode == "pct":
            key = lambda x: (-(x[metric] or 0), -x[count_key], -x["signups"], x["name"])  # noqa: E731
        else:
            key = lambda x: (-x[count_key], -x[count_key], -x["signups"], x["name"])  # noqa: E731
        return sorted([x for x in rows if x["signups"] > 0 and x[count_key] > 0], key=key)[:5]

    top_mode, bottom_mode = f.get("top_mode", "count"), f.get("bottom_mode", "count")
    top = rank("disb_pct", "disbursed", top_mode)
    bot = rank("rej_pct", "rejected", bottom_mode)
    tr = {x["name"]: i + 1 for i, x in enumerate(top)}
    br = {x["name"]: i + 1 for i, x in enumerate(bot)}
    for x in rows:
        x["top_rank"], x["bottom_rank"] = tr.get(x["name"]), br.get(x["name"])
    if top_mode == "pct":
        rows.sort(key=lambda x: (-(x["disb_pct"] or 0), -x["disbursed"]))
    else:
        rows.sort(key=lambda x: (-x["disbursed"], -x["signups"]))
    T = {k: sum(x[k] for x in rows) for k in ("signups", "af", "submitted", "disbursed", "rejected")}
    T["disb_pct"], T["rej_pct"], T["af_pct"] = (I.r(T["disbursed"], T["signups"]), I.r(T["rejected"], T["signups"]),
                                                 I.r(T["af"], T["signups"]))
    T["amount"] = sum(x["amount"] for x in rows)
    T["af_disb"], T["ats"] = I.r(T["disbursed"], T["af"]), (T["amount"] / T["disbursed"] if T["disbursed"] else None)
    fit = top[0] if top else None

    b = I.Binder({**I.base_params(f), "L": L_NAMES})
    reasons = run_query(f"""
        SELECT LEFT(COALESCE(f.lender_rejection_reason, '(no reason recorded)'), 90) AS reason, COUNT(*) AS n
        FROM {I.FACTS} f
        WHERE {I.filters_sql(fc, b)} AND {I.in_range('f.signup_at')}
          AND f.lender = ANY(%(L)s) AND f.lender_rejected
        GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT 10""", b.params)

    short = (L or "").split(" ")[0]
    rc = [I.col("name", dim_label, "text"), I.col("signups", "Journeys started"), I.col("af", "AF paid"),
          I.col("af_pct", "AF / signups", "pct"), I.col("submitted", "Sent to lender"),
          I.col("disbursed", "Disbursed"), I.col("disb_pct", "Disbursed / signups", "pct"),
          I.col("af_disb", "AF→disbursed", "pct"), I.col("amount", "Disbursed ₹", "inr"),
          I.col("ats", "ATS ₹", "inr"), I.col("rejected", "Rejected"), I.col("rej_pct", "Rejected / signups", "pct")]
    return {
        "lenders": lenders, "lender": L,
        "kpis": [
            I.kpi("Top channel fit", fit["disbursed"] if fit else None,
                  note=(f"{fit['name']} · {fit['disb_pct']}% of {fit['signups']:,} signups" if fit else "no disbursals")),
            I.kpi(f"{short} disbursals", T["disbursed"], note="unique journeys"),
            I.kpi(f"{short} rejections", T["rejected"], note="recorded lender rejections"),
            I.kpi("Cohort signups", T["signups"], note=f"{T['submitted']:,} sent to this lender"),
            I.kpi(f"AF paid ({short})", T["af"],
                  note=f"{T['af_pct'] or 0:.1f}% of signups · users who paid AF with this lender"),
            I.kpi("AF paid → disbursed", T["af_disb"], "pct", f"{T['disbursed']:,} of {T['af']:,} AF payers"),
            I.kpi("ATS", T["ats"], "inr", f"₹{T['amount'] / 1e5:,.2f} L disbursed"),
        ],
        "sections": [
            I.lender_split(f, rules, basis="cohort"),
            I.table(f"Best performing — Top 5 by disbursal {'% of signups' if top_mode == 'pct' else 'count'}", rc, top,
                    control="top_mode", empty="No disbursals for this lender in the period."),
            I.table(f"Worst performing — Bottom 5 by rejection {'% of signups' if bottom_mode == 'pct' else 'count'}",
                    rc, bot, control="bottom_mode", empty="No lender rejections in the period."),
            I.table("All channels for this lender",
                    rc + [I.col("top_rank", "Top-5 rank"), I.col("bottom_rank", "Bottom-5 rank")], rows,
                    total=I.clean([{"name": "Total", **T}])[0], link="channel",
                    note="Denominator = ALL signups of the channel in the period (incl. never sent to this lender), "
                         "as specified. Rejection = recorded lender rejection (QuickMoney screening exits are not "
                         "counted)."),
            I.table("Top rejection reasons (this lender, cohort)", [I.col("reason", "Reason", "text"),
                                                                   I.col("n", "Journeys")],
                    [{"reason": x["reason"], "n": int(x["n"])} for x in reasons]),
        ],
    }
