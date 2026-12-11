"""UTM — Python logic. See docs/architecture/three-layer-refactor.md §5.

Pure code motion — no caching, no traps.
"""
from app.repositories import utm as repo
from app.utils.serializers import serialize_rows as _serialize


def sources(d0=None, d1=None) -> list[dict]:
    return _serialize(repo.fetch_sources(d0, d1))


def mediums(d0=None, d1=None) -> list[dict]:
    return _serialize(repo.fetch_mediums(d0, d1))


def campaigns(d0=None, d1=None) -> list[dict]:
    return _serialize(repo.fetch_campaigns(d0, d1))


def monthly_source() -> list[dict]:
    return _serialize(repo.fetch_monthly_source())


def source_funnel(d0=None, d1=None) -> list[dict]:
    return _serialize(repo.fetch_source_funnel(d0, d1))
