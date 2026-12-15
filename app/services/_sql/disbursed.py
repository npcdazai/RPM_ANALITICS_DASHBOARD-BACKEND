"""The one rule for "a disbursal" (02-Dec-2026).

A lending_loan_disbursements row counts as a disbursal only when
  * the disbursement row is completed:  d.status = 'completed', AND
  * its loan was genuinely disbursed:   lending_loans.status IN ('active', 'closed', 'overdue').

The second condition excludes loans whose disbursement row says 'completed'
but whose loan was then cancelled or rejected. It is the rule Intel
(journeys.py: `disbursed`) and the MIS portal already use, so every page now
agrees.

Written as an EXISTS on lending_loans keyed by loan_id (its primary key):
index-friendly, never multiplies rows, and keeps lending_loan_disbursements
as the only FROM table (the rollup worker's watermark source stays the same).
"""

DISBURSED_LOAN_STATUSES = ("active", "closed", "overdue")
LOAN_STATUS_SQL = "('active', 'closed', 'overdue')"


def loan_is_disbursed(alias: str) -> str:
    """SQL predicate: the disbursement row `alias` (an alias, or the bare table
    name lending_loan_disbursements) belongs to a genuinely disbursed loan."""
    return (f"EXISTS (SELECT 1 FROM lending_loans dl_ WHERE dl_.loan_id = {alias}.loan_id "
            f"AND dl_.status IN {LOAN_STATUS_SQL})")


def completed_disbursal(alias: str = "lending_loan_disbursements") -> str:
    """SQL predicate: `alias` is a counted disbursal (completed AND loan disbursed)."""
    return f"{alias}.status = 'completed' AND {loan_is_disbursed(alias)}"


def lender_matches(alias: str = "lending_loan_disbursements", param: str = "lender") -> str:
    """SQL predicate: the disbursement row `alias` belongs to a loan from the
    bound lender -- or no lender was asked for (15-Dec-2026).

    Written as an EXISTS on lending_loans keyed by loan_id (its primary key),
    the same shape as loan_is_disbursed: index-friendly, never multiplies
    rows, and it leaves each query's FROM clause untouched, so an unfiltered
    call (lender IS NULL) keeps exactly the rows and the plan it had before.

    Names are matched exactly, as they arrive from fetch_lender_rollup.
    """
    return (f"(%({param})s::text IS NULL OR EXISTS ("
            f"SELECT 1 FROM lending_loans ll_ WHERE ll_.loan_id = {alias}.loan_id "
            f"AND ll_.lender_name = %({param})s))")
