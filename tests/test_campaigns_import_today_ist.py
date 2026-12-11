"""run_import's default 'today' must resolve (it once referenced now_ist without importing it)."""
from app.workers import campaigns_import as ci


def test_now_ist_is_importable_from_worker():
    assert callable(ci.now_ist)
    assert ci.now_ist().tzinfo is not None
