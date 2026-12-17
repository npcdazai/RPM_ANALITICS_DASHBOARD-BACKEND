"""Repeat-customer funnel: who comes back after repaying, and how far they get.

Anchored on a customer's FIRST repayment, so the question is "of everyone who
has ever repaid, how many borrowed again" -- the lifetime repeat rate. The
alternative, anchoring on the most recent repayment, flatters or punishes the
number depending on how many people repaid last week and have not had time to
return yet.

Stages are cumulative, like every other funnel here: each counts the customers
who reached it or went further, so the sequence can only descend.
"""
from __future__ import annotations

from app.core.rpm_db import rpm_one, rpm_query
from app.services.rpm_analytics import DISBURSED_STATES, _pct

# Customers are matched on customer_id and the later application on
# application_date, so a loan already in flight when the first one closed is
# not mistaken for coming back.
_BASE = """
    WITH repaid AS (
        SELECT customer_id, MIN(closed_at) AS first_closed
        FROM rapidmoney_loans_table
        WHERE status = 'closed' AND closed_at IS NOT NULL
          AND closed_at >= %(d0)s::date AND closed_at < (%(d1)s::date + 1)
        GROUP BY 1
    ),
    per_customer AS (
        SELECT r.customer_id,
               COUNT(l.loan_id)                       AS later_loans,
               BOOL_OR(l.status <> 'rejected')        AS approved_again,
               BOOL_OR(l.status = ANY(%(disb)s))      AS disbursed_again,
               MIN(l.application_date)                AS next_app,
               MIN(r.first_closed)                    AS first_closed
        FROM repaid r
        LEFT JOIN rapidmoney_loans_table l
               ON l.customer_id = r.customer_id
              AND l.application_date > r.first_closed::date
        GROUP BY 1
    )
"""


def _params(d0, d1) -> dict:
    return {"d0": d0, "d1": d1, "disb": list(DISBURSED_STATES)}


def repeat_funnel(d0=None, d1=None) -> dict:
    r = rpm_one(f"""
        {_BASE}
        SELECT COUNT(*)                                        AS repaid,
               COUNT(*) FILTER (WHERE later_loans > 0)         AS applied_again,
               COUNT(*) FILTER (WHERE approved_again)          AS approved_again,
               COUNT(*) FILTER (WHERE disbursed_again)         AS disbursed_again,
               ROUND(PERCENTILE_CONT(0.5) WITHIN GROUP (
                 ORDER BY (next_app::date - first_closed::date))::numeric, 1) AS median_days
        FROM per_customer
    """, _params(d0, d1))

    repaid = int(r.get("repaid") or 0)
    applied = int(r.get("applied_again") or 0)
    approved = int(r.get("approved_again") or 0)
    disbursed = int(r.get("disbursed_again") or 0)

    stages = [
        ("Repaid", repaid, "closed a loan in this window"),
        ("Applied again", applied, "took out a new application afterwards"),
        ("Approved again", approved, "that application was not rejected"),
        ("Disbursed again", disbursed, "drew money a second time"),
    ]
    out, prev = [], None
    for label, n, note in stages:
        out.append({
            "stage": label, "customers": n, "note": note,
            "pct_of_repaid": _pct(n, repaid),
            "drop_from_previous": (prev - n) if prev is not None else None,
            "drop_pct": _pct(prev - n, prev) if prev else None,
        })
        prev = n

    return {
        "stages": out,
        "repaid": repaid,
        "applied_again": applied,
        "disbursed_again": disbursed,
        "repeat_rate_pct": _pct(applied, repaid),
        "redisbursal_rate_pct": _pct(disbursed, repaid),
        # Median is 1 day on current data, and that is not a glitch: most of
        # the book repays on payday and borrows again the same week.
        "median_days_to_return": float(r["median_days"]) if r.get("median_days") is not None else None,
    }


def repeat_return_gap(d0=None, d1=None) -> list[dict]:
    """How soon they come back. Bands, because the median alone hides that
    most returns are immediate rather than merely quick."""
    rows = rpm_query(f"""
        {_BASE}
        SELECT CASE WHEN next_app::date - first_closed::date <= 1 THEN '0-1 day'
                    WHEN next_app::date - first_closed::date <= 7 THEN '2-7 days'
                    WHEN next_app::date - first_closed::date <= 30 THEN '8-30 days'
                    WHEN next_app::date - first_closed::date <= 90 THEN '31-90 days'
                    ELSE '90+ days' END                 AS band,
               COUNT(*)                                 AS customers
        FROM per_customer WHERE later_loans > 0
        GROUP BY 1
    """, _params(d0, d1))

    order = ["0-1 day", "2-7 days", "8-30 days", "31-90 days", "90+ days"]
    by = {r["band"]: int(r["customers"] or 0) for r in rows}
    total = sum(by.values())
    return [{"band": b, "customers": by.get(b, 0), "pct": _pct(by.get(b, 0), total)}
            for b in order]
