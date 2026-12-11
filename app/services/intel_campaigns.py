"""WhatsApp campaigns — Mis_portal_manish/intel/metrics.py:1850-2032 (page_campaigns,
_campaign_events) over campaigns/alltime.py + campaigns/funnel.py.

"What did campaigns cost in this period, and what did each application, AF and
disbursal cost — by lender and channel?"

Reads ONLY analytics.* (filled by app/workers/campaigns_import.py, never the
campaign DB on the request path):
  analytics.campaign_funnel  one row per campaign  (= alltime rows)
  analytics.campaign_events  credited outcomes     (= alltime events)
Each credited event is tagged, like the portal, with the journey of the same
user whose signup is NEAREST to the event (pandas merge_asof direction
"nearest"): channel / campaign family / lender for the global slicers; the
event's own lender is used when that journey has none.
Data freshness comes from the 'campaigns' rollup watermark (meta.data_until).
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta

from app.core.database import run_query
from app.services import _paging as PG
from app.services._sql import intel as I

NUMS = ["cost", "delivered", "clicked", "applications", "af_paid", "af_amount", "disbursed",
        "disbursed_amount", "rejected"]
OUT = NUMS[3:]

_EVENTS_SQL = """
SELECT e.campaign_id, e.phone_hash, e.event, e.amount::float AS amount, e.first_time,
       COALESCE(j.lender, e.lender) AS lender, j.channel, j.campaign_family
FROM analytics.campaign_events e
JOIN analytics.campaign_funnel cf
  ON cf.campaign_id = e.campaign_id AND cf.send_day BETWEEN %(d0)s::date AND %(d1)s::date
LEFT JOIN LATERAL (
    SELECT f.channel, f.campaign_family, f.lender
    FROM analytics.journey_facts f
    WHERE f.user_id = e.user_id::bpchar AND f.signup_at IS NOT NULL
    ORDER BY ABS(EXTRACT(EPOCH FROM f.signup_at - e.at)), f.signup_at
    LIMIT 1
) j ON e.user_id IS NOT NULL
"""


def _status() -> dict:
    rows = run_query("""
        SELECT (SELECT min(send_day) FROM analytics.campaign_funnel) AS first,
               w.synced_upto, w.last_success_at, w.last_error, w.last_error_at
        FROM (SELECT 1) x
        LEFT JOIN analytics.rollup_watermarks w ON w.source = 'campaigns'""")
    r = rows[0] if rows else {}
    err = r.get("last_error")
    if err and r.get("last_success_at") and r.get("last_error_at") and r["last_error_at"] < r["last_success_at"]:
        err = None
    return {"first": r["first"].isoformat() if r.get("first") else None,
            "refreshed_at": r["last_success_at"].isoformat() if r.get("last_success_at") else None,
            "data_until": r["synced_upto"].isoformat() if r.get("synced_upto") else None,
            "error": err}


def _outcomes(events: list[dict]) -> dict[str, dict]:
    """Per-campaign outcome counts from credited events (portal outcomes())."""
    sets = defaultdict(lambda: {"applications": set(), "af_paid": set(), "disbursed": set(), "rejected": set(),
                                "af_amount": 0.0, "disbursed_amount": 0.0})
    for e in events:
        s = sets[e["campaign_id"]]
        ev = e["event"]
        if ev == "application" and e["first_time"]:
            s["applications"].add(e["phone_hash"])
        elif ev == "af_paid" and e["first_time"]:
            s["af_paid"].add(e["phone_hash"])
            s["af_amount"] += e["amount"] or 0.0
        elif ev == "disbursed":
            s["disbursed"].add(e["phone_hash"])
            s["disbursed_amount"] += e["amount"] or 0.0
        elif ev == "rejected":
            s["rejected"].add(e["phone_hash"])
    return {cid: {"applications": float(len(s["applications"])), "af_paid": float(len(s["af_paid"])),
                  "af_amount": float(s["af_amount"]), "disbursed": float(len(s["disbursed"])),
                  "disbursed_amount": float(s["disbursed_amount"]), "rejected": float(len(s["rejected"]))}
            for cid, s in sets.items()}


_ZERO = {k: 0.0 for k in OUT}


def _share(o: dict, base: dict) -> float:
    """Slice share of a campaign: applications ratio, else AF ratio, else 0."""
    if base["applications"] > 0:
        return o["applications"] / base["applications"]
    if base["af_paid"] > 0:
        return o["af_paid"] / base["af_paid"]
    return 0.0


def _unit(r: dict) -> dict:
    r["cpa"] = r["cost"] / r["applications"] if r["applications"] else None
    r["cpc"] = r["cost"] / r["clicked"] if r["clicked"] else None
    r["cpaf"] = r["cost"] / r["af_paid"] if r["af_paid"] else None
    r["cpd"] = r["cost"] / r["disbursed"] if r["disbursed"] else None
    r["click_pct"] = I.r(r["clicked"], r["delivered"])
    r["app_pct"] = I.r(r["applications"], r["clicked"])
    # reminder campaigns to people who applied earlier get AF without new applications -> ratio meaningless
    r["af_pct"] = I.r(r["af_paid"], r["applications"]) if r["af_paid"] <= r["applications"] else None
    r["disb_pct"] = I.r(r["disbursed"], r["af_paid"])
    r["ret"] = round(r["af_amount"] / r["cost"], 2) if r["cost"] else None
    r["net"] = r["af_amount"] - r["cost"]
    return r


# ── "Every campaign" (paged in SQL) ──────────────────────────────────────────
# One row per campaign sent in the period, highest cost first. The portal's
# list (Python, stable sort by -cost over send_day, ord) is reproduced in SQL;
# per-row unit metrics (_unit) are computed on the page's rows only. The total
# row stays the whole period's total.
CAMPAIGNS_ID = "campaigns"
CAMPAIGNS_SPEC = PG.TableSpec(
    sortable={"cost": "x.cost", "date": "x.date", "label": "x.label", "type": "x.type",
              "delivered": "x.delivered", "clicked": "x.clicked", "applications": "x.applications",
              "af_paid": "x.af_paid", "af_amount": "x.af_amount", "disbursed": "x.disbursed",
              "disbursed_amount": "x.disbursed_amount", "rejected": "x.rejected"},
    default_sort="cost", default_dir="desc", tiebreak="x._ord ASC",
    search=("x.label", "x.type", "x.family"))


def campaigns_page(f: dict, req: PG.PageReq) -> dict:
    nums = ", ".join(f"COALESCE({c}, 0)::float8 AS {c}" for c in NUMS)
    base = (f"SELECT campaign_id::text AS _id, campaign_name AS label, send_day::text AS date, "
            f"campaign_type AS type, family, 1 AS n, {nums}, "
            f"ROW_NUMBER() OVER (ORDER BY send_day, ord) AS _ord "
            f"FROM analytics.campaign_funnel WHERE send_day BETWEEN %(d0)s::date AND %(d1)s::date")
    out = PG.paged_query(base, {"d0": f["d0"], "d1": f["d1"]}, CAMPAIGNS_SPEC, req, run=run_query)
    out["rows"] = I.clean([_unit({k: v for k, v in r.items() if k not in ("family", "_ord")})
                           for r in out["rows"]])
    return out


def _campaigns_first(camp: list[dict]) -> dict:
    """Page 1 (default sort) from the list page() already built — same rows
    and order as campaigns_page, without a second query."""
    req = PG.PageReq(sort=CAMPAIGNS_SPEC.default_sort, dir=CAMPAIGNS_SPEC.default_dir)
    return PG.envelope(I.clean(camp[:req.limit]), len(camp), req)


def _agg_rows(rows: list[dict], label: str) -> dict:
    return _unit({"label": label, "n": len(rows), **{c: float(sum(x[c] for x in rows)) for c in NUMS}})


def _grouped(df: list[dict], keyfn, labelfn, desc=False) -> list[dict]:
    groups: dict = defaultdict(list)
    for r in df:
        groups[keyfn(r)].append(r)
    out = [_agg_rows(groups[k], labelfn(k)) for k in sorted(groups)]
    return out[::-1] if desc else out


def _empty(note: str) -> dict:
    return {"kpis": [], "sections": [I.table("Campaigns", [I.col("x", "—", "text")], [], note=note)], "needs": []}


def page(f: dict) -> dict:
    st = _status()
    meta = {"data_until": st["data_until"], "campaigns_refreshed_at": st["refreshed_at"]}
    all_rows = run_query("SELECT campaign_id, send_day, campaign_name, family, campaign_type, cost, delivered, "
                         "clicked, applications, af_paid, af_amount, disbursed, disbursed_amount, rejected "
                         "FROM analytics.campaign_funnel ORDER BY send_day, ord")
    if not all_rows:
        if not st["refreshed_at"]:   # the import has never succeeded
            note = ("WhatsApp campaign data is not loaded: set CAMPAIGNS_API_URL + CAMPAIGNS_API_TOKEN (the MIS "
                    "portal's read-only campaigns API; or CAMPAIGNS_DB_* for a direct campaign-DB connection) and "
                    "the matching CAMPAIGN_PHONE_PEPPER in backend/.env, then restart the campaigns import worker."
                    + (f" Last import error: {st['error']}" if st.get("error") else ""))
            return {**_empty(note), "meta": meta}
        return {**_empty("Campaign history is being computed (first run ~15 minutes). Reload shortly."), "meta": meta}
    d0, d1 = date.fromisoformat(f["d0"]), date.fromisoformat(f["d1"])
    df = [dict(r, **{c: float(r[c] or 0) for c in NUMS}) for r in all_rows if d0 <= r["send_day"] <= d1]
    dim = I.dim_col(f)
    sliced = bool(f.get("channel") or f.get("lf"))

    ev = run_query(_EVENTS_SQL, {"d0": f["d0"], "d1": f["d1"]}) if df else []
    if f.get("channel"):
        ev = [e for e in ev if e[dim] == f["channel"]]
    if f.get("lf"):
        ev = [e for e in ev if e["lender"] is None] if f["lf"] == "none" else [e for e in ev if e["lender"] == f["lf"]]

    if sliced:   # outcomes of the slice; cost / audience shared out by the slice's share of applications
        o_all = _outcomes(ev)
        for r in df:
            o = o_all.get(r["campaign_id"], _ZERO)
            sh = _share(o, r)
            for k in ("cost", "delivered", "clicked"):
                r[k] = r[k] * sh
            r.update(o)

    tot = _agg_rows(df, "Total")
    COLS = [I.col("n", "Campaigns"), I.col("cost", "Cost ₹", "inr"), I.col("delivered", "Delivered"),
            I.col("clicked", "Clicked"), I.col("click_pct", "Click %", "pct"), I.col("applications", "Applications"),
            I.col("cpa", "Cost / application ₹", "inr2"), I.col("app_pct", "Click→App", "pct"),
            I.col("af_paid", "AF paid"), I.col("cpaf", "Cost / AF ₹", "inr2"), I.col("af_pct", "App→AF", "pct"),
            I.col("af_amount", "AF ₹", "inr"), I.col("disbursed", "Disbursed"),
            I.col("cpd", "Cost / disbursal ₹", "inr"), I.col("disb_pct", "AF→Disb.", "pct"),
            I.col("disbursed_amount", "Disbursed ₹", "inr"), I.col("rejected", "Rejected"),
            I.col("ret", "AF ₹ ÷ cost", "x"), I.col("net", "Net ₹ (AF − cost)", "inr")]
    total_row = I.clean([tot])[0]

    def T(title, first, rws, note=""):
        return I.table(title, [first] + COLS, rws, note=note, total=total_row)

    lf = f.get("lf")
    slice_txt = " · ".join(x for x in [f.get("channel"),
                                       {"none": "no lender"}.get(lf, I.lender_name(lf) if lf else None)] if x)
    note_src = (f"Campaigns SENT from {f['d0']} to {f['d1']} (first campaign {st['first'] or '—'}; pick 'Since start' "
                f"for the whole history). Outcomes credited as on the Campaigns page: each application / AF / disbursal "
                f"goes to the person's latest campaign click within 7 days before it (else the latest delivered "
                f"message), up to 8 days after sending; applications and AF are first-time only. Cost = SmartPing "
                f"billed cost; cost per application = campaign cost ÷ applications."
                + (f" Slice {slice_txt}: outcomes of applications from that slice; each campaign's cost, delivered and "
                   f"clicked are shared out by the slice's share of its applications (lender is decided after applying, "
                   f"so cost cannot be split any other way)." if sliced else "")
                + f" Refreshed {(st['refreshed_at'] or '—')[:16].replace('T', ' ')} IST; "
                  f"campaigns of the last 10 days still gain outcomes.")
    if not df:
        return {**_empty(f"No campaigns sent between {f['d0']} and {f['d1']}. " + note_src), "meta": meta}

    month = _grouped(df, lambda r: (r["send_day"].year, r["send_day"].month),
                     lambda k: date(k[0], k[1], 1).strftime("%b %Y"))
    week = _grouped(df, lambda r: r["send_day"] - timedelta(days=r["send_day"].weekday()),
                    lambda d: f"{d:%d %b} – {d + timedelta(days=6):%d %b}", desc=True)
    day = _grouped(df, lambda r: r["send_day"], lambda d: d.strftime("%Y-%m-%d (%a)"), desc=True)
    ctype = sorted(_grouped(df, lambda r: r["campaign_type"] or "Lead", str), key=lambda r: -r["cost"])
    fam = sorted(_grouped(df, lambda r: r["family"] or "—", str), key=lambda r: -r["cost"])
    camp = sorted((_unit({"_id": str(r["campaign_id"]), "label": r["campaign_name"],
                          "date": r["send_day"].isoformat(), "type": r["campaign_type"],
                          "n": 1, **{c: float(r[c]) for c in NUMS}}) for r in df), key=lambda r: -r["cost"])

    # split of the selection by lender and by channel (cost shared by application share)
    cmap = {r["campaign_id"]: r for r in df}

    def split(key, label_fn):
        if not ev:
            return []
        apps_all = _outcomes(ev)
        groups: dict = defaultdict(list)
        for e in ev:
            groups[e[key] if e[key] is not None else "__none__"].append(e)
        out = []
        for k in sorted(groups):
            o = _outcomes(groups[k])
            r = {"label": label_fn(None if k == "__none__" else k), "cost": 0.0, "delivered": 0.0, "clicked": 0.0,
                 **{c: 0.0 for c in OUT}}
            n = 0
            for cid, c in cmap.items():
                oc = o.get(cid, _ZERO)
                sh = _share(oc, apps_all.get(cid, _ZERO))
                for m in ("cost", "delivered", "clicked"):
                    r[m] += c[m] * sh
                for m in OUT:
                    r[m] += oc[m]
                n += sum(oc.values()) > 0
            r["n"] = n
            out.append(_unit(r))
        return sorted(out, key=lambda x: -x["applications"])

    by_lender = split("lender", lambda v: I.lender_name(v) if v else "No lender yet")
    by_channel = split(dim, lambda v: v or "unknown")
    trend = [{"x": r["label"].split(" (")[0][5:], "cpa": round(r["cpa"], 2) if r["cpa"] else 0} for r in day[::-1]]
    days = len({r["send_day"] for r in df})
    k = [I.kpi("Campaigns sent", len(df), note=f"{days} send day{'s' if days != 1 else ''} · {f['d0']} → {f['d1']}"),
         I.kpi("Campaign cost" + (" (shared)" if sliced else ""), tot["cost"], "inr"),
         I.kpi("Applications", tot["applications"], note=f"{tot['app_pct'] or 0}% of clickers"),
         I.kpi("Cost per application", tot["cpa"], "inr2", note="campaign cost ÷ applications"),
         I.kpi("AF paid", tot["af_paid"], note=f"cost per AF {I.inr(tot['cpaf'])}" if tot["cpaf"] else ""),
         I.kpi("Disbursed", tot["disbursed"], note=f"cost per disbursal {I.inr(tot['cpd'])}" if tot["cpd"] else ""),
         I.kpi("AF ₹ ÷ campaign cost", tot["ret"], "x", note=f"net {I.inr(tot['net'])} (AF ₹ − cost)"),
         I.kpi("Cost per click", tot["cpc"], "inr2")]
    camp_cols = [I.col("label", "Campaign", "text"), I.col("date", "Sent", "text"), I.col("type", "Type", "text")] + COLS[1:]
    split_note = "Cost, delivered and clicked shared out by each row's share of the campaign's applications."
    secs = [I.chart("lines", "Cost per application by send date (₹)", "x", [["cpa", "Cost / application ₹"]], trend),
            T("By month", I.col("label", "Month", "text"), month, note=note_src),
            T("By lender", I.col("label", "Lender", "text"), by_lender,
              note=split_note + " 'No lender yet' = applications not yet routed to a lender."),
            T("By channel partner", I.col("label", "Channel", "text"), by_channel,
              note=split_note + " Channel = source of the journey the outcome belongs to (same as the Channel filter)."),
            T("By week (Mon–Sun, latest first)", I.col("label", "Week", "text"), week),
            T("By campaign type", I.col("label", "Type", "text"), ctype,
              note="Lead = new-audience campaigns; In-funnel = reminders to people already in the journey (type set on "
                   "the Campaigns page). AF-not-paid reminders bring AF from people who applied earlier, so their cost "
                   "per application is high and App→AF is left blank."),
            T("By send date (latest first)", I.col("label", "Send date", "text"), day),
            T("By campaign family (highest cost first)", I.col("label", "Family", "text"), fam),
            I.paged_table("Every campaign (highest cost first)", camp_cols, _campaigns_first(camp),
                          CAMPAIGNS_ID, CAMPAIGNS_SPEC, total=total_row)]
    if st.get("error"):
        secs.insert(0, I.table("Refresh problem", [I.col("e", "Error", "text")], [{"e": st["error"]}],
                               note="Showing the last good data."))
    return {"kpis": k, "sections": secs, "needs": [], "meta": meta}
