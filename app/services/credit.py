"""Credit — Python logic. See docs/architecture/three-layer-refactor.md §5.

`summary()` calls every sibling service function instead of the route
functions it used to (POR §5 trap 2). The in-place rename
`median -> median_score` on the bureau-scores list is applied to a FRESH
list built by `bureau_scores()`, so /bureau-scores never leaks the rename.
"""
from app.repositories import credit as repo
from app.utils.serializers import serialize_rows as _serialize


_HIST_ORDER = [
    '0-300', '300-400', '400-500', '500-600',
    '600-700', '700-800', '800-900', '900+',
]
_BUCKET_ORDER = [
    '<300', '300-500', '500-650', '650-700',
    '700-750', '750-800', '800-900', '900+',
]


def kpis() -> dict:
    """Backs /kpis; also called by summary()."""
    stats = repo.fetch_stats()
    bureau_total = repo.fetch_bureau_total()

    total = stats["total"] or 0
    good = stats["good_count"] or 0
    good_pct = (good / total * 100) if total > 0 else 0

    return {
        "total_checks": bureau_total,
        "avg_score": round(float(stats["avg_score"] or 0)),
        "median_score": round(float(stats["median_score"] or 0)),
        "good_count": good,
        "good_pct": round(good_pct, 1),
    }


def scores() -> list[dict]:
    return _serialize(repo.fetch_scores())


def bureau_distribution() -> list[dict]:
    return _serialize(repo.fetch_bureau_distribution())


def verification_status() -> list[dict]:
    return _serialize(repo.fetch_verification_status())


def score_buckets() -> list[dict]:
    """Ordered score-bucket list; missing buckets filled with 0."""
    rows = repo.fetch_score_buckets()
    lookup = {r["bucket"]: r["cnt"] for r in rows}
    return [{"bucket": b, "cnt": lookup.get(b, 0)} for b in _BUCKET_ORDER]


def monthly_trend() -> list[dict]:
    return _serialize(repo.fetch_monthly_trend())


def monthly_quality() -> list[dict]:
    return _serialize(repo.fetch_monthly_quality())


def bureau_scores() -> list[dict]:
    return _serialize(repo.fetch_bureau_scores())


def summary() -> dict:
    """Backs /summary. Calls sibling services, never router functions."""
    k = kpis()

    hist_rows = repo.fetch_score_histogram()
    hist_lookup = {r["range"]: int(r["count"]) for r in hist_rows}
    score_histogram = [{"range": b, "count": hist_lookup.get(b, 0)} for b in _HIST_ORDER]

    buckets = score_buckets()
    bureau = bureau_distribution()
    verif = verification_status()

    # Fresh copy — the in-place rename below must not leak into /bureau-scores.
    bureau_sc = bureau_scores()
    for row in bureau_sc:
        if "median" in row:
            row["median_score"] = row.pop("median")

    trend = monthly_trend()
    quality = monthly_quality()

    return {
        **k,
        "score_histogram": score_histogram,
        "score_buckets": [{"bucket": b["bucket"], "count": b["cnt"]} for b in buckets],
        "bureau_distribution": bureau,
        "verification_status": verif,
        "bureau_scores": bureau_sc,
        "monthly_trend": trend,
        "monthly_quality": quality,
    }
