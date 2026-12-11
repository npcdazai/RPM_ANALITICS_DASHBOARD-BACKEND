"""Revenue & expenses — Mis_portal_manish/intel/metrics.py: gst_revenue (788-827),
_af_example (830-840), page_economics (850-941) and its wrapper (1622-1705:
charges from the loan book, manual expenses, needs), folded into one function.

"How does revenue turn into contribution and cash?"
"""
from __future__ import annotations

from app.core.database import run_query
from app.repositories import intel_expenses as exp_repo
from app.services import _intel_rules as R
from app.services import _paging as PG
from app.services._sql import intel as I
from app.services import intel_book_common as B

col, kpi, table, clean, inr = I.col, I.kpi, I.table, I.clean, I.inr

# ── Manual expenses table (paged in SQL) ─────────────────────────────────────
EXPENSES_ID = "expenses"
EXPENSES_COLS = [col("day", "Date", "text"), col("category", "Category", "text"),
                 col("description", "Description", "text"), col("amount", "Amount ₹", "inr"),
                 col("created_by", "Added by", "text"), col("id", "ID")]
EXPENSES_SPEC = PG.TableSpec(
    sortable={"day": "x.day", "category": "x.category", "amount": "x.amount", "created_by": "x.created_by",
              "id": "x.id"},
    default_sort="day", default_dir="desc", tiebreak="x.id",          # portal: ORDER BY day DESC, id DESC
    search=("x.category", "x.description", "x.created_by"))


def expenses_page(f: dict, req: PG.PageReq) -> dict:
    base = ("SELECT id, id AS _id, day, category, description, amount::float8 AS amount, created_by "
            "FROM qcm.intel_expenses WHERE day BETWEEN %(a)s::date AND %(b)s::date")
    try:
        out = PG.paged_query(base, {"a": f["d0"], "b": f["d1"]}, EXPENSES_SPEC, req, run=run_query)
    except Exception:  # noqa: BLE001 — table missing = no expenses (as exp_repo.expenses)
        return PG.envelope([], 0, req)
    out["rows"] = [dict(r, day=str(r["day"]), id=int(r["id"])) for r in out["rows"]]
    return out


# ── GST & net revenue (metrics.py:788-827) ───────────────────────────────────

def _period_lender_sets(f: dict) -> list[dict]:
    """Per lender (NULL = no lender): AF payments / amount and loans / principal of
    the period sets (metrics.py:843-847)."""
    b = I.Binder(I.base_params(f))
    flt = I.filters_sql(f, b, "f")
    if f["basis"] == "cohort":
        af_m = f"{I.in_range('f.signup_at')} AND f.af_paid"
        dis_m = f"{I.in_range('f.signup_at')} AND f.disbursed"
    else:
        af_m = f"{I.in_range('f.af_at')} AND f.af_paid"
        dis_m = f"{I.in_range('f.disbursed_at')} AND f.disbursed"
    return run_query(f"""
        SELECT f.lender,
               COUNT(*) FILTER (WHERE {af_m}) AS af_n,
               COALESCE(SUM(f.af_amount) FILTER (WHERE {af_m}), 0)::float AS af_customer,
               COUNT(*) FILTER (WHERE {dis_m}) AS loans,
               COALESCE(SUM(f.principal_amount) FILTER (WHERE {dis_m}), 0)::float AS loan_amt
        FROM {I.FACTS} f
        WHERE {flt} AND (({af_m}) OR ({dis_m}))
        GROUP BY 1""", b.params)


def gst_revenue(f: dict, rules: dict):
    g = rules.get("gst") or R.DEFAULTS["gst"]
    k = 1 + float(g["rate_pct"]) / 100
    taxable_int = g.get("interest_classification", "TAXABLE_SERVICE") == "TAXABLE_SERVICE"
    terms = {t["lender"]: t for t in g["lenders"]}
    default = {"af_mode": "direct", "pf_share_pct": 0.0, "interest_share_pct": 0.0}
    sets = _period_lender_sets(f)
    by = {s["lender"]: s for s in sets}
    named = sorted(s["lender"] for s in sets if s["lender"] is not None
                   and (s["af_n"] or s["loans"]))
    lenders = named + (["(no lender)"] if by.get(None) and by[None]["af_n"] else [])
    rows, T = [], {}
    for L in lenders:
        t = terms.get(L, default)
        s = by.get(None if L == "(no lender)" else L) or {}
        af_n = int(s.get("af_n") or 0)
        af_cust = float(s.get("af_customer") or 0)
        n_loans = 0 if L == "(no lender)" else int(s.get("loans") or 0)
        loan = 0.0 if L == "(no lender)" else float(s.get("loan_amt") or 0)
        af_gross = af_cust if t["af_mode"] == "direct" else af_cust / k
        pf_gross = loan * float(t["pf_share_pct"]) / 100
        int_gross = loan * float(t["interest_share_pct"]) / 100
        r = {"lender": L, "af_mode": "collected by QuickMoney" if t["af_mode"] == "direct" else "collected by lender, remitted ex-GST",
             "af_n": af_n, "af_customer": af_cust, "af_gross": af_gross, "af_rev": af_gross / k, "af_gst": af_gross - af_gross / k,
             "loans": n_loans, "loan_amt": loan, "pf_pct": float(t["pf_share_pct"]), "pf_gross": pf_gross, "pf_rev": pf_gross / k,
             "pf_gst": pf_gross - pf_gross / k, "int_pct": float(t["interest_share_pct"]), "int_gross": int_gross,
             "int_rev": int_gross / k if taxable_int else int_gross,
             "int_gst": (int_gross - int_gross / k) if taxable_int else 0.0}
        r["ats"] = loan / n_loans if n_loans else None
        r["net_rev"] = r["af_rev"] + r["pf_rev"] + r["int_rev"]
        r["gst"] = r["af_gst"] + r["pf_gst"] + r["int_gst"]
        r["gross"] = r["af_gross"] + r["pf_gross"] + r["int_gross"]
        rows.append(r)
    for key in rows[0] if rows else []:
        if isinstance(rows[0][key], (int, float)) and key not in ("pf_pct", "int_pct", "ats"):
            T[key] = sum((x[key] or 0) for x in rows)
    if rows:
        T["ats"] = T["loan_amt"] / T["loans"] if T.get("loans") else None
    else:
        T = {k_: 0.0 for k_ in ("af_customer", "af_gross", "af_rev", "af_gst", "pf_gross", "pf_rev", "pf_gst", "int_gross",
                                "int_rev", "int_gst", "net_rev", "gst", "gross", "loan_amt", "af_n", "loans")}
    return T, rows, taxable_int, float(g["rate_pct"])


def af_prices(f: dict, rules: dict) -> list[tuple[float, int]]:
    """[(fee, count)] of AF prices actually paid in the range (AF date, page
    filters), most paid first (03-Dec-2026: the fee changes, e.g. ₹1 promo /
    ₹99 / ₹199 repeat, so nothing here assumes a price). When no AF was paid in
    the range: the most recent fee paid anywhere, so the example still shows.
    Rare one-off prices (< 1% of fees paid) are left out."""
    b = I.Binder(I.base_params(f))
    rows = run_query(f"""
        WITH {I.enriched_cte(f, rules, b)}
        SELECT af_amount::float AS fee, COUNT(*) AS n FROM _e
        WHERE af_paid AND af_amount IS NOT NULL AND {I.in_range('af_at')}
        GROUP BY 1 ORDER BY 2 DESC, 1 DESC""", b.params)
    if rows:
        # main prices only: at least 1% of the fees paid (always the top one), at most 4
        total = sum(int(r["n"]) for r in rows)
        main = [r for i, r in enumerate(rows) if i == 0 or int(r["n"]) >= total / 100][:4]
        return [(float(r["fee"]), int(r["n"])) for r in main]
    last = run_query(f"""SELECT af_amount::float AS fee FROM {I.FACTS}
                         WHERE af_paid AND af_amount IS NOT NULL ORDER BY af_at DESC NULLS LAST LIMIT 1""")
    return [(float(last[0]["fee"]), 0)] if last else []


def _fee(v: float) -> str:
    return f"₹{v:,.0f}" if float(v).is_integer() else f"₹{v:,.2f}"


def af_example(rules: dict, af: float) -> list[dict]:
    g = rules.get("gst") or R.DEFAULTS["gst"]
    k = 1 + float(g["rate_pct"]) / 100
    rows = [{"line": "Customer pays"}, {"line": "Gross amount belonging to QuickMoney"},
            {"line": f"GST on QuickMoney's supply ({float(g['rate_pct']):g}%)"}, {"line": "QuickMoney revenue", "kind": "total"}]
    for i, t in enumerate(g["lenders"]):
        gross = round(af if t["af_mode"] == "direct" else af / k, 2)
        rev = round(gross / k, 2)
        for r, v in zip(rows, (af, gross, round(gross - rev, 2), rev)):
            r[f"l{i}"] = v
    return rows


# ── SQL pieces ───────────────────────────────────────────────────────────────

def _cash(f: dict, rules: dict) -> dict:
    b = I.Binder(I.base_params(f))
    cte = I.enriched_cte(f, rules, b)
    return run_query(f"""
        WITH {cte}
        SELECT COALESCE(SUM(af_amount) FILTER (WHERE {I.in_range('af_at')}), 0)::float AS af_cash,
               COALESCE(SUM(qm_commission) FILTER (WHERE {I.in_range('commission_due_at')}
                                                  AND commission_due_at <= now()), 0)::float AS com_cash,
               COALESCE(SUM(partner_share) FILTER (WHERE {I.in_range('partner_payout_at')}
                                                  AND partner_payout_at <= now()), 0)::float AS pay_cash,
               COALESCE(SUM(qm_commission) FILTER (WHERE disbursed AND commission_due_at > now()), 0)::float AS open_com,
               COALESCE(SUM(partner_share) FILTER (WHERE partner_eligible AND partner_payout_at > now()), 0)::float AS open_pay
        FROM _e""", b.params)[0]


def _daily(f: dict, rules: dict) -> list[dict]:
    """Per event day: agg(day, day, 'event', rules, cost) reduced to the four
    plotted series (metrics.py:891-896)."""
    b = I.Binder(I.base_params(f))
    cte = I.enriched_cte(f, rules, b, where=I.window_sql("event"))
    rows = run_query(f"""
        WITH {cte},
        _days AS (SELECT generate_series(%(d0)s::date, %(d1)s::date, interval '1 day')::date AS d),
        _s AS (SELECT signup_at::date AS d, COUNT(*) AS n FROM _e WHERE {I.in_range('signup_at')} GROUP BY 1),
        _a AS (SELECT af_at::date AS d, COUNT(*) AS n, SUM(af_amount) AS amt, SUM(partner_share) AS ps
               FROM _e WHERE af_paid AND {I.in_range('af_at')} GROUP BY 1),
        _x AS (SELECT disbursed_at::date AS d, COUNT(*) AS n, SUM(qm_commission) AS c
               FROM _e WHERE disbursed AND {I.in_range('disbursed_at')} GROUP BY 1)
        SELECT days.d, COALESCE(_s.n, 0) AS sig, COALESCE(_a.n, 0) AS af_n, COALESCE(_a.amt, 0)::float AS af_amt,
               COALESCE(_a.ps, 0)::float AS ps, COALESCE(_x.n, 0) AS dis_n, COALESCE(_x.c, 0)::float AS comm
        FROM _days days LEFT JOIN _s ON _s.d = days.d LEFT JOIN _a ON _a.d = days.d LEFT JOIN _x ON _x.d = days.d
        ORDER BY days.d""", b.params)
    wa_by_day: dict = {}
    for c in I.campaign_cost_rows(f["d0"], f["d1"]):
        wa_by_day[c["date"]] = wa_by_day.get(c["date"], 0.0) + float(c["cost"] or 0)
    cst = rules["costs"]
    out = []
    for r in rows:
        wa = wa_by_day.get(r["d"], 0.0) if cst.get("include_whatsapp_cost") else 0.0
        direct = (wa + r["sig"] * float(cst.get("per_signup") or 0) + r["af_n"] * float(cst.get("per_af") or 0)
                  + r["dis_n"] * float(cst.get("per_disbursal") or 0))
        revenue = r["af_amt"] + r["comm"]
        out.append({"date": r["d"].strftime("%d %b"), "af": r["af_amt"], "commission": r["comm"],
                    "cost": direct + r["ps"], "contribution": revenue - r["ps"] - direct})
    return out


def _charges(f: dict, rules: dict):
    """Charges = paid above the scheduled repayment, credited on the payment that
    crossed it (metrics.py:1627-1644)."""
    L = B.loans(f, int(rules.get("npa_days") or 90))
    byid = {x["loan_id"]: x for x in L}
    rep = B.payments(list(byid))
    prev: dict = {}
    ch = []
    for p in rep:                                   # paid_at order; per-loan order = cum order
        x = byid[p["loan_id"]]
        if x["repay_amount"] is None:
            continue
        over = max(p["cum"] - x["repay_amount"], 0.0)
        charge = over - prev.get(p["loan_id"], 0.0)
        prev[p["loan_id"]] = over
        if B.in_range(p["paid_at"], f["d0"], f["d1"]) and charge > 0:
            ch.append({"loan_id": p["loan_id"], "lender": x["lender"], "charge": charge})
    cs = {x["lender"]: x for x in (rules.get("charges_share") or [])}
    gst_k = 1 + float((rules.get("gst") or {}).get("rate_pct", 18)) / 100
    rows, tot = [], {"collected": 0.0, "lender": 0.0, "qm_gross": 0.0, "qm_gst": 0.0, "qm_rev": 0.0}
    for ln in sorted({c["lender"] for c in ch if c["lender"] is not None}):
        g = [c for c in ch if c["lender"] == ln]
        sh = float(cs.get(ln, {}).get("lender_share_pct", 0)) / 100
        coll = float(sum(c["charge"] for c in g))
        qm_g = coll * (1 - sh)
        r = {"name": I.lender_name(ln), "loans": len({c["loan_id"] for c in g}), "collected": coll,
             "lender_share_pct": sh * 100, "lender": coll * sh, "qm_gross": qm_g, "qm_gst": qm_g - qm_g / gst_k,
             "qm_rev": qm_g / gst_k}
        rows.append(r)
        for k in tot:
            tot[k] += r[k]
    return ch, rows, tot


# ── page ─────────────────────────────────────────────────────────────────────

def needs(rules, ex_tot, ch) -> list[dict]:
    n = []
    if not I.campaign_import_ok():   # 01-Dec-2026 (validation F4)
        n.append(I.need("WhatsApp campaign cost NOT loaded",
                        "the campaigns import has never succeeded, so WhatsApp cost is ₹0 and contribution is overstated",
                        "set CAMPAIGNS_API_URL + CAMPAIGNS_API_TOKEN (the MIS portal's read-only campaigns API; or CAMPAIGNS_DB_* for a direct campaign-DB connection) and the matching CAMPAIGN_PHONE_PEPPER in backend/.env, then restart the campaigns import worker"))
    c_ = rules.get("costs") or {}
    if not any(float(c_.get(k) or 0) for k in ("per_signup", "per_af", "per_disbursal", "overhead_per_month")) and not ex_tot:
        n.append(I.need("Operating costs", "contribution and operating result only deduct partner share and WhatsApp cost",
                        "add expenses with the form below, or per-unit costs / monthly overhead on Commercial rules"))
    if not rules.get("charges_share"):
        n.append(I.need("Charges sharing with lenders", "charges are treated as 100% QuickMoney's",
                        "set each lender's share of bounce / late charges on Commercial rules"))
    if not ch:
        n.append(I.need("Charges data", "no customer has paid a charge yet (first EMIs fall due mid-October)",
                        "nothing to do — fills in automatically"))
    return n


def page(f: dict) -> dict:
    rules = R.current()
    a = I.agg(f, rules, with_costs=True, whatsapp_cost=I.campaign_cost_total(f["d0"], f["d1"]))
    cash = _cash(f, rules)
    prices = af_prices(f, rules)
    price_txt = " / ".join(_fee(p_) for p_, _ in prices) or "the fee"
    G, glr, taxable_int, rate = gst_revenue(f, rules)
    ch, ch_rows, ch_tot = _charges(f, rules)
    ex = exp_repo.expenses(f["d0"], f["d1"])
    ex_tot = float(sum(e["amount"] for e in ex)) if ex else 0.0

    other_cost = a["direct_cost"] - a["whatsapp_cost"]
    contribution = G["net_rev"] - a["partner_share"] - a["whatsapp_cost"] - other_cost
    delta = ch_tot["qm_rev"] - ex_tot

    def L(line, amt, kind=""):
        return {"line": line, "amount": amt, "kind": kind}

    bridge = [
        L("INCOME (QuickMoney's own entitlement, GST-inclusive → net of GST)", None, "head"),
        L("Assessment fee paid by customers (all lenders)", G["af_customer"], "info"),
        L("AF — QuickMoney invoice incl. GST (Ruloans: AF paid; Fintree: AF ÷ 1.18 remitted by lender)", G["af_gross"]),
        L("   − GST 18% on AF", -G["af_gst"]),
        L("   = Net revenue — Assessment fees", G["af_rev"], "sub"),
        L("PF share incl. GST (loan × 12.5% Ruloans / 11.5% Fintree)", G["pf_gross"]),
        L("   − GST 18% on PF", -G["pf_gst"]),
        L("   = Net revenue — Processing fees", G["pf_rev"], "sub"),
        L("Interest-linked commission incl. GST (loan × 1.00% Ruloans / 1.17% Fintree)", G["int_gross"]),
        L("   − GST 18% on interest commission" if taxable_int else "   − GST on interest (exempt — only if verified)", -G["int_gst"]),
        L("   = Net revenue — Interest commission", G["int_rev"], "sub"),
        # wrapper (metrics.py:1652-1656): charges, inserted before the total
        L("Charges collected from customers (bounce / late / penal)", ch_tot["collected"], "info"),
        L("Charges — QuickMoney share incl. GST (after lender share per Commercial rules)", ch_tot["qm_gross"]),
        L("   − GST 18% on charges", -ch_tot["qm_gst"]),
        L("   = Net revenue — Charges", ch_tot["qm_rev"], "sub"),
        L("= TOTAL NET REVENUE (excl. GST)", (G["net_rev"] or 0) + ch_tot["qm_rev"], "total"),
        L("EXPENSES", None, "head"),
        L(f"− Partner AF share (channel share % of AF the customer paid, e.g. 50% of {price_txt} — also for Fintree)", -a["partner_share"]),
        L("− WhatsApp campaign cost (SmartPing, actual)", -a["whatsapp_cost"]),
        L("− Other direct cost (per-unit rules)", -other_cost),
        L(f"− Manual expenses entered on this page ({len(ex)} entries)", -ex_tot),
        L("= DIRECT CONTRIBUTION (net of GST)", (contribution or 0) + delta, "total"),
        L("− Overhead (rules)", -a["overhead"]),
        L("= OPERATING RESULT (illustrative)", (contribution - a["overhead"] or 0) + delta, "total"),
        L("GST", None, "head"),
        L("Output GST 18% payable by QuickMoney (AF + PF + interest)", (G["gst"] or 0) + ch_tot["qm_gst"], "total"),
        L("Not QuickMoney income: lender principal disbursed", G["loan_amt"], "info"),
    ]
    kpis = [
        kpi("Net revenue — Assessment fees", G["af_rev"], "inr",
            f"{int(G['af_n']):,} AF · invoice {inr(G['af_gross'])} − GST {inr(G['af_gst'])}", group="Net revenue (excl. GST)"),
        kpi("Net revenue — Processing fees", G["pf_rev"], "inr",
            f"{int(G['loans']):,} loans · share {inr(G['pf_gross'])} − GST {inr(G['pf_gst'])}"),
        kpi("Net revenue — Interest", G["int_rev"], "inr",
            f"share {inr(G['int_gross'])} − GST {inr(G['int_gst'])}" + ("" if taxable_int else " (exempt: verify)")),
        kpi(f"GST {rate:g}% payable", G["gst"] + ch_tot["qm_gst"], "inr",
            f"AF {inr(G['af_gst'])} · PF {inr(G['pf_gst'])} · interest {inr(G['int_gst'])}"),
        kpi("Net revenue — Charges", ch_tot["qm_rev"], "inr",
            f"collected {inr(ch_tot['collected'])} · lender share {inr(ch_tot['lender'])} · GST {inr(ch_tot['qm_gst'])}"),
        kpi("Total net revenue", G["net_rev"] + ch_tot["qm_rev"], "inr", f"gross incl. GST {inr(G['gross'])}", group="Result"),
        kpi("Partner AF share", a["partner_share"], "inr",
            f"{a['eligible_af']:,} eligible AF × channel share % of AF the customer paid ({price_txt})"),
        kpi("Direct contribution (net of GST)", contribution + delta, "inr", "net revenue − partner share − costs"),
        kpi("WhatsApp cost", a["whatsapp_cost"], "inr", "SmartPing cost of campaigns sent"),
        kpi("Manual expenses", ex_tot, "inr", f"{len(ex)} entries in period"),
    ]
    g_lenders = (rules.get("gst") or R.DEFAULTS["gst"])["lenders"]
    sections = [
        table("Revenue → contribution bridge (GST-aware)", [col("line", "", "text"), col("amount", "₹", "inr")], bridge,
              bridge=True,
              note="Per Quick_Money_GST_Revenue_Calculation_Logic.md: revenue = GST-inclusive gross ÷ 1.18, GST = gross − "
                   "revenue. AF counted on AF payment, PF and interest on disbursal (interest base = loan amount, as in the "
                   "spec's example; true accrual may differ). Interest is treated as "
                   + ("a COMMISSION from the lender, taxable at 18% (confirmed by management, 8-Oct-2026). " if taxable_int else
                      "EXEMPT — only valid if the tax review confirmed it. ")
                   + "Shares and classification are editable on Commercial rules. Input tax credit is not netted. "
                     "Principal, borrower repayments and customer GST held by lenders are not QuickMoney income."),
        *[table(f"AF GST calculation — per {_fee(fee)} assessment fee"
                + (f" ({n:,} paid in this period)" if n else " (latest fee paid; none in this period)"),
                [col("line", "Particulars", "text")] +
                [col(f"l{i}", t["lender"].split(" ")[0].title(), "inr2") for i, t in enumerate(g_lenders)],
                af_example(rules, fee), bridge=True,
                note=(f"Ruloans: customer pays into QuickMoney's account, so the full {_fee(fee)} is QuickMoney's "
                      f"GST-inclusive amount. Fintree: Fintree collects {_fee(fee)} and remits the ex-GST part "
                      f"({_fee(fee)} ÷ {1 + rate / 100:g} = {_fee(round(fee / (1 + rate / 100), 2))}); QuickMoney's "
                      f"invoice for that is itself GST-inclusive. Revenue = amount ÷ {1 + rate / 100:g}; "
                      f"GST = amount − revenue. One table per fee price paid in this period."))
          for fee, n in prices],
        table("Charges collected from customers",
              [col("name", "Lender", "text"), col("loans", "Loans"), col("collected", "Charges collected ₹", "inr"),
               col("lender_share_pct", "Lender share %", "pct"), col("lender", "Lender's share ₹", "inr"),
               col("qm_gross", "QM share incl. GST ₹", "inr"), col("qm_gst", "GST ₹", "inr"),
               col("qm_rev", "QM net revenue ₹", "inr")], ch_rows,
              total=clean([{"name": "Total", "loans": len({c["loan_id"] for c in ch}), **ch_tot}])[0],
              empty="No charges collected in this period (no customer has paid more than the scheduled repayment yet).",
              note="Charges = amount a customer paid above the scheduled repayment (bounce / late / penal). Split with the "
                   "lender per 'Charges sharing' in Commercial rules; QuickMoney's share is GST-inclusive."),
        table("GST & net revenue by lender",
              [col("lender", "Lender", "text"), col("af_mode", "AF flow", "text"), col("af_n", "AF payments"),
               col("af_customer", "AF paid by customers ₹", "inr"), col("af_gross", "AF invoice ₹", "inr"),
               col("af_gst", "AF GST ₹", "inr"), col("af_rev", "AF net ₹", "inr"), col("loans", "Loans"),
               col("loan_amt", "Loan amount ₹", "inr"), col("ats", "ATS ₹", "inr"), col("pf_pct", "PF share %", "pct"),
               col("pf_gross", "PF share ₹", "inr"), col("pf_gst", "PF GST ₹", "inr"), col("pf_rev", "PF net ₹", "inr"),
               col("int_pct", "Interest share %", "pct"), col("int_gross", "Interest ₹", "inr"),
               col("int_gst", "Interest GST ₹", "inr"), col("int_rev", "Interest net ₹", "inr"),
               col("gst", "Total GST ₹", "inr"), col("net_rev", "Total net revenue ₹", "inr")], glr,
              total=clean([{"lender": "Total", "af_mode": "", **G}])[0]),
        I.chart("lines", "Daily economics (event dates)", "date",
                [["af", "AF ₹"], ["commission", "Commission ₹"], ["cost", "Partner share + cost ₹"],
                 ["contribution", "Contribution ₹"]], _daily(f, rules)),
        table("Cash view (modelled settlement dates)", [col("line", "", "text"), col("amount", "₹", "inr")], [
            {"line": "AF received in period", "amount": cash["af_cash"]},
            {"line": "Lender commission due to settle in period", "amount": cash["com_cash"]},
            {"line": "Partner AF payouts due in period", "amount": -cash["pay_cash"]},
            {"line": "Open partner payable (all history)", "amount": cash["open_pay"]},
            {"line": "Open commission receivable (all history)", "amount": cash["open_com"]}],
              note="No settlement files are connected yet: commission and payout dates = event + settle days from "
                   "Commercial rules. Not a bank balance."),
        I.paged_table("Manual expenses (entered on this page)", EXPENSES_COLS, expenses_page(f, PG.PageReq()),
                      EXPENSES_ID, EXPENSES_SPEC,
                      empty="No manual expenses in this period. Add salaries, rent, tools, marketing etc. with the form above.",
                      expenses=True),
    ]
    return {"kpis": kpis, "sections": sections, "needs": needs(rules, ex_tot, ch)}
