"""Executive overview — service orchestration.

Mirrors Manish's `intel.metrics.page_overview` (metrics.py:265-329).
Journey-grain throughout: the repository returns one row per
`journey_workflows.workflow_id` and every KPI is derived as a mask on
that frame (same model as Manish's `agg()` at metrics.py:140-198).

Source of truth (canonical, 2026-11-11):
  * Page layout      -> Mis_portal_manish/intel/metrics.py:265-329
  * Aggregate rules  -> Mis_portal_manish/intel/metrics.py:140-198 (agg)
  * Partner share    -> Mis_portal_manish/intel/metrics.py:81-118  (enrich)
  * Lender split     -> Mis_portal_manish/intel/metrics.py:213-224
"""
from datetime import date

from app.repositories import executive_overview as repo
from app.repositories import rollups
from app.services import _intel_rules as R


def _pct(n, d):
    return round((n / d) * 100, 1) if d else 0.0


def _kpi(label, value, fmt="int", note="", group=None, pending=False):
    k = {"label": label, "value": value, "fmt": fmt, "note": note, "pending": pending}
    if group:
        k["group"] = group
    return k


def _per_lender_commission_total(lender_rows: list[dict], on_date: date) -> float:
    """Sum of per-lender commissions, each computed at its own configured rate.
    Mirrors how Manish's `enrich()` applies client-share per lender row."""
    total = 0.0
    for r in lender_rows:
        amt = float(r.get("disbursed_amount") or 0)
        total += R.qm_commission(amt, r["lender_name"], on_date)
    return total


def overview(d0: str, d1: str, channel: str = "all", lender: str = "all",
             basis: str = "cohort") -> dict:
    rules       = R.current()
    window_days = int(rules.get("partner_window_days", 30))
    direct_ch   = tuple(rules.get("direct_channels") or ("unknown",))

    # Every section from ONE journey-frame build (was six). Reads the
    # precomputed analytics.journey_facts when the rollup worker keeps it
    # fresh and ANALYTICS_ROLLUPS_ENABLED=1; otherwise joins the live tables.
    source = "facts" if rollups.journey_facts_ready() else "live"
    bundle = repo.fetch_overview_bundle(d0, d1, channel, lender, basis=basis,
                                        window_days=window_days,
                                        direct_channels=direct_ch,
                                        source=source)
    agg          = bundle["agg"]
    partner      = bundle["partner"]
    lender_rows  = bundle["lender_rows"]
    daily        = bundle["daily"]
    needs        = bundle["needs"]
    channels     = bundle["channels"]
    freshness    = repo.fetch_data_freshness()

    signups      = int(agg["signups"] or 0)
    af_payers    = int(agg["af_paid"] or 0)
    af_amount    = float(agg["af_amount"] or 0)
    af_fresh     = int(agg["new_af"] or 0)
    af_repeat    = int(agg["repeat_af"] or 0)
    af_fresh_amt = float(agg["new_af_amt"] or 0)
    af_repeat_amt = float(agg["repeat_af_amt"] or 0)

    disbursed     = int(agg["disbursed"] or 0)
    disb_amount   = float(agg["principal"] or 0)
    disb_fresh    = int(agg["new_disb"] or 0)
    disb_repeat   = int(agg["repeat_disb"] or 0)
    disb_fresh_amt  = float(agg["new_amt"] or 0)
    disb_repeat_amt = float(agg["repeat_amt"] or 0)

    ats          = round(disb_amount / disbursed) if disbursed else 0
    ats_fresh    = round(disb_fresh_amt / disb_fresh) if disb_fresh else 0
    ats_repeat   = round(disb_repeat_amt / disb_repeat) if disb_repeat else 0

    # Conversion ratios — always on the signup cohort (Manish metrics.py:190-197)
    csig = int(agg["cohort_signups"] or 0)
    cpa  = int(agg["cohort_af"] or 0)
    cdu  = int(agg["cohort_disb"] or 0)
    cafd = int(agg["cohort_af_disb"] or 0)
    conv_signup_to_af    = _pct(cpa, csig)
    conv_af_to_disbursal = _pct(cafd, cpa)
    conv_signup_to_disb  = _pct(cdu, csig)

    # Fresh/repeat conversion split for the AF→disb note (metrics.py:309)
    af_to_disb_new = _pct(int(agg["cohort_fresh_af_disb"] or 0),
                          int(agg["cohort_fresh_af"] or 0))
    af_to_disb_rep = _pct(int(agg["cohort_rep_af_disb"] or 0),
                          int(agg["cohort_rep_af"] or 0))

    # Period AF→disbursed% (metrics.py:301-305): both filtered to the same
    # period masks the KPI columns use.
    af_to_disb_period     = _pct(disbursed, af_payers)
    af_to_disb_period_new = _pct(disb_fresh, af_fresh)
    af_to_disb_period_rep = _pct(disb_repeat, af_repeat)

    # Money
    end_of_period = date.fromisoformat(d1)
    qm_commission = _per_lender_commission_total(lender_rows, end_of_period)

    # Partner AF share — same formula as Manish `enrich()`: per-row
    # `af_amount × share_pct` of eligible rows only. Here we aggregate:
    # share_pct is a flat PARTNER_AF_SHARE (rules), so partner_share =
    # eligible_amount × rate. Late + direct are both retained 100% by QM.
    eligible_payers = int(partner["eligible_payers"] or 0)
    eligible_amount = float(partner["eligible_amount"] or 0)
    late_payers     = int(partner["late_payers"] or 0)
    partner_share   = eligible_amount * float(rules["partner_af_share"])
    contribution    = af_amount + qm_commission - partner_share

    kpis = [
        # row 1 — Assessment Fee (AF)
        _kpi("AF payers", af_payers,
             note=(f"avg AF ₹{round(af_amount / af_payers)}" if af_payers else ""),
             group="Assessment fee (AF)"),
        _kpi("AF paid: fresh | repeat users",
             f"{af_fresh:,} | {af_repeat:,}", "text",
             f"fresh {_pct(af_fresh, af_payers)}% · repeat {_pct(af_repeat, af_payers)}%"),
        _kpi("AF collected", af_amount, "inr",
             (f"₹{af_amount / 1e5:,.2f} L" if af_amount else "")),
        _kpi("AF ₹: fresh | repeat users",
             f"₹{af_fresh_amt:,.0f} | ₹{af_repeat_amt:,.0f}", "text",
             f"fresh {_pct(af_fresh_amt, af_amount)}% · repeat {_pct(af_repeat_amt, af_amount)}%"),

        # row 2 — Disbursal
        _kpi("Loans disbursed", disbursed,
             note=f"{disb_fresh:,} fresh · {disb_repeat:,} repeat",
             group="Disbursal"),
        _kpi("Disbursals: fresh | repeat users",
             f"{disb_fresh:,} | {disb_repeat:,}", "text",
             f"fresh {_pct(disb_fresh, disbursed)}% · repeat {_pct(disb_repeat, disbursed)}%"),
        _kpi("Disbursed amount", disb_amount, "inr",
             (f"₹{disb_amount / 1e5:,.2f} L lender principal" if disb_amount else "")),
        _kpi("Disbursed ₹: fresh | repeat users",
             f"₹{disb_fresh_amt / 1e5:,.2f} L | ₹{disb_repeat_amt / 1e5:,.2f} L", "text",
             f"fresh {_pct(disb_fresh_amt, disb_amount)}% · repeat {_pct(disb_repeat_amt, disb_amount)}%"),
        _kpi("ATS (average ticket size)", ats, "inr", "disbursed amount ÷ loans"),
        _kpi("ATS: fresh | repeat", f"₹{ats_fresh:,} | ₹{ats_repeat:,}", "text",
             f"{disb_fresh:,} fresh · {disb_repeat:,} repeat loans"),
        _kpi("AF paid → disbursed %", af_to_disb_period, "pct",
             f"{disbursed:,} disbursed ÷ {af_payers:,} AF paid"
             + (" (same signups)" if basis == "cohort" else " (same period)")),
        _kpi("AF → disbursed: fresh | repeat",
             f"{af_to_disb_period_new}% | {af_to_disb_period_rep}%", "text",
             "fresh users | repeat users"),

        # row 3 — Volume & Conversion
        # E1/E3 (11-Dec-2026): "Signups" (MIS: 1 signup = 1 journey started); this group is always the
        # signup cohort (journeys started in the range, followed to outcomes), whatever the basis toggle says
        _kpi("Signups", signups,
             note=(f"{round(signups / max(_days(d0, d1), 1)):,} signups a day (signup = journey started)"),
             group="Volume & conversion (signup cohort — ignores the event/cohort toggle)"),
        _kpi("Signup → AF", conv_signup_to_af, "pct", "signup cohort"),
        _kpi("AF → disbursal", conv_af_to_disbursal, "pct",
             f"signup cohort · fresh {af_to_disb_new}% | repeat {af_to_disb_rep}%"),
        _kpi("Signup → disbursal", conv_signup_to_disb, "pct", "signup cohort"),

        # row 4 — Money
        _kpi("QM commission (net of GST)", qm_commission, "inr",
             f"PF {int(rules['pf_rate']*100)}% − lender client share, ÷ {1+R.gst_rate():.2f} GST",
             group="Money"),
        _kpi("Partner AF share", partner_share, "inr",
             f"{int(float(rules['partner_af_share'])*100)}% of eligible AF · "
             f"{eligible_payers:,} eligible · {late_payers:,} late "
             f"(>{window_days}-day window)"),
        _kpi("Direct contribution", contribution, "inr",
             "AF + commission (net of GST) − partner share · no direct / WhatsApp cost in this view "
             "(the Intel overview deducts them)"),
        _kpi("Lender rejections", int(agg["lender_rejected"] or 0),
             note=f"{int(agg['screening_exit'] or 0):,} QuickMoney screening exits"),
    ]

    # ── By-lender rows (journey-grain, Manish `lender_split` metrics.py:213) ──
    configured_lenders = sorted({
        (row.get("lender") or "").strip().lower()
        for row in rules.get("lenders", [])
        if (row.get("lender") or "").strip()
    })

    def _display_name(raw: str) -> str:
        if not raw:
            return "Unassigned"
        low = raw.strip().lower()
        for cfg in configured_lenders:
            if cfg in low or low in cfg:
                return cfg.title()
        return raw.title() if raw.islower() else raw

    def _matches_cfg(raw: str, cfg: str) -> bool:
        low = (raw or "").strip().lower()
        return bool(low) and (cfg in low or low in cfg) and low != "unassigned"

    def _row_from_src(src: dict) -> dict:
        d_amt = float(src["disbursed_amount"] or 0)
        d_cnt = int(src["disbursed"] or 0)
        af_paid = int(src["af_paid"] or 0)
        return {
            "name":             _display_name(src["lender_name"]),
            "signups":          int(src["signups"] or 0),
            "af_paid":          af_paid,
            "af_amount":        float(src["af_amount"] or 0),
            "disbursed":        d_cnt,
            "disbursed_amount": d_amt,
            "ats":              round(d_amt / d_cnt) if d_cnt else 0,
            "af_to_disb":       _pct(d_cnt, af_paid),
            "qm_commission":    R.qm_commission(d_amt, src["lender_name"], end_of_period),
        }

    rendered: list[dict] = []
    seen_cfg: set[str] = set()
    for src in lender_rows:
        if (src["lender_name"] or "").strip().lower() == "unassigned":
            continue
        rendered.append(_row_from_src(src))
        for cfg in configured_lenders:
            if _matches_cfg(src["lender_name"], cfg):
                seen_cfg.add(cfg)

    for cfg in configured_lenders:
        if cfg in seen_cfg:
            continue
        rendered.append({
            "name": cfg.title(), "signups": 0, "af_paid": 0, "af_amount": 0.0,
            "disbursed": 0, "disbursed_amount": 0.0, "ats": 0,
            "af_to_disb": 0.0, "qm_commission": 0.0,
        })

    # Overall uses the raw per-lender rows (incl. 'Unassigned') so the
    # total ties back to the KPI cards above (metrics.py:215-220).
    total_cnt     = sum(int(r["disbursed"] or 0)         for r in lender_rows)
    total_amt     = sum(float(r["disbursed_amount"] or 0) for r in lender_rows)
    total_signups = sum(int(r["signups"] or 0)           for r in lender_rows)
    total_af      = sum(int(r["af_paid"] or 0)           for r in lender_rows)
    total_af_amt  = sum(float(r["af_amount"] or 0)       for r in lender_rows)
    by_lender_rows = rendered + [{
        "name":             "Overall",
        "signups":          total_signups,
        "af_paid":          total_af,
        "af_amount":        total_af_amt,
        "disbursed":        total_cnt,
        "disbursed_amount": total_amt,
        "ats":              round(total_amt / total_cnt) if total_cnt else 0,
        "af_to_disb":       _pct(total_cnt, total_af),
        "qm_commission":    qm_commission,
        "total":            True,
    }]

    # By-channel rows (journey-grain)
    by_channel_rows = [
        {
            "name": r["channel"],
            "signups": r["signups"],
            "af_paid": r["af_paid"],
            "af_amount": float(r["af_amount"]),
            "disbursed": r["disbursed_users"],
            "disbursed_amount": float(r["disbursed_amount"]),
            "signup_to_af": _pct(r["af_paid"], r["signups"]),
            "signup_to_disb": _pct(r["disbursed_users"], r["signups"]),
        }
        for r in channels
    ]

    needs_rows = [
        {"item": "AF paid, not yet decided by lender",
         "count": int(needs["stuck_af_paid"] or 0),
         "note": "paid customers waiting in KYC / lender queue"},
        {"item": "Partner leads unpaid, inside AF window (≤30 d)",
         "count": int(needs["inside_window"] or 0),
         "note": "AF still shareable with the partner"},
        {"item": "…of which near expiry (day 25–30)",
         "count": int(needs["near_expiry"] or 0),
         "note": "last chance for partner-eligible AF"},
        {"item": "Partner leads unpaid, window expired (>30 d)",
         "count": int(needs["expired"] or 0),
         "note": "any AF now stays 100% with QuickMoney"},
        {"item": "Rejected by QuickMoney screening (period)",
         "count": int(agg["screening_exit"] or 0),
         "note": "lost before reaching a lender"},
        {"item": "Rejected by lender (period)",
         "count": int(agg["lender_rejected"] or 0),
         "note": "see the Lender page for which channels"},
    ]

    sections = [
        {
            "type": "lines",
            # N7: always event dates, whatever the basis toggle
            "title": "Daily activity (event dates — not affected by the basis toggle)",
            "x": "date",
            "series": [["signups", "Signups"], ["af_paid", "AF paid"], ["disbursed", "Disbursed"]],
            "rows": daily,
        },
        {
            "type": "table",
            "title": "By lender",
            "columns": [
                {"key": "name",             "label": "Lender",           "fmt": "text"},
                {"key": "signups",          "label": "Signups",          "fmt": "int"},
                {"key": "af_paid",          "label": "AF paid",          "fmt": "int"},
                {"key": "af_amount",        "label": "AF ₹",             "fmt": "inr"},
                {"key": "disbursed",        "label": "Loans",            "fmt": "int"},
                {"key": "disbursed_amount", "label": "Disbursed ₹",      "fmt": "inr"},
                {"key": "ats",              "label": "ATS ₹",            "fmt": "inr"},
                {"key": "af_to_disb",       "label": "AF→Disb %",        "fmt": "pct"},
                {"key": "qm_commission",    "label": "QM commission ₹",  "fmt": "inr"},
            ],
            "rows": by_lender_rows,
            "note": ("Journey-grain. Lender = COALESCE(kyc_profiles.lender_name, "
                     "journey_workflows.lender_name). Journeys with no lender yet "
                     "appear only in Overall. Commission uses lender-specific "
                     "client share and GST from intel_rules."),
        },
        {
            "type": "table",
            "title": "Needs attention (all history, as of now)",
            "columns": [
                {"key": "item", "label": "Item", "fmt": "text"},
                {"key": "count", "label": "Count", "fmt": "int"},
                {"key": "note", "label": "Why it matters", "fmt": "text"},
            ],
            "rows": needs_rows,
        },
        {
            "type": "table",
            "title": "By channel (signup cohort — not affected by the basis toggle)",
            "columns": [
                {"key": "name", "label": "Channel", "fmt": "text"},
                {"key": "signups", "label": "Signups", "fmt": "int"},
                {"key": "af_paid", "label": "AF paid", "fmt": "int"},
                {"key": "signup_to_af", "label": "Signup→AF", "fmt": "pct"},
                {"key": "af_amount", "label": "AF ₹", "fmt": "inr"},
                {"key": "disbursed", "label": "Disbursed", "fmt": "int"},
                {"key": "signup_to_disb", "label": "Signup→Disb", "fmt": "pct"},
                {"key": "disbursed_amount", "label": "Disbursed ₹", "fmt": "inr"},
            ],
            "rows": by_channel_rows,
            "note": "Channel = utm_source at signup. 'Direct' catches blank / missing UTMs.",
        },
    ]

    return {
        "filters": {"d0": d0, "d1": d1, "channel": channel, "lender": lender, "basis": basis},
        "meta": {
            "data_until": freshness["data_until"].isoformat() if freshness.get("data_until") else None,
            # Additive field: "facts" (precomputed) or "live". Clients that
            # ignore unknown keys are unaffected.
            "source": source,
        },
        "kpis": kpis,
        "sections": sections,
    }


def _days(d0: str, d1: str) -> int:
    a = date.fromisoformat(d0)
    b = date.fromisoformat(d1)
    return (b - a).days + 1
