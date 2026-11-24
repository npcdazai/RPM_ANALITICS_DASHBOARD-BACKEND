"""Repeat customers for the parity harness (auto-loaded on --rebuild; the "0"
makes it load before fixtures_campaigns, which derives qm_events from these
tables).

The base fixtures have no customer who repaid a loan and then took a new one,
which leaves the repeat_* / restarted flags unexercised — and the portal's
repeat page raises ("cannot subtract DatetimeArray from ndarray[object]") when
no such customer exists. For every second closed, disbursed loan this adds a
new journey + KYC two days after closure and, for two in three of them, a new
disbursed loan (another lender for every fourth)."""

REPEAT_SQL = """
WITH c AS (
  SELECT l.loan_id, l.borrower_id AS uid, l.closed_at, l.lender_name,
         row_number() OVER (ORDER BY l.loan_id) AS n
  FROM lending_loans l JOIN lending_loan_disbursements d ON d.loan_id = l.loan_id AND d.status = 'completed'
  WHERE l.status = 'closed' AND l.closed_at IS NOT NULL
), pick AS (SELECT * FROM c WHERE n % 2 = 0)
, w AS (
  INSERT INTO journey_workflows (workflow_id, user_id, application_id, created_at, current_step, overall_status,
                                 is_rejected, last_activity_at, updated_at, lender_name)
  SELECT 'x' || lpad(to_hex(n::int), 23, '0'), uid, 'RAPP' || n, closed_at + interval '2 days', 'disbursement',
         'completed', false, closed_at + interval '5 days', closed_at + interval '5 days', lender_name
  FROM pick RETURNING 1)
, k AS (
  INSERT INTO kyc_profiles (kyc_id, user_id, application_id, created_at, lender_name)
  SELECT 'y' || lpad(to_hex(n::int), 23, '0'), uid, 'RAPP' || n, closed_at + interval '2 days 1 hour',
         CASE WHEN n % 4 = 0 THEN 'RULOANS FINANCIAL SERVICES P LTD' ELSE lender_name END
  FROM pick RETURNING 1)
, l AS (
  INSERT INTO lending_loans (loan_id, application_id, borrower_id, status, created_at, lender_name, loan_number, due_date)
  SELECT 'z' || lpad(to_hex(n::int), 23, '0'), 'RAPP' || n, uid, 'active', closed_at + interval '3 days', lender_name,
         'LNR' || n, closed_at + interval '33 days'
  FROM pick WHERE n % 3 <> 0 RETURNING loan_id, created_at)
, d AS (
  INSERT INTO lending_loan_disbursements (loan_id, status, amount, disbursed_at)
  SELECT loan_id, 'completed', 7000, created_at + interval '1 day' FROM l RETURNING 1)
INSERT INTO lending_loan_terms (loan_id, principal_amount, processing_fee, interest_amount, total_amount)
SELECT loan_id, 7000, 1050, 840, 7840 FROM l
"""


def load(conn) -> int:
    with conn.cursor() as cur:
        cur.execute(REPEAT_SQL)
        n = cur.rowcount
    conn.commit()
    return n
