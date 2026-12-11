"""Executive overview — Mis_portal_manish/intel/metrics.py:265-329 (page_overview).

"How is the business doing, and what needs attention?"

Served at /api/intel/overview. The older /api/business/executive-overview
(app/services/executive_overview.py) is a separate, earlier port and is left
unchanged.
"""
from app.core.database import run_query
from app.services import _intel_rules as R
from app.services._sql import intel as I
from app.services.intel_channels import FIN_COLS


def _daily(f: dict) -> list[dict]:
    """Per-day event-basis counts for [d0, d1] in one statement
    (portal: agg(_window(j), day, day, 'event') for each day)."""
    b = I.Binder(I.base_params(f))
    rows = run_query(f"""
        WITH _d AS (
            SELECT generate_series(%(d0)s::date, %(d1)s::date, interval '1 day')::date AS day
        ),
        _f AS (
            SELECT f.signup_at, f.af_at, f.af_paid, f.disbursed_at, f.disbursed
            FROM {I.FACTS} f
            WHERE {I.filters_sql(f, b)}
              AND ({I.in_range('f.signup_at')} OR {I.in_range('f.af_at')} OR {I.in_range('f.disbursed_at')})
        ),
        _s AS (SELECT signup_at::date AS day, COUNT(*) AS n FROM _f
               WHERE {I.in_range('signup_at')} GROUP BY 1),
        _a AS (SELECT af_at::date AS day, COUNT(*) AS n FROM _f
               WHERE af_paid AND {I.in_range('af_at')} GROUP BY 1),
        _b AS (SELECT disbursed_at::date AS day, COUNT(*) AS n FROM _f
               WHERE disbursed AND {I.in_range('disbursed_at')} GROUP BY 1)
        SELECT to_char(_d.day, 'DD Mon') AS date,
               COALESCE(_s.n, 0) AS signups, COALESCE(_a.n, 0) AS af_paid, COALESCE(_b.n, 0) AS disbursed
        FROM _d LEFT JOIN _s USING (day) LEFT JOIN _a USING (day) LEFT JOIN _b USING (day)
        ORDER BY _d.day""", b.params)
    return [{"date": r["date"], "signups": int(r["signups"]), "af_paid": int(r["af_paid"]),
             "disbursed": int(r["disbursed"])} for r in rows]


def _needs_counts(f: dict, rules: dict) -> dict:
    """All-history backlog on the sliced frame (metrics.py:276-279): as of now
    (default) or, with as_of=range_end, as of the end of the selected range
    (E4, 11-Dec-2026; = now when the range ends today).
    RFD (E2): at the disbursement step, AF paid, not rejected, loan not yet
    disbursed or cancelled — the admin export's "Ready For Disbursement"."""
    b = I.Binder({"d1": f["d1"]})
    A = I.AS_OF
    if I.as_of_is_now(f):
        stuck = ("af_paid AND disbursed IS NOT TRUE AND lender_rejected IS NOT TRUE "
                 "AND screening_exit IS NOT TRUE")
    else:
        stuck = (f"af_paid AND af_at < {A} "
                 f"AND NOT (COALESCE(disbursed, FALSE) AND disbursed_at < {A}) "
                 f"AND NOT (COALESCE(lender_rejected, FALSE) AND COALESCE(lender_rejected_at, last_activity_at) < {A}) "
                 f"AND NOT (COALESCE(screening_exit, FALSE) AND last_activity_at < {A})")
    row = run_query(f"""
        WITH {I.enriched_cte(f, rules, b)},
        _u AS (
            SELECT {I.age_days_as_of(f)} AS age
            FROM _e WHERE {I.unpaid_lead_as_of(f)}
        )
        SELECT
            -- flags are nullable in journey_facts (migration 009); NULL = False as in pandas
            (SELECT COUNT(*) FROM _e WHERE {stuck}) AS stuck,
            (SELECT COUNT(*) FROM _e WHERE {I.rfd_sql('_e')}) AS rfd,
            (SELECT COUNT(*) FROM _u WHERE age <= 30) AS inside,
            (SELECT COUNT(*) FROM _u WHERE age >= 25 AND age <= 30) AS near,
            (SELECT COUNT(*) FROM _u WHERE age > 30) AS expired""", b.params)[0]
    return {k: int(v or 0) for k, v in row.items()}


def _signup_users(f: dict) -> int:
    """Distinct users behind the signups in range (E1: one user can start several journeys)."""
    b = I.Binder(I.base_params(f))
    return int(run_query(f"""SELECT COUNT(DISTINCT f.user_id) AS n FROM {I.FACTS} f
        WHERE {I.filters_sql(f, b)} AND {I.in_range('f.signup_at')}""", b.params)[0]["n"] or 0)


def _pct1(n, d) -> str:
    return f"{(I.r(n, d) or 0):.1f}"


def page(f: dict) -> dict:
    rules = R.current()
    dim, dim_label = I.dim_col(f), f.get("dim_label", "Channel")
    cost = I.campaign_cost_total(f["d0"], f["d1"])
    a = I.agg(f, rules, with_costs=True, whatsapp_cost=cost)
    daily = _daily(f)
    nd = _needs_counts(f, rules)
    su = _signup_users(f)
    wa_ok = I.campaign_import_ok()
    asof = I.as_of_label(f)
    # Portal order: keys ascending (groupby), then a stable sort by signups.
    by_ch = sorted(sorted(I.breakdown(f, rules, dim), key=lambda x: str(x["name"])), key=lambda x: -x["signups"])
    best = max(by_ch, key=lambda x: x.get("contribution", x["revenue"]) if x else 0, default=None)
    return {
        "kpis": [
            I.kpi("AF payers", a["af_paid"], note=f"avg AF {I.inr(a['avg_af'])}" if a["af_paid"] else "",
                  group="Assessment fee (AF)"),
            I.kpi("AF paid: fresh | repeat users", f"{a['new_af']:,} | {a['repeat_af']:,}", "text",
                  f"fresh {_pct1(a['new_af'], a['af_paid'])}% · repeat {_pct1(a['repeat_af'], a['af_paid'])}%"),
            I.kpi("AF collected", a["af_amount"], "inr", f"₹{a['af_amount'] / 1e5:,.2f} L"),
            I.kpi("AF ₹: fresh | repeat users", f"{I.inr(a['new_af_amt'])} | {I.inr(a['repeat_af_amt'])}", "text",
                  f"fresh {_pct1(a['new_af_amt'], a['af_amount'])}% · repeat {_pct1(a['repeat_af_amt'], a['af_amount'])}%"),
            I.kpi("Loans disbursed", a["disbursed"], note=f"{a['new_disb']:,} fresh · {a['repeat_disb']:,} repeat",
                  group="Disbursal"),
            I.kpi("Disbursals: fresh | repeat users", f"{a['new_disb']:,} | {a['repeat_disb']:,}", "text",
                  f"fresh {_pct1(a['new_disb'], a['disbursed'])}% · repeat {_pct1(a['repeat_disb'], a['disbursed'])}%"),
            I.kpi("Disbursed amount", a["principal"], "inr", f"₹{a['principal'] / 1e5:,.2f} L lender principal"),
            I.kpi("Disbursed ₹: fresh | repeat users",
                  f"₹{a['new_amt'] / 1e5:,.2f} L | ₹{a['repeat_amt'] / 1e5:,.2f} L", "text",
                  f"fresh {_pct1(a['new_amt'], a['principal'])}% · repeat {_pct1(a['repeat_amt'], a['principal'])}%"),
            I.kpi("ATS (average ticket size)", a["avg_ticket"], "inr", "disbursed amount ÷ loans"),
            I.kpi("ATS: fresh | repeat",
                  f"{I.inr(a['ats_new']) if a['ats_new'] else '—'} | {I.inr(a['ats_repeat']) if a['ats_repeat'] else '—'}",
                  "text", f"{a['new_disb']:,} fresh · {a['repeat_disb']:,} repeat loans"),
            I.kpi("AF paid → disbursed %", a["af_to_disb_period"], "pct",
                  f"{a['disbursed']:,} disbursed ÷ {a['af_paid']:,} AF paid"
                  + (" (same signups)" if f["basis"] == "cohort" else " (same period)")),
            I.kpi("Ready for disbursal (RFD)", nd["rfd"],
                  note="now · at the disbursement step, AF paid, loan not yet disbursed"),
            I.kpi("AF → disbursed: fresh | repeat",
                  f"{(a['af_to_disb_period_new'] or 0):.1f}% | {(a['af_to_disb_period_repeat'] or 0):.1f}%", "text",
                  "fresh users | repeat users"),
            # E1 (11-Dec-2026): the card is "Signups" again (MIS portal: 1 signup = 1 application journey
            # started in the range) and its per-day note is signups per day. E3: this group is always on the
            # signup cohort (journeys started in the range, followed to their outcomes), whatever the basis toggle.
            I.kpi("Signups", a["signups"],
                  note=f"{a['leads_per_day']:,.0f} signups a day · {su:,} unique users (signup = journey started)",
                  group="Volume & conversion (signup cohort — ignores the event/cohort toggle)"),
            I.kpi("Signup → AF", a["signup_to_af"], "pct", "signup cohort"),
            I.kpi("AF → disbursal", a["af_to_disb"], "pct",
                  f"signup cohort · fresh {(a['af_to_disb_new'] or 0):.1f}% | repeat {(a['af_to_disb_repeat'] or 0):.1f}%"),
            I.kpi("Signup → disbursal", a["signup_to_disb"], "pct", "signup cohort"),
            I.kpi("QM commission (net of GST)", a["qm_commission"], "inr", "PF − lender client share", group="Money"),
            I.kpi("Partner AF share", a["partner_share"], "inr", f"{a['eligible_af']:,} eligible · {a['late_af']:,} late"),
            # E5c: same formula as the MIS portal (agg): AF ₹ + QM commission (net of GST) − partner AF share
            # − direct cost, direct cost = WhatsApp campaign cost (when enabled in rules and imported) + per-unit costs
            I.kpi("Direct contribution", a.get("contribution"), "inr",
                  "AF + commission (net of GST) − partner share − direct cost"
                  + (f" · direct cost {I.inr(a.get('direct_cost'))}, of which WhatsApp {I.inr(a.get('whatsapp_cost'))}"
                     if wa_ok else " · WhatsApp cost NOT loaded yet (campaign import missing) — contribution overstated")),
            I.kpi("Lender rejections", a["lender_rejected"], note=f"{a['screening_exit']:,} QuickMoney screening exits"),
        ],
        "sections": [
            I.chart("lines", "Daily activity (event dates)", "date",
                    [["signups", "Signups"], ["af_paid", "AF paid"], ["disbursed", "Disbursed"]], daily),
            I.lender_split(f, rules),
            I.table(f"Needs attention (all history, {asof})",
                    [I.col("item", "Item", "text"), I.col("count", "Count"), I.col("note", "Why it matters", "text")], [
                        {"item": "AF paid, not yet decided by lender", "count": nd["stuck"],
                         "note": "paid customers waiting in KYC / lender queue"},
                        {"item": "Ready for disbursal (RFD, now)", "count": nd["rfd"],
                         "note": "approved, AF paid, at the disbursement step — loan not yet disbursed"},
                        {"item": "Partner leads unpaid, inside AF window (≤30 d)", "count": nd["inside"],
                         "note": "AF still shareable with the partner"},
                        {"item": "…of which near expiry (day 25–30)", "count": nd["near"],
                         "note": "last chance for partner-eligible AF"},
                        {"item": "Partner leads unpaid, window expired (>30 d)", "count": nd["expired"],
                         "note": "any AF now stays 100% with QuickMoney"},
                        {"item": "Rejected by QuickMoney screening (period)", "count": a["screening_exit"],
                         "note": "lost before reaching a lender"},
                        {"item": "Rejected by lender (period)", "count": a["lender_rejected"],
                         "note": "see the Lender page for which channels"}]),
            I.table(f"By {dim_label}", [I.col("name", dim_label, "text")] + FIN_COLS
                    + [I.col("contribution", "Contribution ₹", "inr")], by_ch,
                    note=f"Highest contribution: {best['name'] if best else '—'}", link="channel"),
        ],
    }
