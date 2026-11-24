"""Request-input validators.

Several analytics endpoints string-interpolate date filters into SQL for
readability. To keep that safe, every request-supplied date must be validated
here first: a value that is not a real ISO date (YYYY-MM-DD) is rejected with a
400 before it can reach a query, so nothing but a canonical date string is ever
interpolated.
"""

import datetime
import re

from fastapi import HTTPException

# Platform split used by /overview and the Executive Overview.
PLATFORMS = ("all", "web", "app")

# Executive Overview: same cap as the funnel endpoints. Bounds both the
# per-day series and the number of distinct cache keys a client can create.
MAX_RANGE_DAYS = 400

# Lender filter token: short, lower-case, no LIKE wildcards. Real values
# today: "all", "fintree", "ruloans" (frontend constants/filters.js).
_LENDER_RE = re.compile(r"^[a-z0-9][a-z0-9 .&-]{0,59}$")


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


def clean_choice(value, allowed: tuple[str, ...], field: str, default: str) -> str:
    """Normalize an enumerated query param (case-insensitive). Unknown values
    are rejected with 400 instead of silently mapping to a fallback, so a
    client cannot mint unlimited cache keys with junk values."""
    if value is None or value == "":
        return default
    v = str(value).strip().lower()
    if v not in allowed:
        raise HTTPException(400, f"{field} must be one of: {', '.join(allowed)}")
    return v


def clean_lender(value) -> str:
    """'all' or a short lender token (lower-cased)."""
    if value is None or value == "":
        return "all"
    v = str(value).strip().lower()
    if v == "all":
        return v
    if not _LENDER_RE.match(v):
        raise HTTPException(400, "lender must be 'all' or a short lender name "
                                 "(letters, digits, space, . & -)")
    return v


def check_max_range(d0: str, d1: str, max_days: int = MAX_RANGE_DAYS) -> None:
    a = datetime.date.fromisoformat(d0)
    b = datetime.date.fromisoformat(d1)
    if (b - a).days > max_days:
        raise HTTPException(400, f"Range exceeds {max_days} days")
