"""run_import's default 'today' must resolve (it once referenced now_ist without importing it)."""
from datetime import datetime

from app.utils import dates
from app.workers import campaigns_import as ci


def test_worker_uses_the_ist_helper():
    assert ci.now_ist is dates.now_ist
    assert isinstance(ci.now_ist(), datetime)
