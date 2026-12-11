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


def charge_split(loan_ids: list[str]) -> dict[str, tuple[float, float]]:
    """{loan_id: (bounce, penal)} charges the lender APPLIED to each loan
    (lending_loans.charges -> overdue -> bounce_charge / penal_charge, the same
    object whose total_charges feeds `charges_applied`). Only loans with a
    charge are returned."""
    if not loan_ids:
        return {}
    try:
        rows = run_query("""
            SELECT loan_id,
                   COALESCE(NULLIF((charges -> 'overdue') ->> 'bounce_charge', '')::numeric, 0)::float8 AS bounce,
                   COALESCE(NULLIF((charges -> 'overdue') ->> 'penal_charge', '')::numeric, 0)::float8 AS penal
            FROM lending_loans
            WHERE loan_id = ANY(%(ids)s::bpchar[]) AND jsonb_typeof(charges -> 'overdue') = 'object'""",
                         {"ids": list(loan_ids)})
    except Exception:  # noqa: BLE001 — no split available: charges_applied is treated as penal
        return {}
    return {(r["loan_id"] or "").strip(): (float(r["bounce"] or 0), float(r["penal"] or 0)) for r in rows}


def charge_events(L: list[dict], rep: list[dict], split: dict, d0: str, d1: str) -> list[dict]:
    """Charges collected per payment, split bounce / penal (11-Dec-2026).

    A payment's charge = the part of it above the scheduled repayment, credited
    on the payment that crossed it (metrics.py:1627-1644). Only up to the
    charges the lender actually APPLIED to the loan (bounce + penal) is a
    charge; anything paid above that is `excess` (an overpayment or a
    repayment booked twice — e.g. once from `transactions`, once from
    `loans.repayment_history`) and is not revenue. Which charge a rupee pays
    is not recorded, so the classified amount is split pro rata to the
    applied bounce : penal amounts. A loan with a total but no split (no
    `bounce_charge` / `penal_charge`) counts as penal."""
    byid = {x["loan_id"]: x for x in L}
    prev_over: dict = {}
    prev_cls: dict = {}
    out = []
    for p in rep:                                   # paid_at order; per-loan order = cum order
        x = byid.get(p["loan_id"])
        if x is None or x["repay_amount"] is None:
            continue
        b, pe = split.get(p["loan_id"], (0.0, float(x.get("charges_applied") or 0)))
        applied = b + pe
        over = max(p["cum"] - x["repay_amount"], 0.0)
        cls = min(over, applied)
        d_over = over - prev_over.get(p["loan_id"], 0.0)
        d_cls = cls - prev_cls.get(p["loan_id"], 0.0)
        prev_over[p["loan_id"]], prev_cls[p["loan_id"]] = over, cls
        if B.in_range(p["paid_at"], d0, d1) and d_over > 0:
            out.append({"loan_id": p["loan_id"], "lender": x["lender"], "paid_at": p["paid_at"],
                        "over": d_over, "charge": d_cls,
                        "bounce": d_cls * b / applied if applied else 0.0,
                        "penal": d_cls * pe / applied if applied else 0.0,
                        "excess": d_over - d_cls})
    return out


_CH_KEYS = ("over", "excess", "collected", "bounce", "penal", "lender_bounce", "lender_penal", "lender",
            "qm_bounce", "qm_penal", "qm_gross", "qm_gst", "qm_rev")


def charges_table(ev: list[dict], rules: dict):
    """Per lender: gross bounce / penal, lender share and QuickMoney share
    (Commercial rules → charges_share, by charge type, picked on the payment
    date), QuickMoney's GST-inclusive share split into GST and revenue."""
    gst_k = 1 + float((rules.get("gst") or {}).get("rate_pct", 18)) / 100
    rows, tot = [], {k: 0.0 for k in _CH_KEYS}
    for ln in sorted({c["lender"] for c in ev if c["lender"] is not None}):
        g = [c for c in ev if c["lender"] == ln]
        r = {k: 0.0 for k in _CH_KEYS}
        for c in g:
            day = c["paid_at"].date() if hasattr(c["paid_at"], "date") else None
            qb = R.charges_qm_share(rules, ln, "bounce", day)
            qp = R.charges_qm_share(rules, ln, "penal", day)
            r["over"] += c["over"]
            r["excess"] += c["excess"]
            r["bounce"] += c["bounce"]
            r["penal"] += c["penal"]
            r["qm_bounce"] += c["bounce"] * qb
            r["qm_penal"] += c["penal"] * qp
        r["collected"] = r["bounce"] + r["penal"]
        r["lender_bounce"] = r["bounce"] - r["qm_bounce"]
        r["lender_penal"] = r["penal"] - r["qm_penal"]
        r["lender"] = r["lender_bounce"] + r["lender_penal"]
        r["qm_gross"] = r["qm_bounce"] + r["qm_penal"]
        r["qm_rev"] = r["qm_gross"] / gst_k
        r["qm_gst"] = r["qm_gross"] - r["qm_rev"]
        r.update(name=I.lender_name(ln), loans=len({c["loan_id"] for c in g if c["charge"] > 0}),
                 bounce_qm_pct=R.charges_qm_share(rules, ln, "bounce") * 100,   # current rule (latest row)
                 penal_qm_pct=R.charges_qm_share(rules, ln, "penal") * 100)
        rows.append(r)
        for k in _CH_KEYS:
            tot[k] += r[k]
    return rows, tot


def _charges(f: dict, rules: dict):
    """Charges collected in the range, split bounce / penal and shared with the
    lender per Commercial rules (see charge_events / charges_table)."""
    L = B.loans(f, int(rules.get("npa_days") or 90))
    rep = B.payments([x["loan_id"] for x in L])
    with_charges = [x["loan_id"] for x in L if float(x.get("charges_applied") or 0) > 0]
    ev = charge_events(L, rep, charge_split(with_charges), f["d0"], f["d1"])
    rows, tot = charges_table(ev, rules)
    return [c for c in ev if c["charge"] > 0], rows, tot, ev


# ── page ─────────────────────────────────────────────────────────────────────

def needs(rules, ex_tot, ch, excess: float = 0.0) -> list[dict]:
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
                        "set each lender's QuickMoney % of bounce and of penal charges on Commercial rules"))
    if not ch:
        n.append(I.need("Charges data", "no customer has paid a charge in this period",
                        "nothing to do — fills in automatically"))
    else:
        n.append(I.need("Which charge a payment settles (bounce vs penal)",
                        "the data records the bounce and penal charges APPLIED to a loan (lending_loans.charges → "
                        "overdue → bounce_charge / penal_charge) but not which of them a customer payment paid, so the "
                        "charges collected are split pro rata to the applied bounce : penal amounts",
                        "ask the lenders / tech for a per-payment charge allocation (or a charges ledger) to replace "
                        "the pro-rata split"))
    if excess and excess > 0:
        n.append(I.need("Paid above repayment + charges applied",
                        f"{inr(excess)} was paid above the scheduled repayment AND above the charges applied — mostly "
                        "repayments booked twice (transactions + loans.repayment_history) or overpayments; it is "
                        "shown but NOT counted as charges revenue",
                        "tech: de-duplicate repayment bookings; finance: confirm refunds of genuine overpayments"))
    return n


def page(f: dict) -> dict:
    rules = R.current()
    a = I.agg(f, rules, with_costs=True, whatsapp_cost=I.campaign_cost_total(f["d0"], f["d1"]))
    cash = _cash(f, rules)
    prices = af_prices(f, rules)
    price_txt = " / ".join(_fee(p_) for p_, _ in prices) or "the fee"
    G, glr, taxable_int, rate = gst_revenue(f, rules)
    ch, ch_rows, ch_tot, _ev = _charges(f, rules)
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
        L("Charges collected from customers (bounce + penal, up to the charges applied)", ch_tot["collected"], "info"),
        L(f"   − Lender's share of charges (bounce {inr(ch_tot['lender_bounce'])} · penal "
          f"{inr(ch_tot['lender_penal'])}; collected bounce {inr(ch_tot['bounce'])} · penal {inr(ch_tot['penal'])})",
          -ch_tot["lender"], "info"),
        L("Charges — QuickMoney share incl. GST (after lender share per Commercial rules, by charge type)",
          ch_tot["qm_gross"]),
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
        L("Output GST 18% payable by QuickMoney (AF + PF + interest + charges)", (G["gst"] or 0) + ch_tot["qm_gst"], "total"),
        L("Not QuickMoney income: paid above repayment + charges applied (overpayment / double booking)",
          ch_tot["excess"], "info"),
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
            f"AF {inr(G['af_gst'])} · PF {inr(G['pf_gst'])} · interest {inr(G['int_gst'])} · charges {inr(ch_tot['qm_gst'])}"),
        kpi("Net revenue — Charges", ch_tot["qm_rev"], "inr",
            f"collected {inr(ch_tot['collected'])} (bounce {inr(ch_tot['bounce'])} · penal {inr(ch_tot['penal'])}) · "
            f"lender share {inr(ch_tot['lender'])} · GST {inr(ch_tot['qm_gst'])}"),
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
              [col("name", "Lender", "text"), col("loans", "Loans"),
               col("bounce", "Bounce collected ₹", "inr"), col("penal", "Penal collected ₹", "inr"),
               col("collected", "Charges gross ₹", "inr"),
               col("bounce_qm_pct", "QM keeps — bounce %", "pct"), col("penal_qm_pct", "QM keeps — penal %", "pct"),
               col("lender_bounce", "Lender share — bounce ₹", "inr"), col("lender_penal", "Lender share — penal ₹", "inr"),
               col("lender", "Lender share ₹", "inr"), col("qm_gross", "QM share incl. GST ₹", "inr"),
               col("qm_gst", "GST ₹", "inr"), col("qm_rev", "QM net revenue ₹", "inr"),
               col("excess", "Paid above charges applied ₹ (not revenue)", "inr")], ch_rows,
              total=clean([{"name": "Total", "loans": len({c["loan_id"] for c in ch}),
                            **{k: v for k, v in ch_tot.items()}}])[0],
              empty="No charges collected in this period (no customer has paid more than the scheduled repayment yet).",
              note="Charges = the part of a customer's payments above the scheduled repayment, up to the bounce + penal "
                   "charges the lender applied to the loan (lending_loans.charges → overdue). Bounce vs penal: split pro "
                   "rata to the applied amounts (the data does not say which charge a payment settled). Shared with the "
                   "lender per 'Charges sharing' in Commercial rules — per lender and charge type, by payment date; the "
                   "% columns show the current rule. QuickMoney's share is GST-inclusive. Anything paid above repayment "
                   "+ charges applied (overpayments, repayments booked twice) is shown separately and is not revenue."),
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
    return {"kpis": kpis, "sections": sections, "needs": needs(rules, ex_tot, ch, ch_tot["excess"])}
