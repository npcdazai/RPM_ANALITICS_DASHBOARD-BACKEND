"""Request-input validators.

Several analytics endpoints string-interpolate date filters into SQL for
readability. To keep that safe, every request-supplied date must be validated
here first: a value that is not a real ISO date (YYYY-MM-DD) is rejected with a
400 before it can reach a query, so nothing but a canonical date string is ever
interpolated.
"""

import datetime

from fastapi import HTTPException


def clean_date(value, field: str = "date") -> str | None:
    """Return a canonical YYYY-MM-DD string, or None for an empty value.

    Raises HTTPException(400) for anything that is not a valid ISO date, which
    is what blocks SQL injection through interpolated date filters.
    """
    if value is None or value == "":
        return None
    try:
        return datetime.date.fromisoformat(str(value)).isoformat()
    except (ValueError, TypeError):
        raise HTTPException(400, f"Invalid {field}; expected YYYY-MM-DD")


def clean_date_range(date_from, date_to) -> tuple[str | None, str | None]:
    """Validate an optional (date_from, date_to) pair.

    Each value is validated independently via clean_date, so a bad date is
    rejected even when only one side is supplied. Returns canonical strings
    (either may be None). Raises HTTPException(400) if from is after to.
    """
    d_from = clean_date(date_from, "date_from")
    d_to = clean_date(date_to, "date_to")
    if d_from and d_to and d_from > d_to:
        raise HTTPException(400, "date_from must not be after date_to")
    return d_from, d_to
