"""Shared platform (Web vs App) filter helpers.

App users  = those whose phone_number appears in comms_firebase_logs
Web users  = everyone else

Use platform_cte() for combined queries — it computes app_phones/app_users/app_loans
once via a CTE, then provides cheap filter clauses that reference the CTE.

WARNING — this does not measure platform. comms_firebase_logs is an
assessment-fee NOTIFICATION log: 100% of its rows are ASSESSMENT_FEE events, so
"app" here means "was notified about a fee", which users earn by progressing
through the funnel rather than by using the app. 1,356 of the 1,399 users it
labelled "app" on 2026-09-28 carry signup_platform='web' on their own workflow
row. The app share therefore climbs with funnel depth on every metric.

/overview/platform-summary no longer uses this; it reads billing_payments.platform,
the only column that records where a transaction happened. The ?platform= toggle
on /overview/kpis, /overview/today and /overview/hourly-fees still does, and is
wrong in the same way. See docs/PLATFORM_SPLIT.md for the upstream fixes needed
before a real split is possible.

Also note pf_users()/platform_cte() build their web filter with NOT IN. A single
NULL phone_number in comms_firebase_logs would make that predicate NULL for every
row and silently report zero web volume; NOT EXISTS would be immune.
"""

# ── CTE-based approach (use for combined/multi-subquery queries) ──────────────

def platform_cte(platform: str):
    """
    Returns (cte_prefix, pf_phone, pf_uid, pf_lid) where:
      cte_prefix  — WITH ... clause to prepend to the query (empty string if all)
      pf_phone    — AND clause for users table (phone_number column)
      pf_uid      — AND clause for tables with user_id
      pf_lid      — AND clause for loan_disbursement_table (loan_id column)
    """
    if platform == "all":
        return ("", "", "", "")

    cte = """WITH _pf_phones AS (
    SELECT DISTINCT phone_number FROM comms_firebase_logs
),
_pf_users AS (
    SELECT user_id FROM core_users
    WHERE phone_number IN (SELECT phone_number FROM _pf_phones)
),
_pf_loans AS (
    SELECT loan_id FROM lending_loans
    WHERE borrower_id IN (SELECT user_id FROM _pf_users)
)"""

    if platform == "app":
        pf_phone = "AND phone_number IN (SELECT phone_number FROM _pf_phones)"
        pf_uid   = "AND user_id IN (SELECT user_id FROM _pf_users)"
        pf_lid   = "AND loan_id IN (SELECT loan_id FROM _pf_loans)"
    else:  # web
        pf_phone = "AND phone_number NOT IN (SELECT phone_number FROM _pf_phones)"
        pf_uid   = "AND user_id NOT IN (SELECT user_id FROM _pf_users)"
        pf_lid   = "AND loan_id NOT IN (SELECT loan_id FROM _pf_loans)"

    return (cte, pf_phone, pf_uid, pf_lid)


# ── Simple inline helpers (use for single-table queries only) ─────────────────

_APP_PHONES = "SELECT DISTINCT phone_number FROM comms_firebase_logs"


def pf_users(platform: str, col: str = "phone_number") -> str:
    if platform == "app":
        return f"AND {col} IN ({_APP_PHONES})"
    if platform == "web":
        return f"AND {col} NOT IN ({_APP_PHONES})"
    return ""


def pf_userid(platform: str, col: str = "user_id") -> str:
    if platform == "app":
        return f"AND {col} IN (SELECT user_id FROM core_users WHERE phone_number IN ({_APP_PHONES}))"
    if platform == "web":
        return f"AND {col} NOT IN (SELECT user_id FROM core_users WHERE phone_number IN ({_APP_PHONES}))"
    return ""


def pf_loanid(platform: str, col: str = "loan_id") -> str:
    if platform == "app":
        return f"AND {col} IN (SELECT loan_id FROM lending_loans WHERE borrower_id IN (SELECT user_id FROM core_users WHERE phone_number IN ({_APP_PHONES})))"
    if platform == "web":
        return f"AND {col} NOT IN (SELECT loan_id FROM lending_loans WHERE borrower_id IN (SELECT user_id FROM core_users WHERE phone_number IN ({_APP_PHONES})))"
    return ""
