"""BRE — Python logic. See docs/architecture/three-layer-refactor.md §5.

`summary()` calls every sibling service function instead of the route
functions it used to (POR §5 trap 2). The in-place `approval_rate`
mutation on the monthly trend is applied to a FRESH _serialize list, so
/monthly-trend never leaks the derived key.

d0/d1 (N12, 11-Dec-2026): optional inclusive IST days on the BRE evaluation
date; None = all history (the original behaviour).
"""
from app.repositories import bre as repo
from app.utils.serializers import serialize_rows as _serialize


_LIMIT_ORDER = ['<5K', '5-10K', '10-20K', '20-50K', '50-100K', '100K+']
_PT_ORDER = ['<100ms', '100-500ms', '500ms-1s', '1-5s', '5-10s', '10s+']


def kpis(d0=None, d1=None) -> dict:
    """Backs /kpis; also called by summary()."""
    r = repo.fetch_kpis_row(d0, d1)
    total = r["total"] or 0
    approved = r["approved"] or 0
    approval_rate = (approved / total * 100) if total > 0 else 0
    return {
        "total": total,
        "approved": approved,
        "rejected": r["rejected"] or 0,
        "manual_review": int(r["manual_review"] or 0),
        "approval_rate": round(approval_rate, 1),
        "avg_processing": round(float(r["avg_processing"] or 0)),
        "avg_limit": round(float(r["avg_limit"] or 0)),
        "avg_red_flags": round(float(r["avg_red_flags"] or 0), 2),
    }


def decision_status(d0=None, d1=None) -> list[dict]:
    return _serialize(repo.fetch_decision_status(d0, d1))


def rejection_reasons(d0=None, d1=None) -> list[dict]:
    return _serialize(repo.fetch_rejection_reasons(d0, d1))


def limit_distribution(d0=None, d1=None) -> list[dict]:
    """Raw assigned_limit values (histogram)."""
    return _serialize(repo.fetch_limit_raw(d0, d1))


def processing_time_distribution(d0=None, d1=None) -> list[dict]:
    """Raw processing_time_ms values (histogram)."""
    return _serialize(repo.fetch_processing_time_raw(d0, d1))


def rules_summary(d0=None, d1=None) -> list[dict]:
    return _serialize(repo.fetch_rules_summary(d0, d1))


def red_flags_distribution(d0=None, d1=None) -> list[dict]:
    return _serialize(repo.fetch_red_flags_distribution(d0, d1))


def product_distribution(d0=None, d1=None) -> list[dict]:
    return _serialize(repo.fetch_product_distribution(d0, d1))


def lender_distribution(d0=None, d1=None) -> list[dict]:
    return _serialize(repo.fetch_lender_distribution(d0, d1))


def monthly_trend(d0=None, d1=None) -> list[dict]:
    """Clean monthly trend — no derived keys."""
    return _serialize(repo.fetch_monthly_trend(d0, d1))


def processing_time_trend(d0=None, d1=None) -> list[dict]:
    """Uses the avg_processing_time alias (dedicated endpoint shape)."""
    return _serialize(repo.fetch_processing_time_trend(d0, d1))


def summary(d0=None, d1=None) -> dict:
    """Backs /summary. Calls sibling services, never router functions."""
    k = kpis(d0, d1)

    # Decision + reasons via sibling services.
    decision = decision_status(d0, d1)
    reasons = rejection_reasons(d0, d1)

    # Limit distribution — bucketed, ordered, zeros filled.
    limit_rows = repo.fetch_limit_buckets(d0, d1)
    limit_lookup = {r["bucket"]: int(r["count"]) for r in limit_rows}
    limit_dist = [{"bucket": b, "count": limit_lookup.get(b, 0)} for b in _LIMIT_ORDER]

    # Processing time distribution — bucketed, ordered, zeros filled.
    pt_rows = repo.fetch_processing_time_buckets(d0, d1)
    pt_lookup = {r["bucket"]: int(r["count"]) for r in pt_rows}
    pt_dist = [{"bucket": b, "count": pt_lookup.get(b, 0)} for b in _PT_ORDER]

    # Rules summary via sibling service.
    rules = rules_summary(d0, d1)

    # Red flags — reshape {red_flags_count, cnt} -> {flags, count}.
    red_flags_rows = red_flags_distribution(d0, d1)
    red_flags = [
        {
            "flags": f"{r['red_flags_count']} flags" if r['red_flags_count'] != 1 else "1 flag",
            "count": r["cnt"],
        }
        for r in red_flags_rows
    ]

    products = product_distribution(d0, d1)
    lenders = lender_distribution(d0, d1)

    # Monthly trend — fresh _serialize list, then add approval_rate in place.
    # Must NOT share with /monthly-trend output (which has no approval_rate).
    trend = _serialize(repo.fetch_monthly_trend(d0, d1))
    for row in trend:
        total = row["total"] or 1
        row["approval_rate"] = round(row["approved"] / total * 100, 1)

    # Processing time trend — uses the avg_time alias specific to /summary.
    pt_trend = _serialize(repo.fetch_processing_time_trend_summary(d0, d1))

    return {
        "total": k["total"],
        "approved": k["approved"],
        "approval_rate": k["approval_rate"],
        "avg_processing_ms": k["avg_processing"],
        "avg_limit": k["avg_limit"],
        "avg_rules_passed": repo.fetch_avg_rules_passed(d0, d1),
        "avg_rules_failed": repo.fetch_avg_rules_failed(d0, d1),
        "decision_distribution": decision,
        "rejection_reasons": reasons,
        "limit_distribution": limit_dist,
        "processing_time_distribution": pt_dist,
        "rules_by_decision": rules,
        "red_flags_distribution": red_flags,
        "product_distribution": products,
        "lender_distribution": lenders,
        "monthly_trend": trend,
        "processing_time_trend": pt_trend,
    }
