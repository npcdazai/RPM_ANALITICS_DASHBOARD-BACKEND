"""Shared SQL + helpers for the Lending Intelligence pages (INTEL_PORT_PLAN.md §0.4).

Every intel page reads ``analytics.journey_facts`` (never the live journey
CTE). This module is the SQL counterpart of Mis_portal_manish/intel/metrics.py:

    portal                      here
    ------------------------    ---------------------------------------------
    _filter(j, f)  (:248)       filters_sql(f)             global slicers
    enrich(j, rules) (:81)      enriched_cte(f, rules)     CTE `_e`: facts + money columns
    agg(j, d0, d1, basis) (:140) agg_select(basis)  +  finish_agg(row, ...)
    _breakdown (:238)           breakdown(f, key_expr, ...)
    lender_split (:213)         lender_split(f, ...)

Conventions
  * Every request value (dates, channel, lender, every rules number) is a bound
    parameter (`%(name)s`). Only SQL generated here from fixed strings is
    interpolated. `bind()` collects the parameters for one statement.
  * Date ranges are half-open on raw timestamptz columns
    (`col >= d0 AND col < d1 + 1`) so they stay sargable; the session time
    zone is Asia/Kolkata, so `%(d0)s::date` is IST midnight.
  * Rates: sum of numerators / sum of denominators; zero denominator -> None.

The filter dict `f` (built by app/routers/_intel_common.py::resolve_filters,
same keys as the portal's _intel_filters, app.py:673-681):
    d0, d1     ISO dates            basis   'cohort' | 'event'
    dim        'channel' | 'campaign_family' (dimension of the channel slicer)
    dim_label  'Channel' | 'Campaign family'
    channel    value of that dimension, absent when not filtered
    lf         full lender name, 'none' (no lender assigned yet), or absent
    + any validated page-specific parameter (mode, month, grain, ...)
"""
from __future__ import annotations

import math
from datetime import date, datetime
from decimal import Decimal

from app.core.database import run_query

FACTS = "analytics.journey_facts"

# Portal STAGES (metrics.py:21-22).
STAGES = [("signup", "Signup"), ("af_paid", "AF paid"), ("kyc_done", "KYC complete"),
          ("app_done", "Loan application"), ("submitted", "Sent to lender"),
          ("approved", "Lender approved"), ("disbursed", "Disbursed")]

EVENT_COLS = ["signup_at", "af_at", "kyc_done_at", "last_activity_at", "submitted_at",
              "approved_at", "lender_rejected_at", "disbursed_at"]


# ── Small helpers (metrics.py:26-77) ─────────────────────────────────────────

def r(n, d):
    """Rate in % (2 dp); None when the denominator is 0 / None."""
    return None if not d else round(100.0 * float(n or 0) / float(d), 2)


def inr(v) -> str:
    """₹ with Indian digit grouping: 1363131 -> ₹13,63,131 (metrics.py:38)."""
    n = int(round(float(v or 0)))
    sgn, s_ = ("-" if n < 0 else ""), str(abs(n))
    if len(s_) > 3:
        head, tail = s_[:-3], s_[-3:]
        head = ",".join([head[max(0, i - 2):i] for i in range(len(head), 0, -2)][::-1])
        s_ = head + "," + tail
    return f"{sgn}₹{s_}"


def col(key: str, label: str, fmt: str = "int") -> dict:
    """Column spec. Same shape as the Executive Overview columns."""
    return {"key": key, "label": label, "fmt": fmt}


def kpi(label, value, fmt="int", note="", group=None, pending=False) -> dict:
    if isinstance(value, float) and math.isnan(value):
        value = None
    k = {"label": label, "value": _num(value), "fmt": fmt, "note": note, "pending": pending}
    if group:
        k["group"] = group
    return k


def table(title, columns, rows, note="", **kw) -> dict:
    return {"type": "table", "title": title, "note": note, "columns": columns,
            "rows": clean(rows), **kw}


def paged_table(title, columns, first: dict, table_id: str, spec, note="", **kw) -> dict:
    """A record-list table served page by page (app/services/_paging.py).
    `first` = the page-1 envelope. The frontend fetches further pages from
    GET /api/intel/<page>/table/<table_id> with the page's own filters plus
    page / page_size / sort / dir / q."""
    paging = {k: first[k] for k in ("total", "page", "page_size", "pages", "has_next", "has_previous",
                                    "sort", "dir", "q")}
    paging.update(id=table_id, sortable=list(spec.sortable), searchable=bool(spec.search),
                  page_sizes=[10, 25, 50, 100])
    return {"type": "table", "title": title, "note": note, "columns": columns,
            "rows": clean(first["rows"]), "paging": paging, **kw}


def chart(kind, title, x, series, rows, note="", **kw) -> dict:
    """kind: 'lines' | 'bars'. series: [[key, label], ...]."""
    return {"type": kind, "title": title, "note": note, "x": x,
            "series": [list(s) for s in series], "rows": clean(rows), **kw}


def need(item, why, how="") -> dict:
    return {"item": item, "why": why, "how": how}


def _num(v):
    if isinstance(v, Decimal):
        v = float(v)
    if isinstance(v, float):
        return None if math.isnan(v) else round(v, 2)
    return v


def clean(rows):
    """JSON-safe rows: Decimal/float -> rounded float, timestamps ->
    'YYYY-MM-DD HH:MM', dates -> ISO (metrics.py:62-77)."""
    out = []
    for row in rows or []:
        o = {}
        for k, v in row.items():
            if isinstance(v, datetime):
                v = v.strftime("%Y-%m-%d %H:%M")
            elif isinstance(v, date):
                v = v.isoformat()
            else:
                v = _num(v)
            o[k] = v
        out.append(o)
    return out


def days_between(d0: str, d1: str) -> int:
    return (date.fromisoformat(d1) - date.fromisoformat(d0)).days + 1


def lender_name(full) -> str:
    """'FINTREE FINANCE PRIVATE LIMITED' -> 'Fintree' (metrics.py:202).

    15-Dec-2026: two Fintree entities differ only in the legal suffix, so the
    first word alone names them both and the reader cannot tell the PayDay
    product from the main one. Those carry an explicit display name.
    """
    from app.services import _intel_rules as R   # local: avoids a cycle
    if not full:
        return "No lender"
    return R.with_product(str(full).split(" ")[0].title(), full)


# ── Parameter binding ────────────────────────────────────────────────────────

class Binder:
    """Collects bound parameters under generated names."""

    def __init__(self, base: dict | None = None):
        self.params: dict = dict(base or {})
        self._n = 0

    def __call__(self, value) -> str:
        self._n += 1
        name = f"b{self._n}"
        self.params[name] = value
        return f"%({name})s"


def in_range(col_: str) -> str:
    """Half-open IST day range on a raw timestamptz column (sargable)."""
    return f"({col_} >= %(d0)s::date AND {col_} < (%(d1)s::date + 1))"


# ── As-of (E4, 11-Dec-2026; switch added the same day) ──────────────────────
# Backlog tables are "as of now" by default. With the page switch
# as_of=range_end they are as of the end of the selected range (IST midnight
# after d1), never later than the real now: an older range shows the backlog
# as it stood then. AS_OF needs %(d1)s bound. When the range ends today or
# later both settings give the same result (the "now" SQL is used).
AS_OF = "LEAST(now(), (%(d1)s::date + 1)::timestamptz)"


def as_of_is_now(f: dict | None) -> bool:
    """True unless f asks for as_of=range_end AND the range ends before today (IST)."""
    from app.utils.dates import today_ist
    return (f or {}).get("as_of") != "range_end" or f["d1"] >= today_ist().isoformat()


def as_of_sql(f: dict | None) -> str:
    return "now()" if as_of_is_now(f) else AS_OF


def unpaid_lead_as_of(f: dict | None, a: str = "") -> str:
    """Partner lead that had not paid AF (and was not rejected): now, or at AS_OF."""
    p = f"{a}." if a else ""
    if as_of_is_now(f):
        # metrics.py:276 (portal, as of now)
        return f"NOT {p}af_paid AND NOT {p}is_direct AND NOT COALESCE({p}is_rejected, FALSE)"
    return (f"{p}signup_at < {AS_OF} AND NOT {p}is_direct "
            f"AND NOT (COALESCE({p}af_paid, FALSE) AND {p}af_at < {AS_OF}) "
            f"AND NOT (COALESCE({p}is_rejected, FALSE) AND COALESCE({p}last_activity_at, {p}signup_at) < {AS_OF})")


def age_days_as_of(f: dict | None, a: str = "") -> str:
    p = f"{a}." if a else ""
    return f"FLOOR(EXTRACT(EPOCH FROM {as_of_sql(f)} - {p}signup_at) / 86400)"


def as_of_label(f: dict) -> str:
    return "as of now" if as_of_is_now(f) else f"as of end of {f['d1']}"


def rfd_sql(a: str = "f") -> str:
    """E2 (11-Dec-2026) Ready For Disbursal, as the admin export's "Ready For
    Disbursement": the journey is at the disbursement step, AF paid, not
    rejected, and its loan is not yet disbursed (status rule active / closed /
    overdue) nor cancelled. A current state (journey_facts holds no history),
    so it is always "now". Replica 11-Dec-2026: 171 journeys, all approved,
    loan status ready_for_disbursement."""
    return (f"({a}.current_step = 'disbursement' AND NOT COALESCE({a}.is_rejected, FALSE) "
            f"AND COALESCE({a}.af_paid, FALSE) AND NOT COALESCE({a}.disbursed, FALSE) "
            f"AND COALESCE({a}.loan_status, '') NOT IN ('active', 'closed', 'overdue', 'cancelled', 'rejected'))")


# ── Filters (metrics.py:248) ─────────────────────────────────────────────────

def dim_col(f: dict) -> str:
    """The channel slicer's dimension. `f["dim"]` as in the portal
    (app.py:675): 'campaign_family' when view=family, else 'channel'."""
    return "campaign_family" if f.get("dim") == "campaign_family" or f.get("view") == "family" else "channel"


def filters_sql(f: dict, b: Binder, alias: str = "f", lender: bool = True,
                channel: bool = True) -> str:
    """Global slicers as a predicate. `lender=False` for tables that ignore
    the lender slicer (lender_split)."""
    from app.services import _intel_rules as R   # local: avoids a cycle
    parts = ["TRUE"]
    if channel and f.get("channel"):
        parts.append(f"{alias}.{dim_col(f)} = {b(f['channel'])}")
    if lender and f.get("lf"):
        if f["lf"] == "none":
            parts.append(f"{alias}.lender IS NULL")
        else:
            # 15-Dec-2026: one lender can reach journey_facts under more than
            # one legal spelling, so a single slicer value matches every
            # spelling behind it (_intel_rules.lender_spellings).
            parts.append(f"{alias}.lender = ANY({b(R.lender_spellings(f['lf']))})")
    return " AND ".join(parts)


# ── enrich() as SQL (metrics.py:81-118) ──────────────────────────────────────

def _share_exprs(rules: dict, b: Binder, a: str) -> tuple[str, str]:
    """(share_fraction_expr, window_days_expr) for each row.

    Portal semantics: terms sorted by effective_from; '*' terms applied first,
    then channel-specific ones, each later term overriding earlier ones for
    rows with af_at >= effective_from. A specific term matches channel,
    utm_source or campaign_family. Rows matching nothing: share 0, window 30."""
    terms = sorted(rules.get("af_share") or [], key=lambda t: str(t.get("effective_from")))
    ordered = [t for t in terms if t.get("channel") == "*"] + [t for t in terms if t.get("channel") != "*"]
    share_w, window_w = [], []
    for t in reversed(ordered):        # highest priority first
        cond = f"{a}.af_at >= {b(str(t['effective_from']))}::date"
        if t.get("channel") != "*":
            c = b(t["channel"])
            cond += f" AND ({a}.channel = {c} OR {a}.utm_source = {c} OR {a}.campaign_family = {c})"
        share_w.append(f"WHEN {cond} THEN {b(float(t['share_pct']) / 100.0)}::numeric")
        window_w.append(f"WHEN {cond} THEN {b(float(t.get('window_days') or 30))}::numeric")
    share = f"(CASE {' '.join(share_w)} ELSE 0 END)" if share_w else "0::numeric"
    window = f"(CASE {' '.join(window_w)} ELSE 30 END)" if window_w else "30::numeric"
    return share, window


def _lender_exprs(rules: dict, b: Binder, a: str) -> tuple[str, str]:
    """(client_share_fraction_expr, settle_days_expr) per row (metrics.py:108-113):
    exact lender name, disbursed_at >= effective_from, later terms win."""
    terms = sorted(rules.get("lenders") or [], key=lambda t: str(t.get("effective_from")))
    cs_w, st_w = [], []
    for t in reversed(terms):
        cond = (f"{a}.lender = {b(t['lender'])} AND {a}.disbursed_at >= "
                f"{b(str(t['effective_from']))}::date")
        cs_w.append(f"WHEN {cond} THEN {b(float(t['client_share_pct']) / 100.0)}::numeric")
        st_w.append(f"WHEN {cond} THEN {b(float(t.get('settle_days') or 14))}::numeric")
    cs = f"(CASE {' '.join(cs_w)} ELSE 0 END)" if cs_w else "0::numeric"
    st = f"(CASE {' '.join(st_w)} ELSE 14 END)" if st_w else "14::numeric"
    return cs, st


def enriched_cte(f: dict, rules: dict, b: Binder, *, lender_filter: bool = True,
                 channel_filter: bool = True, where: str = "TRUE", name: str = "_e") -> str:
    """CTE `{name}`: filtered journey facts + the portal's money columns:
    is_direct, af_lag_days, share_rate, partner_eligible, partner_late,
    partner_share, af_retained, partner_payout_at, client_share, qm_commission,
    commission_due_at. `where` adds a predicate on alias `f` (e.g. a date
    window that keeps the scan small)."""
    share, window = _share_exprs(rules, b, "f")
    cs, settle = _lender_exprs(rules, b, "f")
    direct = b([str(x) for x in (rules.get("direct_channels") or [])] or ["__none__"])
    gst = b(1 + float(rules.get("gst_pct", 18.0)) / 100.0)
    payout = b(int(rules.get("partner_payout_days", 15)))
    flt = filters_sql(f, b, "f", lender=lender_filter, channel=channel_filter)
    return f"""
    {name}_0 AS (
        SELECT f.*,
               (f.utm_source = ANY({direct}::text[]) OR f.channel = ANY({direct}::text[])) AS is_direct,
               {share} AS _share, {window} AS _window, {cs} AS client_share, {settle} AS _settle
        FROM {FACTS} f
        WHERE {flt} AND ({where})
    ),
    {name} AS (
        SELECT x.*,
               EXTRACT(EPOCH FROM x.af_at - x.signup_at) / 86400.0 AS af_lag_days,
               (x.af_paid AND NOT x.is_direct
                AND x.af_at - x.signup_at <= make_interval(secs => x._window * 86400)) AS partner_eligible,
               (x.af_paid AND NOT x.is_direct
                AND NOT COALESCE(x.af_at - x.signup_at <= make_interval(secs => x._window * 86400), FALSE))
                   AS partner_late,
               CASE WHEN x.af_paid AND NOT x.is_direct
                         AND x.af_at - x.signup_at <= make_interval(secs => x._window * 86400)
                    THEN x._share ELSE 0 END AS share_rate,
               CASE WHEN x.af_paid AND NOT x.is_direct
                         AND x.af_at - x.signup_at <= make_interval(secs => x._window * 86400)
                    THEN ROUND(COALESCE(x.af_amount, 0) * x._share, 2) ELSE 0 END AS partner_share,
               COALESCE(x.af_amount, 0) - CASE WHEN x.af_paid AND NOT x.is_direct
                         AND x.af_at - x.signup_at <= make_interval(secs => x._window * 86400)
                    THEN ROUND(COALESCE(x.af_amount, 0) * x._share, 2) ELSE 0 END AS af_retained,
               CASE WHEN x.af_paid AND NOT x.is_direct
                         AND x.af_at - x.signup_at <= make_interval(secs => x._window * 86400)
                    THEN x.af_at + make_interval(days => {payout}) END AS partner_payout_at,
               CASE WHEN x.disbursed
                    THEN ROUND((COALESCE(x.processing_fee, 0)
                                - COALESCE(x.principal_amount, 0) * x.client_share) / {gst}, 2)
                    ELSE 0 END AS qm_commission,
               CASE WHEN x.disbursed THEN x.disbursed_at + make_interval(secs => x._settle * 86400) END
                   AS commission_due_at
        FROM {name}_0 x
    )"""


# ── agg() (metrics.py:140-198) ───────────────────────────────────────────────

def masks(basis: str) -> dict[str, str]:
    """Row masks per measure. Cohort: everything on journeys that signed up in
    the range. Event: each measure on its own event date."""
    if basis == "cohort":
        c = in_range("signup_at")
        return {"sig": c, "af": f"{c} AND af_paid", "kyc": f"{c} AND kyc_done",
                "app": f"{c} AND app_done", "sub": f"{c} AND submitted",
                "appr": f"{c} AND approved", "rej": f"{c} AND lender_rejected",
                "scr": f"{c} AND screening_exit", "dis": f"{c} AND disbursed"}
    return {"sig": in_range("signup_at"),
            "af": f"{in_range('af_at')} AND af_paid",
            "kyc": f"{in_range('kyc_done_at')} AND kyc_done",
            "app": f"{in_range('last_activity_at')} AND app_done",
            "sub": f"{in_range('submitted_at')} AND submitted",
            "appr": f"{in_range('approved_at')} AND approved",
            "rej": f"{in_range('COALESCE(lender_rejected_at, last_activity_at)')} AND lender_rejected",
            "scr": f"{in_range('last_activity_at')} AND screening_exit",
            "dis": f"{in_range('disbursed_at')} AND disbursed"}


def window_sql(basis: str) -> str:
    """Rows that can contribute to agg() for the range (metrics.py:230-235).
    Use as the `where` of enriched_cte to keep the scan small."""
    if basis == "cohort":
        return in_range("f.signup_at")
    return "(" + " OR ".join(in_range(f"f.{c}") for c in EVENT_COLS) + ")"


def agg_select(basis: str) -> str:
    """Aggregate select list over the enriched CTE (no FROM / GROUP BY).
    Feed one row of it to finish_agg()."""
    m = masks(basis)
    c = in_range("signup_at")
    ra, rl, rc = "COALESCE(repeat_af, FALSE)", "COALESCE(repeat_loan, FALSE)", "COALESCE(repeat_cust, FALSE)"
    return f"""
        COUNT(*) FILTER (WHERE {m['sig']})                                    AS signups,
        COUNT(*) FILTER (WHERE {m['af']})                                     AS af_paid,
        COALESCE(SUM(af_amount) FILTER (WHERE {m['af']}), 0)                  AS af_amount,
        COUNT(*) FILTER (WHERE {m['af']} AND NOT {ra})                        AS new_af,
        COUNT(*) FILTER (WHERE {m['af']} AND {ra})                            AS repeat_af,
        COALESCE(SUM(af_amount) FILTER (WHERE {m['af']} AND NOT {ra}), 0)     AS new_af_amt,
        COALESCE(SUM(af_amount) FILTER (WHERE {m['af']} AND {ra}), 0)         AS repeat_af_amt,
        COALESCE(SUM(partner_share) FILTER (WHERE {m['af']}), 0)              AS partner_share,
        COALESCE(SUM(af_retained) FILTER (WHERE {m['af']}), 0)                AS af_retained,
        COUNT(*) FILTER (WHERE {m['af']} AND partner_eligible)                AS eligible_af,
        COUNT(*) FILTER (WHERE {m['af']} AND partner_late)                    AS late_af,
        COUNT(*) FILTER (WHERE {m['kyc']})                                    AS kyc_done,
        COUNT(*) FILTER (WHERE {m['app']})                                    AS app_done,
        COUNT(*) FILTER (WHERE {m['sub']})                                    AS submitted,
        COUNT(*) FILTER (WHERE {m['appr']})                                   AS approved,
        COUNT(*) FILTER (WHERE {m['rej']})                                    AS lender_rejected,
        COUNT(*) FILTER (WHERE {m['scr']})                                    AS screening_exit,
        COUNT(*) FILTER (WHERE {m['dis']})                                    AS disbursed,
        COUNT(*) FILTER (WHERE {m['dis']} AND NOT {rl})                       AS new_disb,
        COUNT(*) FILTER (WHERE {m['dis']} AND {rl})                           AS repeat_disb,
        COALESCE(SUM(principal_amount) FILTER (WHERE {m['dis']}), 0)          AS principal,
        COALESCE(SUM(principal_amount) FILTER (WHERE {m['dis']} AND NOT {rl}), 0) AS new_amt,
        COALESCE(SUM(principal_amount) FILTER (WHERE {m['dis']} AND {rl}), 0) AS repeat_amt,
        COALESCE(SUM(processing_fee) FILTER (WHERE {m['dis']}), 0)            AS pf,
        COALESCE(SUM(qm_commission) FILTER (WHERE {m['dis']}), 0)             AS qm_commission,
        COUNT(*) FILTER (WHERE {c})                                           AS c_sig,
        COUNT(*) FILTER (WHERE {c} AND af_paid)                               AS c_af,
        COUNT(*) FILTER (WHERE {c} AND disbursed)                             AS c_dis,
        COUNT(*) FILTER (WHERE {c} AND disbursed AND af_paid)                 AS c_af_dis,
        COUNT(*) FILTER (WHERE {c} AND NOT {rc})                              AS c_sig_new,
        COUNT(*) FILTER (WHERE {c} AND NOT {rc} AND af_paid)                  AS c_af_new,
        COUNT(*) FILTER (WHERE {c} AND NOT {rc} AND af_paid AND disbursed)    AS c_af_dis_new,
        COUNT(*) FILTER (WHERE {c} AND {rc})                                  AS c_sig_repeat,
        COUNT(*) FILTER (WHERE {c} AND {rc} AND af_paid)                      AS c_af_repeat,
        COUNT(*) FILTER (WHERE {c} AND {rc} AND af_paid AND disbursed)        AS c_af_dis_repeat"""


_INT_KEYS = ("signups", "af_paid", "new_af", "repeat_af", "eligible_af", "late_af", "kyc_done",
             "app_done", "submitted", "approved", "lender_rejected", "screening_exit", "disbursed",
             "new_disb", "repeat_disb")
_FLOAT_KEYS = ("af_amount", "new_af_amt", "repeat_af_amt", "partner_share", "af_retained",
               "principal", "new_amt", "repeat_amt", "pf", "qm_commission")


def finish_agg(row: dict, d0: str, d1: str, rules: dict | None = None,
               whatsapp_cost: float = 0.0) -> dict:
    """Derived measures of agg() from one aggregate row (metrics.py:167-198).
    `rules` given -> cost, contribution and operating result too (the
    WhatsApp cost only when rules.costs.include_whatsapp_cost)."""
    o = {k: int(row.get(k) or 0) for k in _INT_KEYS}
    o.update({k: float(row.get(k) or 0) for k in _FLOAT_KEYS})
    o["avg_af"] = o["af_amount"] / o["af_paid"] if o["af_paid"] else None
    o["avg_ticket"] = o["principal"] / o["disbursed"] if o["disbursed"] else None
    o["ats_new"] = o["new_amt"] / o["new_disb"] if o["new_disb"] else None
    o["ats_repeat"] = o["repeat_amt"] / o["repeat_disb"] if o["repeat_disb"] else None
    o["af_to_disb_period"] = r(o["disbursed"], o["af_paid"])
    o["af_to_disb_period_new"] = r(o["new_disb"], o["new_af"])
    o["af_to_disb_period_repeat"] = r(o["repeat_disb"], o["repeat_af"])
    o["revenue"] = o["af_amount"] + o["qm_commission"]
    days = days_between(d0, d1)
    o["days"] = days
    o["leads_per_day"] = o["signups"] / days
    if rules is not None:
        cst = rules["costs"]
        wa = float(whatsapp_cost or 0) if cst.get("include_whatsapp_cost") else 0.0
        unit = (o["signups"] * float(cst.get("per_signup") or 0) + o["af_paid"] * float(cst.get("per_af") or 0)
                + o["disbursed"] * float(cst.get("per_disbursal") or 0))
        o["whatsapp_cost"] = wa
        o["direct_cost"] = wa + unit
        o["overhead"] = float(cst.get("overhead_per_month") or 0) / 30 * days
        o["contribution"] = o["revenue"] - o["partner_share"] - o["direct_cost"]
        o["operating_result"] = o["contribution"] - o["overhead"]
    g = lambda k: int(row.get(k) or 0)  # noqa: E731
    o["signup_to_af"] = r(g("c_af"), g("c_sig"))
    o["signup_to_disb"] = r(g("c_dis"), g("c_sig"))
    o["af_to_disb"] = r(g("c_af_dis"), g("c_af"))
    for nm in ("new", "repeat"):
        o[f"signup_to_af_{nm}"] = r(g(f"c_af_{nm}"), g(f"c_sig_{nm}"))
        o[f"af_to_disb_{nm}"] = r(g(f"c_af_dis_{nm}"), g(f"c_af_{nm}"))
    return o


# ── Ready-made queries ───────────────────────────────────────────────────────

def base_params(f: dict) -> dict:
    return {"d0": f["d0"], "d1": f["d1"]}


def agg(f: dict, rules: dict, *, d0: str | None = None, d1: str | None = None,
        basis: str | None = None, extra_where: str = "TRUE", extra_params: dict | None = None,
        whatsapp_cost: float = 0.0, with_costs: bool = False, lender_filter: bool = True) -> dict:
    """One agg() over the filtered facts for [d0, d1] (defaults: f's range)."""
    d0, d1, basis = d0 or f["d0"], d1 or f["d1"], basis or f["basis"]
    b = Binder({"d0": d0, "d1": d1, **(extra_params or {})})
    sql = (f"WITH {enriched_cte(f, rules, b, lender_filter=lender_filter, where=window_sql(basis) + ' AND ' + extra_where)} "
           f"SELECT {agg_select(basis)} FROM _e")
    row = run_query(sql, b.params)[0]
    return finish_agg(row, d0, d1, rules if with_costs else None, whatsapp_cost)


def grouped(f: dict, rules: dict, key_expr: str, *, d0: str | None = None, d1: str | None = None,
            basis: str | None = None, extra_where: str = "TRUE", extra_params: dict | None = None,
            lender_filter: bool = True, channel_filter: bool = True,
            with_costs: bool = False) -> list[tuple]:
    """[(key, agg_dict), ...] — one agg() per value of `key_expr` (an SQL
    expression over the enriched columns, e.g. 'channel' or 'lender').
    `with_costs`: pass the rules to finish_agg with no WhatsApp cost — what
    the portal's _breakdown does (agg(..., rules, None))."""
    d0, d1, basis = d0 or f["d0"], d1 or f["d1"], basis or f["basis"]
    b = Binder({"d0": d0, "d1": d1, **(extra_params or {})})
    cte = enriched_cte(f, rules, b, lender_filter=lender_filter, channel_filter=channel_filter,
                       where=window_sql(basis) + " AND " + extra_where)
    sql = f"WITH {cte} SELECT {key_expr} AS _key, {agg_select(basis)} FROM _e GROUP BY 1"
    return [(row["_key"], finish_agg(row, d0, d1, rules if with_costs else None))
            for row in run_query(sql, b.params)]


def breakdown(f: dict, rules: dict, key_expr: str, **kw) -> list[dict]:
    """_breakdown (metrics.py:238): one row per key with any signup, AF or
    disbursal in range, sorted by signups descending. NULL keys are dropped
    (pandas groupby drops NaN). Cost / contribution fields included (rules
    applied, WhatsApp cost 0), as in the portal."""
    kw.setdefault("with_costs", True)
    rows = [{"name": k, **a} for k, a in grouped(f, rules, key_expr, **kw)
            if k is not None and (a["signups"] or a["af_paid"] or a["disbursed"])]
    # portal: keys in sorted order, then a stable sort by -signups → ties by name
    return sorted(sorted(rows, key=lambda x: str(x["name"])), key=lambda x: -x["signups"])


# ── WhatsApp campaign cost (metrics.py:127-136) ──────────────────────────────

def campaign_cost_rows(d0: str, d1: str) -> list[dict]:
    """[{date, family, cost}] by send day, from analytics.campaign_daily
    (copied from the campaign DB by app/workers/campaigns_import.py). Empty
    when the import has not run — exactly like the portal when its campaign
    DB is unreachable."""
    try:
        return run_query("""
            SELECT send_day AS date, family, SUM(COALESCE(cost, 0))::float AS cost
            FROM analytics.campaign_daily
            WHERE send_day BETWEEN %(d0)s::date AND %(d1)s::date
            GROUP BY 1, 2""", {"d0": d0, "d1": d1})
    except Exception:  # noqa: BLE001 — missing table = no campaign data
        return []


def campaign_import_ok() -> bool:
    """01-Dec-2026 (validation F4): True once the campaigns import has succeeded at least once.
    Without it WhatsApp cost reads as 0 and contribution is overstated, so pages must say so."""
    try:
        r = run_query("SELECT last_success_at FROM analytics.rollup_watermarks WHERE source = 'campaigns'")
        return bool(r) and r[0]["last_success_at"] is not None
    except Exception:  # noqa: BLE001
        return False


def campaign_cost_total(d0: str, d1: str) -> float:
    return float(sum(r_["cost"] or 0 for r_ in campaign_cost_rows(d0, d1)))


def campaign_cost_by_family(d0: str, d1: str) -> dict[str, float]:
    out: dict[str, float] = {}
    for r_ in campaign_cost_rows(d0, d1):
        out[r_["family"]] = out.get(r_["family"], 0.0) + float(r_["cost"] or 0)
    return out


LENDER_METRICS = [("signups", "Journeys started", "int"), ("af_paid", "AF paid", "int"), ("af_amount", "AF ₹", "inr"),
                  ("disbursed", "Loans disbursed", "int"), ("principal", "Disbursed amount ₹", "inr"),
                  ("avg_ticket", "ATS ₹", "inr"), ("ats_new", "ATS fresh ₹", "inr"),
                  ("ats_repeat", "ATS repeat ₹", "inr"),
                  ("af_to_disb_period", "AF paid → disbursed %", "pct"),
                  ("qm_commission", "QM commission ₹", "inr")]


def canonical_lender_expr(col: str = "lender") -> tuple[str, dict]:
    """(SQL expression, params) folding a lender's spellings onto one name.

    15-Dec-2026. Grouping must happen on the canonical name IN SQL, not by
    merging finished rows afterwards: grouped() runs finish_agg per group, so
    its dicts already hold derived rates (avg_ticket, af_to_disb %), and
    adding those together would be wrong. Aggregating once over both
    spellings keeps every derived measure correct.

    Returns (col, {}) unchanged when no lender has a second spelling, so the
    SQL and its plan are untouched in the normal case."""
    from app.services import _intel_rules as R   # local: avoids a cycle
    whens, params = [], {}
    for i, (canon, spellings) in enumerate(R.LENDER_NAME_VARIANTS.items()):
        if len(spellings) < 2:
            continue
        params[f"_lv{i}"] = list(spellings)
        params[f"_lc{i}"] = canon
        whens.append(f"WHEN {col} = ANY(%(_lv{i})s) THEN %(_lc{i})s")
    if not whens:
        return col, {}
    return "CASE " + " ".join(whens) + f" ELSE {col} END", params


def lender_split(f: dict, rules: dict, title: str | None = None, metrics=None, basis: str | None = None,
                 d0: str | None = None, d1: str | None = None, note: str = "") -> dict:
    """lender_split (metrics.py:213): one row per metric, one column per lender
    + Overall. Ignores the lender slicer; Overall includes journeys with no
    lender assigned yet."""
    key_expr, key_params = canonical_lender_expr("lender")
    groups = dict(grouped(f, rules, key_expr, d0=d0, d1=d1, basis=basis, lender_filter=False,
                          extra_params=key_params))
    overall = agg(f, rules, d0=d0, d1=d1, basis=basis, lender_filter=False)
    # Columns = every lender of the channel-sliced data, any date (portal
    # metrics.py:218), so a lender with nothing in range shows zeros.
    b = Binder(dict(key_params))
    # Sorted in Python (portal: sorted(unique)); SQL ORDER BY follows the DB collation.
    col_expr, _ = canonical_lender_expr("f.lender")
    lenders = sorted(x["lender"] for x in run_query(
        f"SELECT DISTINCT {col_expr} AS lender FROM {FACTS} f WHERE f.lender IS NOT NULL AND "
        f"{filters_sql(f, b, 'f', lender=False)}", b.params))
    zero = finish_agg({}, d0 or f["d0"], d1 or f["d1"])
    named = {lender_name(L): groups.get(L, zero) for L in lenders}
    named["Overall"] = overall
    rows = [{"metric": lab, "fmt": fmt, **{k: v.get(key) for k, v in named.items()}}
            for key, lab, fmt in (metrics or LENDER_METRICS)]
    return table(title or "By lender — " + " | ".join(named),
                 [col("metric", "Metric", "text")] + [col(k, k, "auto") for k in named], rows,
                 note=note or "Overall includes journeys with no lender assigned yet (they appear only in "
                              "Overall). The lender slicer does not apply to this table.")


def lender_list() -> list[str]:
    expr, params = canonical_lender_expr("lender")
    rows = run_query(f"SELECT DISTINCT {expr} AS lender FROM {FACTS} WHERE lender IS NOT NULL",
                     params or None)
    return sorted(r_["lender"] for r_ in rows)
