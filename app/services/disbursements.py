"""Disbursements — Python logic. See docs/architecture/three-layer-refactor.md §5.

`summary()` calls `kpis()` service-to-service (original fetch called the
route function `disbursement_kpis()` — POR §5 trap 2).

Two slightly different ticket-bucket shapes exist: /ticket-buckets returns
`cnt`, /summary embeds `count`. Repo keeps both aliases as separate SQL
constants to preserve response shapes.

Monthly derivation (deductions, avg_ticket) runs on a FRESH _serialize list
inside summary(); /monthly serves a separate repo call so no sharing.
"""
import datetime

from app.repositories import disbursements as repo
from app.services import _intel_rules as R
from app.utils.dates import parse_range
from app.utils.serializers import serialize_rows as _serialize


_BUCKET_ORDER_SUMMARY = ['<3K', '3-5K', '5-10K', '10-15K', '15-20K', '20-50K', '50K+']
_BUCKET_ORDER_API = ['<3K', '3-5K', '5-10K', '10-15K', '15-20K', '20-50K', '50K+']


def kpis(lender: str | None = None) -> dict:
    """Backs /kpis; also called by summary().

    15-Dec-2026: `lender` (exact lending_loans.lender_name) narrows every
    figure. Ready-for-disbursement is already per lender, so it is filtered
    on the rows rather than in its (much larger) query."""
    monthly_agg = repo.fetch_kpi_monthly_agg(lender)
    pending = repo.fetch_kpi_pending(lender)
    ready_rows = repo.fetch_kpi_ready_by_lender()
    pending_approval = repo.fetch_kpi_pending_approval(lender)

    ready_by_lender = [
        {"lender_name": r["lender_name"], "cnt": r["cnt"], "amt": float(r["amt"])}
        for r in ready_rows
        if not lender or R.canonical_lender(r["lender_name"]) == R.canonical_lender(lender)
    ]
    ready_total_cnt = sum(r["cnt"] for r in ready_by_lender)
    ready_total_amt = sum(r["amt"] for r in ready_by_lender)

    signups = repo.fetch_signups_total()

    total_disb = monthly_agg["cnt"]
    total_gross = float(monthly_agg["gross"])
    total_net = float(monthly_agg["net"])
    avg_ticket = total_gross / total_disb if total_disb > 0 else 0

    return {
        "signups": signups,
        # Disbursals per sign-up. Both all-time. The numerator counts loans and
        # the denominator people, so it reads "disbursals per sign-up", not
        # "share of people who got one" -- a customer can take more than one.
        # It is also platform-wide on the denominator: sign-ups carry no lender.
        "signup_to_disb_pct": _pct(total_disb, signups) if signups else None,
        "total_disb": total_disb,
        "total_gross": total_gross,
        "total_net": total_net,
        "avg_ticket": round(avg_ticket),
        "pending_cnt": pending["cnt"],
        "pending_amt": float(pending["total"]),
        "ready_cnt": ready_total_cnt,
        "ready_amt": ready_total_amt,
        "ready_by_lender": ready_by_lender,
        "pending_approval_cnt": pending_approval["cnt"],
        "pending_approval_amt": float(pending_approval["total"]),
    }


def monthly(lender: str | None = None) -> list[dict]:
    return _serialize(repo.fetch_monthly(lender))


def daily(lender: str | None = None) -> list[dict]:
    return _serialize(repo.fetch_daily(lender))


def status_breakdown() -> list[dict]:
    return _serialize(repo.fetch_status())


def ticket_amounts(lender: str | None = None) -> list[dict]:
    return _serialize(repo.fetch_ticket_amounts(lender))


def ticket_buckets(lender: str | None = None) -> list[dict]:
    """Ordered 7-bucket list, zeros filled, `cnt` alias (as /ticket-buckets)."""
    rows = repo.fetch_ticket_buckets(lender)
    lookup = {r["bucket"]: r["cnt"] for r in rows}
    return [{"bucket": b, "cnt": lookup.get(b, 0)} for b in _BUCKET_ORDER_API]


def hourly(lender: str | None = None) -> list[dict]:
    rows = repo.fetch_hourly(lender)
    return [
        {
            "hour": int(r["hour"]),
            "today": r["today"],
            "yesterday": r["yesterday"],
            "today_amt": float(r["today_amt"]),
            "yesterday_amt": float(r["yesterday_amt"]),
        }
        for r in rows
    ]


def _in_range(day, d0, d1) -> bool:
    day = day if isinstance(day, datetime.date) else datetime.date.fromisoformat(str(day)[:10])
    return (d0 is None or day >= d0) and day <= d1


def _label_lenders(rows: list[dict]) -> list[dict]:
    """Add `label` where the raw lender_name does not say which product it is.

    The dropdown keeps filtering on `lender_name` -- the value the API matches
    -- and only shows `label`, so naming a product cannot break the filter.
    """
    out = []
    for r in rows:
        name = r.get("lender_name")
        out.append({**r, "label": R.with_product(name, name) if name else name})
    return out


def _merge_lender_spellings(rows: list[dict]) -> list[dict]:
    """Fold a lender's spellings into one row (15-Dec-2026).

    fetch_lender_rollup groups by the raw lender_name, so a lender that
    reaches the warehouse under two legal forms arrives as two rows -- two
    entries in the dropdown, each holding part of the lender's numbers.
    Numeric columns are summed under the canonical name; order is kept so
    the largest lender stays first."""
    out: dict[str, dict] = {}
    for r in rows:
        name = R.canonical_lender(r.get("lender_name")) or r.get("lender_name")
        cur = out.get(name)
        if cur is None:
            out[name] = {**r, "lender_name": name}
            continue
        for k, v in r.items():
            if k == "lender_name":
                continue
            if isinstance(v, (int, float)) and isinstance(cur.get(k), (int, float)):
                cur[k] = cur[k] + v
    return list(out.values())


def summary(date_from: str | None = None, date_to: str | None = None,
            lender: str | None = None) -> dict:
    """11-Dec-2026: optional IST range [date_from, date_to]. With a range the
    headline totals (count, gross, net, ATS) and daily rows cover it; lender
    buckets end on date_to plus a `range_*` bucket. Pending / ready /
    pending-approval stay point-in-time (now). Without a range: all history.

    15-Dec-2026: optional `lender` narrows every figure above. `lenders` is
    deliberately NOT filtered -- it populates the lender dropdown, so
    filtering it would leave the control with a single option and no way
    back to All Partners."""
    d0, d1 = parse_range(date_from, date_to)
    lender = (lender or "").strip() or None

    k = kpis(lender)

    # Fresh _serialize list for in-place derivation; /monthly fetches its own.
    monthly_rows = _serialize(repo.fetch_monthly(lender))
    for row in monthly_rows:
        row["deductions"] = (row.get("gross") or 0) - (row.get("net") or 0)
        row["avg_ticket"] = round(row["gross"] / row["cnt"]) if row["cnt"] > 0 else 0

    daily_rows = [r for r in repo.fetch_daily(lender) if _in_range(r["day"], d0, d1)]
    if d0 is not None:
        ra = repo.fetch_range_agg(d0, d1, lender)
        n, gross = int(ra["cnt"]), float(ra["gross"])
        k = {**k, "total_disb": n, "total_gross": gross, "total_net": float(ra["net"]),
             "avg_ticket": round(gross / n) if n else 0}
    status_rows = repo.fetch_status()

    bucket_rows = repo.fetch_ticket_buckets_count_alias(lender)
    lookup = {r["bucket"]: int(r["count"]) for r in bucket_rows}
    ticket_buckets_summary = [
        {"bucket": b, "count": lookup.get(b, 0)} for b in _BUCKET_ORDER_SUMMARY
    ]

    lender_rows = _label_lenders(_merge_lender_spellings(repo.fetch_lender_rollup(d0=d0, d1=d1)))

    return {
        "signups": k["signups"],
        "signup_to_disbursed_pct": k["signup_to_disb_pct"],
        "total_disbursed": k["total_disb"],
        "total_gross": k["total_gross"],
        "total_net": k["total_net"],
        "avg_ticket": k["avg_ticket"],
        "pending_cnt": k["pending_cnt"],
        "pending_amount": k["pending_amt"],
        "ready_cnt": k["ready_cnt"],
        "ready_amount": k["ready_amt"],
        "ready_by_lender": k["ready_by_lender"],
        "pending_approval_cnt": k["pending_approval_cnt"],
        "pending_approval_amount": k["pending_approval_amt"],
        "range": {"from": d0.isoformat() if d0 else None, "to": d1.isoformat()},
        "lender": lender,
        "monthly": monthly_rows,
        "daily": _serialize(daily_rows),
        "status_distribution": _serialize(status_rows),
        "ticket_buckets": ticket_buckets_summary,
        "lenders": _serialize(lender_rows),
    }


def _pct(n, d):
    return None if not d else round(100.0 * float(n or 0) / float(d), 2)


def status_breakdown_range(date_from: str | None = None, date_to: str | None = None,
                           lender: str | None = None) -> dict:
    """Status breakdown for an IST range, with application AND customer counts.

    15-Dec-2026. /status (unfiltered, all history, rows only) is unchanged and
    still served; this is the filtered view.

    Date basis: `disbursed_at`, the same basis /summary's range totals use, so
    `reconciliation.counted` equals /summary's range `total_disbursed` exactly.

    Rows with no `disbursed_at` cannot be placed on a day -- today that is
    every `pending` row -- so they are reported separately as `backlog`
    (point-in-time, NOT range-filtered), the convention /summary already uses
    for pending / ready / pending-approval. Mixing them into the range would
    silently inflate any range a caller picked.

    `lender` (optional) matches lending_loans.lender_name exactly, as the
    names arrive in /summary's `lenders` list. Unset = every lender.

    `customers` is a DISTINCT count per status and is NOT summed across
    statuses: the totals carry their own distinct count from the same scan,
    because one customer can hold both a completed and a pending loan.
    """
    d0, d1 = parse_range(date_from, date_to)
    lender = (lender or "").strip() or None
    rows = _serialize(repo.fetch_status_range(d0, d1, lender))

    def _shape(r, denom_apps, denom_cust):
        return {"status": r["status"], "applications": int(r["applications"]),
                "customers": int(r["customers"]), "amount": float(r["amount"]),
                "net_amount": float(r["net_amount"]), "counted": int(r["counted"]),
                "counted_amount": float(r["counted_amount"]),
                "counted_net": float(r["counted_net"]),
                "pct_applications": _pct(r["applications"], denom_apps),
                "pct_customers": _pct(r["customers"], denom_cust)}

    out = {}
    for dated in (True, False):
        grp = [r for r in rows if bool(r["dated"]) is dated]
        sub = next((r for r in grp if int(r["is_subtotal"]) == 1), None)
        detail = [r for r in grp if int(r["is_subtotal"]) == 0]
        t_apps = int(sub["applications"]) if sub else 0
        t_cust = int(sub["customers"]) if sub else 0
        out[dated] = {
            "rows": [_shape(r, t_apps, t_cust) for r in detail],
            "total": {"applications": t_apps, "customers": t_cust,
                      "amount": float(sub["amount"]) if sub else 0.0,
                      "net_amount": float(sub["net_amount"]) if sub else 0.0,
                      "counted": int(sub["counted"]) if sub else 0,
                      "counted_amount": float(sub["counted_amount"]) if sub else 0.0,
                      "counted_net": float(sub["counted_net"]) if sub else 0.0},
        }

    in_range, backlog = out[True], out[False]
    return {
        "range": {"from": d0.isoformat() if d0 else None, "to": d1.isoformat()},
        "lender": lender,
        "basis": "disbursed_at (IST day). Rows without disbursed_at are reported "
                 "under `backlog` and are point-in-time, not range-filtered.",
        "rows": in_range["rows"],
        "total": in_range["total"],
        "backlog": {"rows": backlog["rows"], "total": backlog["total"],
                    "note": "No disbursed_at, so not placeable on a day; counts are as of now."},
        "reconciliation": {
            "counted": in_range["total"]["counted"],
            "counted_amount": in_range["total"]["counted_amount"],
            "counted_net": in_range["total"]["counted_net"],
            "note": "`counted` applies the one disbursal rule (completed row AND loan "
                    "active/closed/overdue) and equals /disbursements/summary's "
                    "range total_disbursed for the same dates.",
        },
    }
