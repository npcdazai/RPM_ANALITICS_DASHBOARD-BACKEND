"""Rejections — Python logic. See docs/architecture/three-layer-refactor.md §5.

Builds the pre-sanitized date clause here (POR §5: date-string
interpolation lives on the service side of the SQL boundary; the repo
only accepts the already-built clause fragment). Router remains
responsible for calling `clean_date_range` before passing values in.

`summary()` calls `kpis()` service-to-service.
"""
from app.repositories import rejections as repo
from app.utils.serializers import serialize_rows as _serialize


def _date_clause(date_from, date_to, col: str = "created_at") -> str:
    """AND-clause fragment. date_from/date_to must already be YYYY-MM-DD."""
    if date_from and date_to:
        return (f"AND {col} >= '{date_from}'::date "
                f"AND {col} < '{date_to}'::date + INTERVAL '1 day'")
    return ""


def kpis(date_from, date_to) -> dict:
    d = _date_clause(date_from, date_to)
    row = repo.fetch_kpi_row(d)
    total = row["total"] or 0
    rejected = row["rejected"] or 0

    top = repo.fetch_reasons(d, limit=1)
    top_reason = top[0]["reason"] if top else "—"

    return {
        "total_workflows": total,
        "total_rejected": rejected,
        "rejection_rate": round(rejected / total * 100, 1) if total else 0,
        "distinct_reasons": row["distinct_reasons"] or 0,
        "distinct_entities": row["distinct_entities"] or 0,
        "top_reason": top_reason,
    }


def reasons(date_from, date_to) -> list[dict]:
    d = _date_clause(date_from, date_to)
    return _serialize(repo.fetch_reasons(d))


def by_entity(date_from, date_to) -> list[dict]:
    d = _date_clause(date_from, date_to)
    return _serialize(repo.fetch_by_entity(d))


SCORE_TYPES = ["Low bureau score (below lender cut-off)", "Bureau score missing / invalid",
               "No bureau record (NTC / new to credit)", "Bureau reject"]


def score_rejections(d: str, total_rejected: int) -> dict:
    """01-Dec-2026: 'Rejected due to score' block - one row per score reason, lender columns, total."""
    rows = repo.fetch_score_rejections(d)
    lenders = sorted({r["lender"] for r in rows}, key=lambda x: (x == "Unspecified", x))
    out = []
    for t in SCORE_TYPES:
        g = [r for r in rows if r["type"] == t]
        if not g:
            continue
        n = sum(r["cnt"] for r in g)
        out.append({"type": t, "cnt": n,
                    "pct": round(n / total_rejected * 100, 2) if total_rejected else 0,
                    **{L: sum(r["cnt"] for r in g if r["lender"] == L) for L in lenders}})
    total = sum(r["cnt"] for r in out)
    return {"total": total, "pct": round(total / total_rejected * 100, 2) if total_rejected else 0,
            "lenders": lenders, "rows": out}


def summary(date_from, date_to) -> dict:
    """Backs /summary. Calls kpis() service-to-service."""
    d = _date_clause(date_from, date_to)
    k = kpis(date_from, date_to)

    reasons_rows = repo.fetch_reasons(d)
    by_entity_rows = repo.fetch_by_entity(d)
    by_stage_rows = repo.fetch_by_stage(d)

    monthly_rows = repo.fetch_monthly(d, date_from, date_to) if (date_from and date_to) \
        else repo.fetch_monthly(d)
    monthly = [
        {
            "month": r["month"],
            "total": r["total"],
            "rejected": r["rejected"],
            "rejection_rate": round(r["rejected"] / r["total"] * 100, 1) if r["total"] else 0,
        }
        for r in monthly_rows
    ]

    return {
        **k,
        "score_rejections": score_rejections(d, k["total_rejected"]),
        "reasons": _serialize(reasons_rows),
        "by_entity": _serialize(by_entity_rows),
        "by_stage": _serialize(by_stage_rows),
        "monthly": monthly,
    }
