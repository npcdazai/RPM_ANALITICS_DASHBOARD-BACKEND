"""Lead explorer — Mis_portal_manish/intel/metrics.py:1208-1248 (page_leads, leads_csv).

"What happened on an individual journey?"

Differences from the portal (deliberate, INTEL_PORT_PLAN.md page 22):
  * KEYSET pagination: rows ordered by (signup_at DESC, journey_id DESC); the
    next page starts after the cursor `after` = "<signup epoch µs>.<journey_id>"
    returned as `next_after`. The portal used OFFSET pages; `page` is still
    accepted, but only as the page number shown in the title (the client
    counts pages). Page size `limit` 20-100 (portal: fixed 20).
  * Search runs on the facts columns customer_id, application_id, channel,
    campaign_family, state, loan_number, current_step (case-insensitive
    contains, like the portal) and — because analytics stores no raw phone —
    on the phone only as an exact 10-digit match through the peppered phone
    hash. The portal also matched partial phone numbers.
  * Phone shown masked ("******1234") as in the portal, unless the caller has
    `dash.leads.pii` (f["pii"] = True), then in full. The phone is read from
    core_users for the returned rows only.
"""
from __future__ import annotations

import re


from app.core.database import run_query, stream_query
from app.services import _intel_rules as R
from app.services import _paging as PG
from app.services._sql import intel as I
from app.services._sql.journeys import phone_hash_expr

PAGE_COLS = ["customer_id", "application_id", "signup_at", "channel", "campaign_family", "lender", "current_step",
             "af_at", "af_amount", "partner_share", "submitted_at", "lender_decision", "disbursed_at",
             "principal_amount", "qm_commission", "state"]
CSV_COLS = ["journey_id", "customer_id", "application_id", "signup_at", "channel", "campaign_family", "lender",
            "current_step", "af_at", "af_amount", "partner_eligible", "share_rate", "partner_share", "submitted_at",
            "lender_decision", "lender_rejection_reason", "disbursed_at", "principal_amount", "processing_fee",
            "qm_commission", "due_at", "state", "employment_type"]
_SEARCH_COLS = ["customer_id", "application_id", "channel", "campaign_family", "state", "loan_number", "current_step"]


def _pepper() -> str:
    from app.workers.rollup import PHONE_PEPPER
    return PHONE_PEPPER


def _scope(f: dict, b: I.Binder, basis: str) -> str:
    """Rows of the period (metrics.py:1211-1213) + search, over alias `f`."""
    if basis == "cohort":
        where = I.in_range("f.signup_at")
    else:
        where = "(" + " OR ".join([I.in_range("f.signup_at"), I.in_range("f.af_at"), I.in_range("f.submitted_at"),
                                   f"({I.in_range('f.disbursed_at')} AND f.disbursed)"]) + ")"
    q = (f.get("q") or "").strip()
    if q:
        like = b("%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%")
        ors = [f"f.{c} ILIKE {like}" for c in _SEARCH_COLS]
        digits = re.sub(r"\D", "", q)
        if len(digits) >= 10:
            b.params["pepper"] = _pepper()
            ors.append(f"f.phone_hash = {phone_hash_expr(b(digits[-10:]))}")
        where += " AND (" + " OR ".join(ors) + ")"
    return where


def _mask(phone: str | None, pii: bool) -> str:
    ph = re.sub(r"\D", "", phone or "")[-10:]
    if not ph:
        return ""
    return ph if pii else "******" + ph[-4:]


def _phones(user_ids: list[str]) -> dict:
    if not user_ids:
        return {}
    rows = run_query("SELECT user_id, phone_number FROM core_users WHERE user_id = ANY(%(u)s::bpchar[])",
                     {"u": list(set(user_ids))})
    return {r["user_id"]: r["phone_number"] for r in rows}


# ── Journeys table on the shared paging contract (app/services/_paging.py) ──
TABLE_ID = "journeys"
TABLE_COLS = [I.col("customer_id", "Customer", "text"), I.col("application_id", "Application", "text"),
              I.col("phone", "Mobile", "text"), I.col("signup_at", "Signup", "text"),
              I.col("channel", "Channel", "text"), I.col("campaign_family", "Campaign family", "text"),
              I.col("lender", "Lender", "text"), I.col("current_step", "Stage", "text"),
              I.col("af_at", "AF paid", "text"), I.col("af_amount", "AF ₹", "inr"),
              I.col("partner_share", "Partner share ₹", "inr"), I.col("submitted_at", "Sent", "text"),
              I.col("lender_decision", "Decision", "text"), I.col("disbursed_at", "Disbursed", "text"),
              I.col("principal_amount", "Loan ₹", "inr"), I.col("qm_commission", "QM commission ₹", "inr"),
              I.col("state", "State", "text")]
# Search is the page's own `q` (customer, application, channel, family, state,
# loan number, stage, exact phone) — applied inside the base query, so the
# spec declares no extra search columns.
TABLE_SPEC = PG.TableSpec(
    sortable={c: f"x.{c}" for c in ("signup_at", "af_at", "submitted_at", "disbursed_at", "af_amount",
                                     "principal_amount", "partner_share", "qm_commission", "customer_id",
                                     "application_id", "channel", "campaign_family", "lender", "current_step",
                                     "lender_decision", "state")},
    default_sort="signup_at", default_dir="desc", tiebreak="x._id")   # keyset order: signup desc, journey desc


def table_page(f: dict, req: PG.PageReq) -> dict:
    rules = R.current()
    f = dict(f, q=req.q)
    b = I.Binder(I.base_params(f))
    cte = I.enriched_cte(f, rules, b, where=_scope(f, b, f["basis"]))
    sel = ", ".join(c if c != "disbursed_at" else "CASE WHEN disbursed THEN disbursed_at END AS disbursed_at"
                    for c in PAGE_COLS)
    base = f"SELECT {sel}, journey_id AS _id, user_id FROM _e"
    out = PG.paged_query(base, b.params, TABLE_SPEC, req, run=run_query, ctes=cte)
    phones = _phones([r["user_id"] for r in out["rows"]])
    rows = []
    for r in out["rows"]:
        o = {c: r[c] for c in PAGE_COLS}
        o["_id"] = (r["_id"] or "").strip()
        o["phone"] = _mask(phones.get(r["user_id"]), bool(f.get("pii")))
        rows.append(o)
    out["rows"] = I.clean(rows)
    return out


def matching_count(f: dict) -> int:
    """The "Matching journeys" KPI: an exact count of the journeys the table
    pages through (same filters and search). A reported metric, so it is
    counted once per page payload; paging requests themselves never count."""
    f = dict(f, q=(f.get("q") or "").strip())
    b = I.Binder(I.base_params(f))
    cte = I.enriched_cte(f, R.current(), b, where=_scope(f, b, f["basis"]))
    return int(run_query(f"WITH {cte} SELECT COUNT(*) AS n FROM _e", b.params)[0]["n"])


def page(f: dict) -> dict:
    if not f.get("after"):
        size = PG.snap_size(int(f.get("limit") or PG.DEFAULT_PAGE_SIZE))
        first = table_page(f, PG.PageReq(page=1, page_size=size, sort=TABLE_SPEC.default_sort,
                                          dir=TABLE_SPEC.default_dir, q=(f.get("q") or "").strip()))
        total = matching_count(f)
        return {"total": total, "page": 1, "next_after": None,
                "kpis": [I.kpi("Matching journeys", total)],
                "sections": [I.paged_table("Journeys", TABLE_COLS, first, TABLE_ID, TABLE_SPEC,
                                           search_param="q")]}
    # Legacy keyset request (`after=` cursor) — unchanged for existing callers.
    rules = R.current()
    limit = int(f.get("limit") or 20)
    pg = max(1, int(f.get("page") or 1))
    b = I.Binder(I.base_params(f))
    cte = I.enriched_cte(f, rules, b, where=_scope(f, b, f["basis"]))
    cursor = ""
    if f.get("after"):
        us, jid = f["after"].split(".", 1)
        cursor = (f"WHERE (FLOOR(EXTRACT(EPOCH FROM signup_at) * 1000000)::bigint, journey_id) "
                  f"< ({b(int(us))}::bigint, {b(jid)}::bpchar)")
    sel = ", ".join(c if c != "disbursed_at" else "CASE WHEN disbursed THEN disbursed_at END AS disbursed_at"
                    for c in PAGE_COLS)
    rows = run_query(f"""
        WITH {cte},
        _n AS (SELECT COUNT(*) AS total FROM _e)
        SELECT {sel}, journey_id, user_id, (SELECT total FROM _n) AS _total,
               FLOOR(EXTRACT(EPOCH FROM signup_at) * 1000000)::bigint AS _sig_us
        FROM _e {cursor}
        ORDER BY _sig_us DESC, journey_id DESC
        LIMIT {limit + 1}""", b.params)
    total = int(rows[0]["_total"]) if rows else int(run_query(
        f"WITH {cte} SELECT COUNT(*) AS n FROM _e", b.params)[0]["n"])
    more = len(rows) > limit
    rows = rows[:limit]
    phones = _phones([r["user_id"] for r in rows])
    out = []
    for r in rows:
        o = {c: r[c] for c in PAGE_COLS}
        o["phone"] = _mask(phones.get(r["user_id"]), bool(f.get("pii")))
        out.append(o)
    nxt = None
    if more and rows:
        last = rows[-1]
        nxt = f"{int(last['_sig_us'])}.{last['journey_id'].strip()}"
    pages = max(1, -(-total // limit))
    return {"total": total, "page": pg, "next_after": nxt,
            "kpis": [I.kpi("Matching journeys", total)],
            "sections": [I.table(f"Journeys (page {pg} of {pages})",
                                 [I.col("customer_id", "Customer", "text"), I.col("application_id", "Application", "text"),
                                  I.col("phone", "Mobile", "text"), I.col("signup_at", "Signup", "text"),
                                  I.col("channel", "Channel", "text"), I.col("campaign_family", "Campaign family", "text"),
                                  I.col("lender", "Lender", "text"), I.col("current_step", "Stage", "text"),
                                  I.col("af_at", "AF paid", "text"), I.col("af_amount", "AF ₹", "inr"),
                                  I.col("partner_share", "Partner share ₹", "inr"), I.col("submitted_at", "Sent", "text"),
                                  I.col("lender_decision", "Decision", "text"), I.col("disbursed_at", "Disbursed", "text"),
                                  I.col("principal_amount", "Loan ₹", "inr"), I.col("qm_commission", "QM commission ₹", "inr"),
                                  I.col("state", "State", "text")], out, pager=True)]}


def iter_csv_rows(f: dict):
    """Every journey of the period (signup cohort, like leads_csv) with the
    portal's CSV columns, newest first, streamed from a server-side cursor.
    Adds a `phone` column, masked unless f["pii"]. Search (`q`) applies."""
    rules = R.current()
    b = I.Binder(I.base_params(f))
    cte = I.enriched_cte(f, rules, b, where=_scope(f, b, "cohort"))
    sel = ", ".join("CASE WHEN e.disbursed THEN e.disbursed_at END AS disbursed_at" if c == "disbursed_at"
                    else f"e.{c}" for c in CSV_COLS)
    pii = bool(f.get("pii"))
    sql = (f"WITH {cte} SELECT {sel}, u.phone_number AS _phone FROM _e e "
           f"LEFT JOIN core_users u ON u.user_id = e.user_id ORDER BY e.signup_at DESC, e.journey_id DESC")
    for r in stream_query(sql, b.params):
        ph = r.pop("_phone", None)
        row = I.clean([r])[0]
        row["phone"] = _mask(ph, pii)
        yield row
