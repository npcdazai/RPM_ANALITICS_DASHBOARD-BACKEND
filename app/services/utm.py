"""UTM — Python logic. See docs/architecture/three-layer-refactor.md §5.

Pure code motion — no caching, no traps.
"""
from app.repositories import utm as repo
from app.utils.serializers import serialize_rows as _serialize


def sources() -> list[dict]:
    return _serialize(repo.fetch_sources())


def mediums() -> list[dict]:
    return _serialize(repo.fetch_mediums())


def campaigns() -> list[dict]:
    return _serialize(repo.fetch_campaigns())


def monthly_source() -> list[dict]:
    return _serialize(repo.fetch_monthly_source())


def source_funnel() -> list[dict]:
    return _serialize(repo.fetch_source_funnel())
