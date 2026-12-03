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
    """All-history backlog on the sliced frame, as of now (metrics.py:276-279)."""
    b = I.Binder()
    row = run_query(f"""
        WITH {I.enriched_cte(f, rules, b)},
        _u AS (
            SELECT FLOOR(EXTRACT(EPOCH FROM now() - signup_at) / 86400) AS age
            FROM _e WHERE NOT af_paid AND NOT is_direct AND NOT COALESCE(is_rejected, FALSE)
        )
        SELECT
            -- flags are nullable in journey_facts (migration 009); NULL = False as in pandas
            (SELECT COUNT(*) FROM _e WHERE af_paid AND disbursed IS NOT TRUE AND lender_rejected IS NOT TRUE
                                        AND screening_exit IS NOT TRUE) AS stuck,
            (SELECT COUNT(*) FROM _u WHERE age <= 30) AS inside,
            (SELECT COUNT(*) FROM _u WHERE age >= 25 AND age <= 30) AS near,
            (SELECT COUNT(*) FROM _u WHERE age > 30) AS expired""", b.params)[0]
    return {k: int(v or 0) for k, v in row.items()}


def _pct1(n, d) -> str:
    return f"{(I.r(n, d) or 0):.1f}"


def page(f: dict) -> dict:
    rules = R.current()
    dim, dim_label = I.dim_col(f), f.get("dim_label", "Channel")
    cost = I.campaign_cost_total(f["d0"], f["d1"])
    a = I.agg(f, rules, with_costs=True, whatsapp_cost=cost)
    daily = _daily(f)
    nd = _needs_counts(f, rules)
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
            I.kpi("AF → disbursed: fresh | repeat",
                  f"{(a['af_to_disb_period_new'] or 0):.1f}% | {(a['af_to_disb_period_repeat'] or 0):.1f}%", "text",
                  "fresh users | repeat users"),
            I.kpi("Journeys started", a["signups"], note=f"{a['leads_per_day']:,.0f} a day", group="Volume & conversion"),
            I.kpi("Signup → AF", a["signup_to_af"], "pct", "signup cohort"),
            I.kpi("AF → disbursal", a["af_to_disb"], "pct",
                  f"signup cohort · fresh {(a['af_to_disb_new'] or 0):.1f}% | repeat {(a['af_to_disb_repeat'] or 0):.1f}%"),
            I.kpi("Signup → disbursal", a["signup_to_disb"], "pct", "signup cohort"),
            I.kpi("QM commission (net of GST)", a["qm_commission"], "inr", "PF − lender client share", group="Money"),
            I.kpi("Partner AF share", a["partner_share"], "inr", f"{a['eligible_af']:,} eligible · {a['late_af']:,} late"),
            I.kpi("Direct contribution", a.get("contribution"), "inr", "AF + commission − partner share − direct cost"),
            I.kpi("Lender rejections", a["lender_rejected"], note=f"{a['screening_exit']:,} QuickMoney screening exits"),
        ],
        "sections": [
            I.chart("lines", "Daily activity (event dates)", "date",
                    [["signups", "Journeys started"], ["af_paid", "AF paid"], ["disbursed", "Disbursed"]], daily),
            I.lender_split(f, rules),
            I.table("Needs attention (all history, as of now)",
                    [I.col("item", "Item", "text"), I.col("count", "Count"), I.col("note", "Why it matters", "text")], [
                        {"item": "AF paid, not yet decided by lender", "count": nd["stuck"],
                         "note": "paid customers waiting in KYC / lender queue"},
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
