"""Campaign — SQL only. See docs/architecture/three-layer-refactor.md §5.

Note: this fetcher calls `leadops_query` (NOT the main `run_query`) — the
Campaign page is the sole consumer of app/core/leadops.py (POR Phase 6).
`LeadopsUnavailable` bubbles up through the service to the router, which
turns it into HTTP 503.
"""
from app.core.leadops import leadops_query


# `%%` because the query is run with parameters (psycopg2 placeholder escaping).
_BASE_SQL = """
    SELECT id                                 AS _id,
           "date"::date                       AS day,
           entity, account, name, status,
           COALESCE(total, 0)                 AS total,
           COALESCE(sent, 0)                  AS sent,
           COALESCE(delivered, 0)             AS delivered,
           COALESCE("read", 0)                AS "read",
           COALESCE(clicked, 0)               AS clicked,
           COALESCE(failed, 0)                AS failed,
           COALESCE(delivered, 0) * CASE
               WHEN upper(template_category) = 'MARKETING' AND name ILIKE '%%MARKETING%%' THEN 0.87
               ELSE 0.105 END                 AS cost,
           CASE
               WHEN name ILIKE '%%SignupAFNotPaid%%'    THEN 'signup_af_not_paid'
               WHEN name ILIKE '%%AFPaidNotDisbursed%%' THEN 'af_paid_not_disbursed'
               WHEN name ILIKE '%%NoSignup%%' OR name ILIKE '%%WA_SIGNUP%%' THEN 'acquisition'
               ELSE 'other' END               AS segment,
           updated_at
      FROM public.campaignportal_campaigns
     WHERE lender = 'Quick.Money'
       AND entity IN %(entities)s
       AND account IS DISTINCT FROM 'Aryan_RPM'
       AND LOWER(TRIM(provider)) IS DISTINCT FROM 'onextel'
       AND "date" ~ '^\\d{4}-\\d{2}-\\d{2}$'
       AND (%(df)s::date IS NULL OR "date"::date >= %(df)s::date)
       AND (%(dt)s::date IS NULL OR "date"::date <= %(dt)s::date)
"""
_CAMPAIGNS_SQL = _BASE_SQL + '     ORDER BY "date"::date DESC, entity, name\n'


def fetch_campaigns(entities: tuple, date_from, date_to) -> list[dict]:
    return leadops_query(_CAMPAIGNS_SQL,
                         {"entities": entities, "df": date_from, "dt": date_to})


def page_campaigns(entities: tuple, date_from, date_to, entity, segment, spec, req) -> dict:
    """One page of the campaign list, paged in the LeadOps database
    (app/services/_paging.py). entity / segment filters as in the summary."""
    from app.services import _paging as PG
    base = (f"SELECT * FROM ({_BASE_SQL}) c "
            "WHERE (%(ent)s::text IS NULL OR c.entity = %(ent)s) "
            "AND (%(seg)s::text IS NULL OR c.segment = %(seg)s)")
    return PG.paged_query(base, {"entities": entities, "df": date_from, "dt": date_to,
                                 "ent": entity, "seg": segment}, spec, req, run=leadops_query)
