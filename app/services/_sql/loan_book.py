"""Loan book (Mis_portal_manish/intel/ops.py:72-132), split in two halves.

1. ``LOAN_BOOK_REFRESH_SQL`` — run by the rollup worker
   (app/workers/rollup.py::refresh_loan_book). Rebuilds
   ``analytics.loan_payments`` (every repayment with its interest → principal
   → penal waterfall split) and ``analytics.loan_book`` (one row per disbursed
   loan with a due date) from ``analytics.journey_facts`` plus the repayment
   sources of REPAY_SQL (data.py:99-110):
     * manual: billing_payments, payment_type 'loan_repayment', status 'completed'
     * e-NACH: lending_mandates, presentment_status 'success', collected_amount > 0

2. ``loan_book_cte()`` — used by the pages. Adds what depends on "now" and on
   the ``npa_days`` rule, which therefore cannot be stored: dpd, npa_at,
   is_npa, npa_payable, the NPA-date dues by component, and the recoveries
   after the NPA date. Bound parameter: ``%(npa_days)s``.

Waterfall (ops.py:92-100): with I = interest and P = principal, a payment that
moves the running total from `cum_before` to `cum` pays
    interest  = max(0, min(cum, I)     − max(cum_before, 0))
    principal = max(0, min(cum, I + P) − max(cum_before, I))
    penal     = max(0, cum             − max(cum_before, I + P))
Payments are ordered by paid_at (ties: mode, amount) — the portal's pandas sort
leaves ties in arbitrary order.
"""

# Formatted in by the worker: `{not_test}` (test-user predicate on p.user_id)
# and `{lb_scope}` / `{del_scope}`: empty for a full rebuild, or a filter on
# the temp table _aff_loans for an incremental pass (02-Dec-2026). Every row
# depends only on its own loan, so rebuilding a subset is exact.
# Literal braces: none. No bound parameters.
LOAN_BOOK_REFRESH_SQL = """
CREATE TEMP TABLE _lb ON COMMIT DROP AS
SELECT DISTINCT ON (f.loan_id)
       f.loan_id, f.journey_id, f.loan_number, f.lender, f.channel, f.utm_source,
       f.campaign_family, f.ckey, f.loan_seq, f.repeat_loan,
       f.principal_amount, f.interest_amount, COALESCE(f.charges_applied, 0) AS charges_applied,
       f.processing_fee, COALESCE(f.repay_amount, f.principal_amount) AS repay_amount,
       f.signup_at, f.disbursed_at, f.due_at, f.closed_at, f.loan_status
FROM analytics.journey_facts f
WHERE f.disbursed AND f.due_at IS NOT NULL AND f.loan_id IS NOT NULL {lb_scope}
ORDER BY f.loan_id, f.signup_at DESC;

DELETE FROM analytics.loan_payments {del_scope};
DELETE FROM analytics.loan_book {del_scope};

INSERT INTO analytics.loan_payments
    (loan_id, seq, paid_at, amount, mode, method, cum, p_int, p_prin, p_pen)
WITH _rep AS (
    SELECT p.loan_id, p.amount, p.completed_at AS paid_at, 'Manual'::text AS mode,
           COALESCE(p.payment_method, '') AS method
    FROM billing_payments p
    WHERE p.payment_type = 'loan_repayment' AND p.status = 'completed'
      AND p.loan_id IN (SELECT loan_id FROM _lb)
      AND {not_test}
    UNION ALL
    SELECT m.loan_id, m.collected_amount, m.presentment_updated_at, 'NACH', 'enach'
    FROM lending_mandates m
    WHERE m.presentment_status = 'success' AND COALESCE(m.collected_amount, 0) > 0
      AND m.loan_id IN (SELECT loan_id FROM _lb)
      -- 01-Dec-2026: every NACH debit that collected money (19, ₹1,08,809) is ALSO booked in
      -- billing_payments; without this check those repayments are counted twice
      AND NOT EXISTS (SELECT 1 FROM billing_payments b
                      WHERE b.loan_id = m.loan_id AND b.payment_type = 'loan_repayment'
                        AND b.status = 'completed' AND ABS(b.amount - m.collected_amount) < 1
                        AND ABS(EXTRACT(EPOCH FROM b.completed_at - m.presentment_updated_at)) < 3 * 86400)
),
_c AS (
    SELECT r.*,
           ROW_NUMBER() OVER w AS seq,
           SUM(r.amount) OVER (w ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS cum
    FROM _rep r
    WHERE r.amount IS NOT NULL AND r.paid_at IS NOT NULL
    WINDOW w AS (PARTITION BY r.loan_id ORDER BY r.paid_at, r.mode, r.amount)
)
SELECT c.loan_id, c.seq, c.paid_at, c.amount, c.mode, c.method, c.cum,
       GREATEST(LEAST(c.cum, t.i)       - GREATEST(c.cum - c.amount, 0),       0),
       GREATEST(LEAST(c.cum, t.i + t.p) - GREATEST(c.cum - c.amount, t.i),     0),
       GREATEST(c.cum                   - GREATEST(c.cum - c.amount, t.i + t.p), 0)
FROM _c c
JOIN (SELECT loan_id, COALESCE(interest_amount, 0) AS i, COALESCE(principal_amount, 0) AS p
      FROM _lb) t USING (loan_id);

INSERT INTO analytics.loan_book
    (loan_id, journey_id, loan_number, lender, channel, utm_source, campaign_family, ckey,
     loan_seq, repeat_loan, principal_amount, interest_amount, charges_applied, processing_fee,
     repay_amount, signup_at, disbursed_at, due_at, closed_at, loan_status,
     collected, first_paid_at, last_paid_at, fully_paid_at, balance, charges_collected,
     paid_int, paid_prin, paid_pen, os_int, os_prin, os_pen, principal_os)
SELECT b.loan_id, b.journey_id, b.loan_number, b.lender, b.channel, b.utm_source,
       b.campaign_family, b.ckey, b.loan_seq, b.repeat_loan, b.principal_amount,
       b.interest_amount, b.charges_applied, b.processing_fee, b.repay_amount,
       b.signup_at, b.disbursed_at, b.due_at, b.closed_at, b.loan_status,
       COALESCE(a.collected, 0),
       a.first_paid_at, a.last_paid_at,
       COALESCE(a.fully_paid_at, CASE WHEN b.loan_status = 'closed' THEN b.closed_at END),
       CASE WHEN b.loan_status = 'closed' THEN 0
            ELSE GREATEST(COALESCE(b.repay_amount - COALESCE(a.collected, 0), 0), 0) END,
       GREATEST(COALESCE(COALESCE(a.collected, 0) - b.repay_amount, 0), 0),
       COALESCE(a.paid_int, 0), COALESCE(a.paid_prin, 0), COALESCE(a.paid_pen, 0),
       CASE WHEN b.loan_status = 'closed' THEN 0
            ELSE GREATEST(COALESCE(b.interest_amount, 0) - COALESCE(a.paid_int, 0), 0) END,
       CASE WHEN b.loan_status = 'closed' THEN 0
            ELSE GREATEST(COALESCE(b.principal_amount, 0) - COALESCE(a.paid_prin, 0), 0) END,
       CASE WHEN b.loan_status = 'closed' THEN 0
            ELSE GREATEST(b.charges_applied - COALESCE(a.paid_pen, 0), 0) END,
       -- principal outstanding: payments go to interest first, then principal
       CASE WHEN b.loan_status = 'closed' THEN 0
            ELSE GREATEST(COALESCE(b.principal_amount
                 - GREATEST(COALESCE(a.collected, 0) - COALESCE(b.interest_amount, 0), 0), 0), 0) END
FROM _lb b
LEFT JOIN (
    SELECT p.loan_id,
           SUM(p.amount) AS collected,
           MIN(p.paid_at) AS first_paid_at,
           MAX(p.paid_at) AS last_paid_at,
           MIN(p.paid_at) FILTER (WHERE p.cum >= lb.repay_amount - 0.5) AS fully_paid_at,
           SUM(p.p_int) AS paid_int, SUM(p.p_prin) AS paid_prin, SUM(p.p_pen) AS paid_pen
    FROM analytics.loan_payments p
    JOIN _lb lb USING (loan_id)
    GROUP BY p.loan_id
) a USING (loan_id);
"""


def loan_book_cte(name: str = "_lb") -> str:
    """CTE block ``{name}`` = analytics.loan_book + query-time columns.

    Columns added (ops.py:112-131): dpd, npa_at, bal_at_npa, is_npa,
    npa_payable, npa_int / npa_prin / npa_pen (still due at the NPA date),
    npa_recovered, rec_int / rec_prin / rec_pen, npa_recovered_at.
    Requires the bound parameter ``%(npa_days)s``. "now" = now() (the portal
    uses the data build time, at most 15 minutes earlier)."""
    return f"""
    {name}_base AS (
        SELECT b.*,
               CASE WHEN b.balance > 0.5 AND b.due_at < now()
                    THEN FLOOR(EXTRACT(EPOCH FROM now() - b.due_at) / 86400)::int ELSE 0 END AS dpd,
               b.due_at + make_interval(days => %(npa_days)s::int) AS npa_at
        FROM analytics.loan_book b
    ),
    {name}_pay AS (
        SELECT p.loan_id,
               SUM(p.amount) FILTER (WHERE p.paid_at <  x.npa_at) AS paid_before,
               SUM(p.p_int)  FILTER (WHERE p.paid_at <  x.npa_at) AS int_before,
               SUM(p.p_prin) FILTER (WHERE p.paid_at <  x.npa_at) AS prin_before,
               SUM(p.p_pen)  FILTER (WHERE p.paid_at <  x.npa_at) AS pen_before,
               SUM(p.amount) FILTER (WHERE p.paid_at >= x.npa_at) AS paid_after,
               SUM(p.p_int)  FILTER (WHERE p.paid_at >= x.npa_at) AS int_after,
               SUM(p.p_prin) FILTER (WHERE p.paid_at >= x.npa_at) AS prin_after,
               SUM(p.p_pen)  FILTER (WHERE p.paid_at >= x.npa_at) AS pen_after,
               MAX(p.paid_at) FILTER (WHERE p.paid_at >= x.npa_at) AS last_after
        FROM analytics.loan_payments p
        JOIN {name}_base x USING (loan_id)
        GROUP BY p.loan_id
    ),
    {name}_npa AS (
        SELECT x.*,
               GREATEST(COALESCE(x.repay_amount - COALESCE(y.paid_before, 0), 0), 0) AS bal_at_npa,
               (x.npa_at <= now()
                AND GREATEST(COALESCE(x.repay_amount - COALESCE(y.paid_before, 0), 0), 0) > 0.5
                AND NOT (x.loan_status = 'closed' AND COALESCE(x.closed_at < x.npa_at, FALSE))) AS is_npa,
               y.int_before, y.prin_before, y.pen_before,
               y.paid_after, y.int_after, y.prin_after, y.pen_after, y.last_after
        FROM {name}_base x
        LEFT JOIN {name}_pay y USING (loan_id)
    ),
    {name} AS (
        SELECT n.*,
               CASE WHEN n.is_npa THEN n.bal_at_npa ELSE 0 END AS npa_payable,
               CASE WHEN n.is_npa THEN GREATEST(COALESCE(n.interest_amount, 0) - COALESCE(n.int_before, 0), 0) ELSE 0 END AS npa_int,
               CASE WHEN n.is_npa THEN GREATEST(COALESCE(n.principal_amount, 0) - COALESCE(n.prin_before, 0), 0) ELSE 0 END AS npa_prin,
               CASE WHEN n.is_npa THEN GREATEST(COALESCE(n.charges_applied, 0) - COALESCE(n.pen_before, 0), 0) ELSE 0 END AS npa_pen,
               CASE WHEN n.is_npa THEN COALESCE(n.paid_after, 0) ELSE 0 END AS npa_recovered,
               CASE WHEN n.is_npa THEN COALESCE(n.int_after, 0)  ELSE 0 END AS rec_int,
               CASE WHEN n.is_npa THEN COALESCE(n.prin_after, 0) ELSE 0 END AS rec_prin,
               CASE WHEN n.is_npa THEN COALESCE(n.pen_after, 0)  ELSE 0 END AS rec_pen,
               CASE WHEN n.is_npa THEN n.last_after END AS npa_recovered_at
        FROM {name}_npa n
    )"""
