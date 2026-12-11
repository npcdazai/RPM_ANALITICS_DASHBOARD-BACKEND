"""IST calendar helpers (11-Dec-2026).

Every "today", "this month" and date-range default on the dashboard is an
India calendar day. The servers run in UTC, so `date.today()` /
`datetime.now()` are wrong between 00:00 and 05:30 IST (yesterday's date,
and on the 1st the previous month). Use these instead.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from fastapi import HTTPException

IST = timezone(timedelta(hours=5, minutes=30), "IST")   # no DST


def now_ist() -> datetime:
    """Naive wall-clock time in India."""
    return datetime.now(IST).replace(tzinfo=None)


def today_ist() -> date:
    return datetime.now(IST).date()


def parse_range(date_from: str | None, date_to: str | None, *, default_days: int | None = None
                ) -> tuple[date | None, date | None]:
    """(d0, d1) inclusive IST days from optional ISO strings.

    Missing end -> today (IST). Missing start -> `default_days` back from the
    end (None = open start, i.e. all history). 400 on a bad or reversed range.
    """
    try:
        d1 = date.fromisoformat(date_to) if date_to else today_ist()
        d0 = date.fromisoformat(date_from) if date_from else (
            d1 - timedelta(days=default_days - 1) if default_days else None)
    except ValueError:
        raise HTTPException(400, "date_from / date_to must be YYYY-MM-DD") from None
    if d0 is not None and d0 > d1:
        raise HTTPException(400, "date_from is after date_to")
    return d0, d1
