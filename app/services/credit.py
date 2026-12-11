"""Credit — Python logic. See docs/architecture/three-layer-refactor.md §5.

`summary()` calls every sibling service function instead of the route
functions it used to (POR §5 trap 2). The in-place rename
`median -> median_score` on the bureau-scores list is applied to a FRESH
list built by `bureau_scores()`, so /bureau-scores never leaks the rename.

d0/d1 (N12, 11-Dec-2026): optional inclusive IST days on the bureau pull
(fetched_at); None = all history (the original behaviour).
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


def kpis(d0=None, d1=None) -> dict:
    """Backs /kpis; also called by summary()."""
    stats = repo.fetch_stats(d0, d1)
    bureau_total = repo.fetch_bureau_total(d0, d1)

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


def scores(d0=None, d1=None) -> list[dict]:
    return _serialize(repo.fetch_scores(d0, d1))


def bureau_distribution(d0=None, d1=None) -> list[dict]:
    return _serialize(repo.fetch_bureau_distribution(d0, d1))


def verification_status(d0=None, d1=None) -> list[dict]:
    return _serialize(repo.fetch_verification_status(d0, d1))


def score_buckets(d0=None, d1=None) -> list[dict]:
    """Ordered score-bucket list; missing buckets filled with 0."""
    rows = repo.fetch_score_buckets(d0, d1)
    lookup = {r["bucket"]: r["cnt"] for r in rows}
    return [{"bucket": b, "cnt": lookup.get(b, 0)} for b in _BUCKET_ORDER]


def monthly_trend(d0=None, d1=None) -> list[dict]:
    return _serialize(repo.fetch_monthly_trend(d0, d1))


def monthly_quality(d0=None, d1=None) -> list[dict]:
    return _serialize(repo.fetch_monthly_quality(d0, d1))


def bureau_scores(d0=None, d1=None) -> list[dict]:
    return _serialize(repo.fetch_bureau_scores(d0, d1))


def summary(d0=None, d1=None) -> dict:
    """Backs /summary. Calls sibling services, never router functions."""
    k = kpis(d0, d1)

    hist_rows = repo.fetch_score_histogram(d0, d1)
    hist_lookup = {r["range"]: int(r["count"]) for r in hist_rows}
    score_histogram = [{"range": b, "count": hist_lookup.get(b, 0)} for b in _HIST_ORDER]

    buckets = score_buckets(d0, d1)
    bureau = bureau_distribution(d0, d1)
    verif = verification_status(d0, d1)

    # Fresh copy — the in-place rename below must not leak into /bureau-scores.
    bureau_sc = bureau_scores(d0, d1)
    for row in bureau_sc:
        if "median" in row:
            row["median_score"] = row.pop("median")

    trend = monthly_trend(d0, d1)
    quality = monthly_quality(d0, d1)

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
