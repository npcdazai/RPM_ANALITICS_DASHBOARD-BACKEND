"""Channel performance — Mis_portal_manish/intel/metrics.py:332-366 (page_channels).

"Which sources produce leads, AF, disbursals and money?"

Reference implementation for the intel page services: `page(f)` takes the
portal's filter dict and returns {kpis, sections}, with the portal's labels,
titles, row keys and rounding, computed from analytics.journey_facts.
"""
from app.core.database import run_query
from app.services import _intel_rules as R
from app.services._sql import intel as I

# metrics.py:258-262
FIN_COLS = [I.col("signups", "Signups"), I.col("af_paid", "AF paid"), I.col("signup_to_af", "Signup→AF", "pct"),
            I.col("af_amount", "AF ₹", "inr"), I.col("partner_share", "Partner AF share ₹", "inr"),
            I.col("af_retained", "AF retained ₹", "inr"), I.col("submitted", "Sent to lender"),
            I.col("disbursed", "Disbursed"), I.col("af_to_disb", "AF→disb.", "pct"),
            I.col("signup_to_disb", "Signup→disb.", "pct"),
            I.col("principal", "Principal ₹ (lender's)", "inr"), I.col("avg_ticket", "ATS ₹", "inr"),
            I.col("qm_commission", "QM commission ₹", "inr")]


def _lender_outcomes(f: dict, names: list[str]) -> list[dict]:
    """Per (source, lender) with any journey sent to the lender — signup
    cohort, global slicers applied (metrics.py:345-356)."""
    if not names:
        return []
    b = I.Binder(I.base_params(f))
    dim = I.dim_col(f)
    rows = run_query(f"""
        SELECT f.{dim} AS name, f.lender,
               COUNT(*) FILTER (WHERE f.af_paid)          AS af,
               COUNT(*) FILTER (WHERE f.submitted)        AS submitted,
               COUNT(*) FILTER (WHERE f.approved)         AS approved,
               COUNT(*) FILTER (WHERE f.lender_rejected)  AS rejected,
               COUNT(*) FILTER (WHERE f.disbursed)        AS disbursed,
               COALESCE(SUM(f.principal_amount) FILTER (WHERE f.disbursed), 0) AS amount,
               AVG(f.principal_amount) FILTER (WHERE f.disbursed) AS ats
        FROM {I.FACTS} f
        WHERE {I.filters_sql(f, b)} AND {I.in_range('f.signup_at')}
          AND f.{dim} = ANY({b(names)}) AND f.lender IS NOT NULL
        GROUP BY 1, 2
        HAVING COUNT(*) FILTER (WHERE f.submitted) > 0""", b.params)
    by = {(r["name"], r["lender"]): r for r in rows}
    lenders = sorted({r["lender"] for r in rows})
    out = []
    for n in names:                       # portal order: source rank, then lender name
        for L in lenders:
            x = by.get((n, L))
            if not x:
                continue
            dis, sub, af = int(x["disbursed"]), int(x["submitted"]), int(x["af"])
            out.append({"name": n, "lender": L, "af": af, "submitted": sub, "approved": int(x["approved"]),
                        "rejected": int(x["rejected"]), "disbursed": dis,
                        "conv": I.r(dis, sub), "af_disb": I.r(dis, af),
                        "amount": float(x["amount"] or 0), "ats": float(x["ats"]) if dis else None})
    return out


# The "signups" count here is journeys started in the range (one user can
# start several), not unique users like the Overview's Sign Ups card: labelled
# so on this page (03-Dec-2026). FIN_COLS itself is shared and unchanged.
JOURNEYS_LABEL = "Journeys started"
LEDGER_COLS = [I.col("signups", JOURNEYS_LABEL) if c["key"] == "signups" else c for c in FIN_COLS]

# AF paid split by the fee price actually paid (03-Dec-2026): ₹1 promo, ₹99,
# ₹199, anything else. Same rows as "AF paid" (same filters, basis and AF
# mask), so the four counts add up to it. "Other price" is shown only when
# some fee in view was not ₹1/₹99/₹199.
AF_PRICE_COLS = [I.col("af_p1", "AF @ ₹1 (promo)"), I.col("af_p99", "AF @ ₹99"), I.col("af_p199", "AF @ ₹199")]
AF_OTHER_COL = I.col("af_pother", "AF other price")
AF_PRICE_KEYS = ("af_p1", "af_p99", "af_p199", "af_pother")


def _af_by_price(f: dict, rules: dict, dim: str) -> dict:
    """{key: {af_p1, af_p99, af_p199, af_pother}} per ledger key; the None key
    is kept so the total (sum over every key) matches the ledger's Total row."""
    basis = f["basis"]
    b = I.Binder({"d0": f["d0"], "d1": f["d1"]})
    cte = I.enriched_cte(f, rules, b, where=I.window_sql(basis))
    af = I.masks(basis)["af"]
    rows = run_query(f"""
        WITH {cte}
        SELECT {dim} AS _key,
               COUNT(*) FILTER (WHERE {af} AND af_amount <= 1)                      AS af_p1,
               COUNT(*) FILTER (WHERE {af} AND af_amount = 99)                      AS af_p99,
               COUNT(*) FILTER (WHERE {af} AND af_amount = 199)                     AS af_p199,
               COUNT(*) FILTER (WHERE {af} AND (af_amount IS NULL
                                OR af_amount NOT IN (99, 199) AND af_amount > 1))   AS af_pother
        FROM _e GROUP BY 1""", b.params)
    return {r["_key"]: {k: int(r[k]) for k in AF_PRICE_KEYS} for r in rows}


def _ledger_cols(show_other: bool) -> list[dict]:
    out = []
    for c in LEDGER_COLS:
        out.append(c)
        if c["key"] == "af_paid":
            out += AF_PRICE_COLS + ([AF_OTHER_COL] if show_other else [])
    return out
LEDGER_NOTE = ("Conversion % always uses the signup cohort. Click a row to filter the whole dashboard to it. "
               "Journeys started counts journeys, not unique users (one user can start several). AF paid is "
               "split by the fee price paid (₹1 promo, ₹99, ₹199); AF ₹ is the total of those fees, so a ₹1 "
               "promo period adds many AF paid but little AF ₹. Disbursed is the signup cohort to date: journeys started in this range that have "
               "been disbursed so far, so it keeps rising as recent journeys progress.")


def page(f: dict) -> dict:
    rules = R.current()
    dim, dim_label = I.dim_col(f), f.get("dim_label", "Channel")
    cost_total = I.campaign_cost_total(f["d0"], f["d1"])
    rows = I.breakdown(f, rules, dim)
    if dim == "campaign_family":
        cf = I.campaign_cost_by_family(f["d0"], f["d1"])
        if cf:
            for row in rows:
                row["wa_cost"] = float(cf.get(row["name"], 0))
                row["net"] = row["af_amount"] + row["qm_commission"] - row["partner_share"] - row["wa_cost"]
    tot = I.agg(f, rules, with_costs=True, whatsapp_cost=cost_total)
    by_price = _af_by_price(f, rules, dim)
    for row in rows:
        row.update(by_price.get(row["name"], dict.fromkeys(AF_PRICE_KEYS, 0)))
    price_tot = {k: sum(v[k] for v in by_price.values()) for k in AF_PRICE_KEYS}
    cols = [I.col("name", dim_label, "text")] + _ledger_cols(price_tot["af_pother"] > 0)
    if dim == "campaign_family":
        cols += [I.col("wa_cost", "WhatsApp cost ₹", "inr"), I.col("net", "Net ₹", "inr")]
    lend = _lender_outcomes(f, [row["name"] for row in rows[:40]])
    return {
        "kpis": [I.kpi(f"{dim_label}s active", len(rows)), I.kpi(JOURNEYS_LABEL, tot["signups"]),
                 I.kpi("AF paid", tot["af_paid"]),
                 I.kpi("Disbursed", tot["disbursed"], note=f"ATS {I.inr(tot['avg_ticket'])}" if tot["disbursed"] else ""),
                 I.kpi("Signup→AF", tot["signup_to_af"], "pct"),
                 I.kpi("AF→disbursal", tot["af_to_disb"], "pct", "signup cohort"),
                 I.kpi("Signup→disbursal", tot["signup_to_disb"], "pct"),
                 I.kpi("ATS", tot["avg_ticket"], "inr", "average ticket size")],
        "sections": [
            I.lender_split(f, rules),
            I.table(f"{dim_label} ledger", cols, rows, total=I.clean([{"name": "Total", **tot, **price_tot}])[0], link="channel",
                    note=LEDGER_NOTE),
            I.table("Lender outcomes by source (signup cohort)",
                    [I.col("name", dim_label, "text"), I.col("lender", "Lender", "text"), I.col("af", "AF paid"),
                     I.col("submitted", "Sent"), I.col("approved", "Approved"), I.col("rejected", "Rejected"),
                     I.col("disbursed", "Disbursed"), I.col("af_disb", "AF→disbursed", "pct"),
                     I.col("conv", "Sent→disbursed", "pct"), I.col("amount", "Disbursed ₹", "inr"),
                     I.col("ats", "ATS ₹", "inr")], lend),
        ],
    }
