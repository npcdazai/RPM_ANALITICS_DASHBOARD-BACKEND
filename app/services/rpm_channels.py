"""Acquisition-channel filtering, shared by every page that can honour it.

"Channel" here means where the customer came from -- the utm_source on their
workflow -- not web-versus-app. RapidMoney cannot answer web-versus-app:
signup_platform is NULL on 86% of journeys and loans carry no platform column
at all, so a Web/App control would silently hide most of the book. utm_source,
by contrast, is present on 100% of December loans.

The tag is the same shape the partner report uses -- Partner_SubId_LeadId --
so it is normalised the same way: the segment before the first underscore,
case-folded. Without that, ValueLeaf_2_RR1997_ and ValueLeaf_9_XX are two
different channels and the dropdown has thousands of entries.
"""
from __future__ import annotations

from app.core.rpm_db import rpm_query

# One definition, used by the predicate and the dropdown, so a channel you can
# pick is always a channel the filter can match.
CHANNEL_EXPR = (
    "LOWER(NULLIF(TRIM(SPLIT_PART(COALESCE(u.utm_source, ''), '_', 1)), ''))"
)
CHANNEL_LABEL = (
    "NULLIF(TRIM(SPLIT_PART(COALESCE(u.utm_source, ''), '_', 1)), '')"
)

UNATTRIBUTED = "(none)"


def channel_predicate(app_id_col: str, param: str = "channel") -> str:
    """SQL that narrows to one channel, or passes everything when unset.

    Written as an UNCORRELATED `IN (SELECT ...)` on purpose. The obvious form
    -- a correlated EXISTS per row -- times out: rapidmoney_workflows_table
    has no index on application_id (only workflow_id, user_id and lender_id),
    so every lookup scans 4.7M rows and the planner runs that once per loan.
    We cannot add the index; the database is read-only. Uncorrelated, the
    planner builds the channel's application_id set once and hash-joins it.

    The unattributed bucket is expressed as a positive IN too -- every loan
    carries a UTM row, so "(none)" means the row exists with an empty
    utm_source. Written as NOT IN over 4.7M rows it timed out.

    Measured: filter off 0.16s, a mid-sized channel 3.0s, the largest 8.7s.
    An unset filter costs nothing, which is what makes this safe to put on
    every page rather than only the ones that need it.
    """
    chan_set = f"""
        SELECT w.application_id
        FROM rapidmoney_workflows_table w
        JOIN rapidmoney_workflow_utm u ON u.workflow_id = w.workflow_id
        WHERE w.application_id IS NOT NULL
    """
    return f"""(
        %({param})s::text IS NULL
        OR (LOWER(%({param})s) = '{UNATTRIBUTED}'
            AND {app_id_col} IN ({chan_set} AND {CHANNEL_EXPR} IS NULL))
        OR (LOWER(%({param})s) <> '{UNATTRIBUTED}'
            AND {app_id_col} IN ({chan_set} AND {CHANNEL_EXPR} = LOWER(%({param})s)))
    )"""


def channels(d0=None, d1=None, limit: int = 60) -> list[dict]:
    """The channels worth offering, busiest first.

    Scoped to loans so the list names channels that actually produced
    business; a dropdown of every utm_source ever seen is a dropdown nobody
    can use.
    """
    rows = rpm_query(f"""
        SELECT {CHANNEL_LABEL} AS channel, COUNT(*) AS loans
        FROM rapidmoney_loans_table l
        JOIN rapidmoney_workflows_table w ON w.application_id = l.application_id
        JOIN rapidmoney_workflow_utm u ON u.workflow_id = w.workflow_id
        WHERE (%(d0)s::date IS NULL OR l.application_date >= %(d0)s::date)
          AND (%(d1)s::date IS NULL OR l.application_date < (%(d1)s::date + 1))
          AND {CHANNEL_LABEL} IS NOT NULL
        GROUP BY 1
        ORDER BY 2 DESC
        LIMIT {max(1, min(int(limit), 200))}
    """, {"d0": d0, "d1": d1})

    out = [{"channel": r["channel"], "loans": int(r["loans"] or 0)} for r in rows]
    # Offered last: it is a real selection ("came in untagged"), not a label
    # for the rest of the list.
    out.append({"channel": UNATTRIBUTED, "loans": None})
    return out
