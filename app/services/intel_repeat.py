"""Repeated customer — Mis_portal_manish/intel/metrics.py:1396-1458 (page_repeat).

"Of the customers who repaid, how many took a loan again?"

Day-wise by repayment date (loan closed). The next loan / next application is
looked up on ALL journeys of the same user (any channel, any lender), as in
the portal.
"""
from app.core.database import run_query
from app.services import _paging as PG
from app.services._sql import intel as I


def _sel_sql(f: dict, b) -> str:
    return f"""
        _sel AS (
            SELECT f.journey_id, f.user_id, f.customer_id, f.loan_number, f.lender, f.disbursed_at,
                   f.closed_at, f.repay_amount
            FROM {I.FACTS} f
            WHERE {I.filters_sql(f, b)} AND f.disbursed AND f.loan_status = 'closed'
              AND f.closed_at IS NOT NULL AND {I.in_range('f.closed_at')}
        )"""


def _fetch(f: dict) -> list[dict]:
    b = I.Binder(I.base_params(f))
    return run_query(f"""
        WITH {_sel_sql(f, b)}
        SELECT s.*, nl.disbursed_at AS new_loan_at, nl.principal_amount AS new_amount, nl.lender AS new_lender,
               (nl.journey_id IS NOT NULL OR EXISTS (
                    SELECT 1 FROM {I.FACTS} a WHERE a.user_id = s.user_id AND a.signup_at > s.closed_at
               )) AS applied_again
        FROM _sel s
        LEFT JOIN LATERAL (
            SELECT a.journey_id, a.disbursed_at, a.principal_amount, a.lender
            FROM {I.FACTS} a
            WHERE a.user_id = s.user_id AND a.disbursed AND a.disbursed_at > s.closed_at
            ORDER BY a.disbursed_at LIMIT 1
        ) nl ON TRUE
        ORDER BY s.closed_at, s.journey_id""", b.params)


# ── "Repaid customers" record list (paged in the database) ──────────────────
# One row per customer: the customer's first repaid loan in the period (same
# rule as _dedup over the closed_at, journey_id order), newest repayment first.
# The portal capped this list at the latest 300; paging shows all of them.

DETAIL_ID = "repaid_customers"
DETAIL_COLS = [I.col("customer_id", "Customer", "text"), I.col("loan_number", "Loan", "text"),
               I.col("lender", "Lender", "text"), I.col("disbursed_at", "Disbursed", "text"),
               I.col("repaid_at", "Repaid", "text"), I.col("repaid_amount", "Repaid ₹", "inr"),
               I.col("repeated", "Repeated", "text"), I.col("new_loan_at", "New loan", "text"),
               I.col("new_amount", "New loan ₹", "inr"), I.col("new_lender", "New lender", "text"),
               I.col("days", "Days", "days")]
DETAIL_SPEC = PG.TableSpec(
    sortable={"repaid_at": "x.repaid_at", "disbursed_at": "x.disbursed_at", "repaid_amount": "x.repaid_amount",
              "new_loan_at": "x.new_loan_at", "new_amount": "x.new_amount", "days": "x.days",
              "customer_id": "x.customer_id", "loan_number": "x.loan_number", "lender": "x.lender",
              "repeated": "x.repeated", "new_lender": "x.new_lender"},
    default_sort="repaid_at", default_dir="desc",
    tiebreak="x._id ASC",          # Python: stable reverse sort of the ascending (closed_at, journey_id) list
    search=("x.customer_id", "x.loan_number", "x.lender", "x.new_lender"))


def detail_page(f: dict, req: PG.PageReq) -> dict:
    b = I.Binder(I.base_params(f))
    base = f"""
        WITH {_sel_sql(f, b)},
        _d AS (SELECT DISTINCT ON (s.user_id) s.* FROM _sel s ORDER BY s.user_id, s.closed_at, s.journey_id)
        SELECT d.journey_id AS _id, d.customer_id, d.loan_number, d.lender, d.disbursed_at,
               d.closed_at AS repaid_at, d.repay_amount::float8 AS repaid_amount,
               CASE WHEN nl.journey_id IS NOT NULL THEN 'Yes' ELSE 'No' END AS repeated,
               nl.disbursed_at AS new_loan_at, nl.principal_amount::float8 AS new_amount, nl.lender AS new_lender,
               EXTRACT(EPOCH FROM nl.disbursed_at - d.closed_at)::float8 / 86400 AS days
        FROM _d d
        LEFT JOIN LATERAL (
            SELECT a.journey_id, a.disbursed_at, a.principal_amount, a.lender
            FROM {I.FACTS} a
            WHERE a.user_id = d.user_id AND a.disbursed AND a.disbursed_at > d.closed_at
            ORDER BY a.disbursed_at LIMIT 1
        ) nl ON TRUE"""
    out = PG.paged_query(base, b.params, DETAIL_SPEC, req, run=run_query)
    out["rows"] = I.clean(out["rows"])
    return out


def _detail_first_page(cust: list[dict], req: PG.PageReq) -> dict:
    """Page 1 (default sort, no search) from the customers page() already holds —
    same rows and order as detail_page, without a second scan."""
    det = sorted(cust, key=lambda c: c["closed_at"], reverse=True)
    rows = [{"_id": c["journey_id"], "customer_id": c["customer_id"], "loan_number": c["loan_number"],
             "lender": c["lender"], "disbursed_at": c["disbursed_at"], "repaid_at": c["closed_at"],
             "repaid_amount": c["repay_amount"], "repeated": "Yes" if c["repeated"] else "No",
             "new_loan_at": c["new_loan_at"], "new_amount": c["new_amount"], "new_lender": c["new_lender"],
             "days": c["days_to_repeat"]} for c in det[req.offset:req.offset + req.limit]]
    return PG.envelope(I.clean(rows), len(det), req)


def _dedup(rows):
    seen, out = set(), []
    for x in rows:
        if x["user_id"] not in seen:
            seen.add(x["user_id"])
            out.append(x)
    return out


def _mean(vals):
    vals = [v for v in vals if v is not None]
    return sum(vals) / len(vals) if vals else None


def page(f: dict) -> dict:
    sel = _fetch(f)
    for x in sel:
        x["repeated"] = x["new_loan_at"] is not None
        x["days_to_repeat"] = ((x["new_loan_at"] - x["closed_at"]).total_seconds() / 86400
                               if x["repeated"] else None)
        x["repaid_day"] = x["closed_at"].date()
        x["repay_amount"] = float(x["repay_amount"]) if x["repay_amount"] is not None else None
        x["new_amount"] = float(x["new_amount"]) if x["new_amount"] is not None else None

    days: dict = {}
    for x in sel:
        days.setdefault(x["repaid_day"], []).append(x)
    rows = []
    for day in sorted(days):
        g = days[day]
        cust = _dedup(g)
        rep = [c for c in cust if c["repeated"]]
        app_n = sum(1 for c in cust if c["applied_again"])
        rows.append({"date": day.strftime("%a %d %b %Y"), "repaid": len(cust),
                     "applied_again": app_n, "applied_pct": I.r(app_n, len(cust)),
                     "repeated": len(rep), "repeat_pct": I.r(len(rep), len(cust)),
                     "repaid_amount": float(sum(v["repay_amount"] or 0 for v in g)),
                     "new_amount": float(sum(c["new_amount"] or 0 for c in rep)),
                     "avg_days": _mean([c["days_to_repeat"] for c in rep]) if rep else None})
    rows = rows[::-1]
    cust = _dedup(sel)
    rep = [c for c in cust if c["repeated"]]
    T = {"date": "Total", "repaid": len(cust), "repeated": len(rep),
         "applied_again": sum(1 for c in cust if c["applied_again"]),
         "repaid_amount": float(sum(v["repay_amount"] or 0 for v in sel)),
         "new_amount": float(sum(c["new_amount"] or 0 for c in rep))}
    T["repeat_pct"] = I.r(T["repeated"], T["repaid"])
    T["applied_pct"] = I.r(T["applied_again"], T["repaid"])
    T["avg_days"] = _mean([c["days_to_repeat"] for c in rep]) if rep else None

    by_l = []
    lenders = sorted({c["lender"] for c in cust if c["lender"] is not None})
    for Ln in lenders + ["Overall"]:
        g = cust if Ln == "Overall" else [c for c in cust if c["lender"] == Ln]
        n_rep = sum(1 for c in g if c["repeated"])
        same = sum(1 for c in g if c["repeated"] and (
            c["new_lender"] == (c["lender"] if Ln == "Overall" else Ln)))
        by_l.append({"name": Ln if Ln == "Overall" else I.lender_name(Ln), "repaid": len(g), "repeated": n_rep,
                     "repeat_pct": I.r(n_rep, len(g)), "same_lender": same})

    first = _detail_first_page(cust, PG.PageReq(sort=DETAIL_SPEC.default_sort, dir=DETAIL_SPEC.default_dir))
    rc = [I.col("date", "Date (repayment)", "text"), I.col("repaid", "Repaid"),
          I.col("applied_again", "Applied again"), I.col("applied_pct", "Applied again %", "pct"),
          I.col("repeated", "Repeated"), I.col("repeat_pct", "Repeat %", "pct"),
          I.col("repaid_amount", "Amount repaid ₹", "inr"), I.col("new_amount", "New loan ₹", "inr"),
          I.col("avg_days", "Avg days to new loan", "days")]
    return {
        "kpis": [
            I.kpi("Customers repaid", T["repaid"], note="loan closed (fully repaid) in the period"),
            I.kpi("Took a loan again", T["repeated"], note=f"{T['repeat_pct'] or 0:.1f}% of repaid customers"),
            I.kpi("Applied again", T["applied_again"], note="new application after repaying (incl. not yet disbursed)"),
            I.kpi("Avg days to new loan", T["avg_days"], "days"),
        ],
        "sections": [
            I.table("Day-wise: repaid vs repeated (date = repayment date)", rc, rows, total=I.clean([T])[0],
                    note="Repaid = distinct customers whose loan was closed (fully repaid) that day. Repeated = of "
                         "those, customers with a NEW loan disbursed after that repayment (any lender, up to now). "
                         "Recent days can still grow."),
            I.table("By lender of the repaid loan", [I.col("name", "Lender", "text"), I.col("repaid", "Repaid"),
                                                     I.col("repeated", "Repeated"), I.col("repeat_pct", "Repeat %", "pct"),
                                                     I.col("same_lender", "…with the same lender")], by_l),
            I.paged_table("Repaid customers", DETAIL_COLS, first, DETAIL_ID, DETAIL_SPEC,
                          note="One row per customer (first repaid loan in the period), newest repayment first. "
                               "All customers are listed — page or scroll."),
        ],
    }
