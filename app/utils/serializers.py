"""Shared row serializer.

Extracted verbatim from the 13 routers that each carried an identical private
copy. Behaviour is unchanged — routers import it as `_serialize` so their call
sites stay exactly as they were.
"""

from decimal import Decimal
import datetime


def serialize_rows(rows: list[dict]) -> list[dict]:
    """Convert date/Decimal values to JSON-safe types."""
    out = []
    for r in rows:
        row = {}
        for k, v in r.items():
            if isinstance(v, (datetime.date, datetime.datetime)):
                row[k] = str(v)
            elif isinstance(v, Decimal):
                row[k] = float(v)
            else:
                row[k] = v
        out.append(row)
    return out
