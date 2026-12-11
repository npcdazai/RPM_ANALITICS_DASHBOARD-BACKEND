"""Lender-wise today / yesterday / 7d / 30d / MTD / range buckets (11-Dec-2026).

Shared by the Fees, Disbursements and Repayments pages. Every bucket ends on
the as-of day `d1` (the selected end date, IST) instead of the server's
today, and the scan covers the earliest bucket start, so MTD on the 31st
still includes the 1st (it used to be clipped to the 30-day window) and the
selected range is always complete.
"""
from datetime import date, timedelta

TZ = "Asia/Kolkata"


def bucket_params(d0: date | None, d1: date) -> dict:
    """Bucket start days for as-of `d1`; `range` starts at d0 (defaults to d1)."""
    d0 = d0 or d1
    p = {
        "b_today": d1, "b_yesterday": d1 - timedelta(days=1),
        "b_last_7": d1 - timedelta(days=6), "b_last_30": d1 - timedelta(days=29),
        "b_mtd": d1.replace(day=1), "b_range": d0, "b_end": d1,
    }
    p["b_lo"] = min(p["b_yesterday"], p["b_last_30"], p["b_mtd"], d0)
    return p


def bucket_columns(ts: str, cnt: str, amt: str) -> str:
    """Select list: <bucket>_cnt / <bucket>_amt for each bucket. `ts` is a
    timestamptz expression, `cnt` the counted expression ('*' or
    'DISTINCT x'), `amt` the summed expression."""
    day = f"(({ts}) AT TIME ZONE '{TZ}')::date"
    conds = {
        "today": f"{day} = %(b_today)s::date",
        "yesterday": f"{day} = %(b_yesterday)s::date",
        "last_7": f"{day} >= %(b_last_7)s::date",
        "last_30": f"{day} >= %(b_last_30)s::date",
        "mtd": f"{day} >= %(b_mtd)s::date",
        "range": f"{day} >= %(b_range)s::date",
    }
    cols = []
    for k, c in conds.items():
        cols.append(f"COUNT({cnt}) FILTER (WHERE {c}) AS {k}_cnt")
        cols.append(f"COALESCE(SUM({amt}) FILTER (WHERE {c}), 0) AS {k}_amt")
    return ",\n            ".join(cols)


def bucket_window(ts: str) -> str:
    """Sargable WHERE: from the earliest bucket start to the end of d1 (IST)."""
    return (f"({ts}) >= (%(b_lo)s::date)::timestamp AT TIME ZONE '{TZ}' "
            f"AND ({ts}) < (%(b_end)s::date + 1)::timestamp AT TIME ZONE '{TZ}'")
