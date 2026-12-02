"""/overview/today (02-Dec-2026 rewrite): repayments read straight from
billing_payments (no v_repayment_report view) and the two-day windows written
on the IST day (idx_payments_day). Counts must equal a plain SQL count.
Local fixture DB only."""
import pytest

from app.services import overview as svc


def _one(conn, sql):
    with conn.cursor() as cur:
        cur.execute(sql)
        row = cur.fetchone()
    conn.commit()
    return row


@pytest.fixture(scope="module")
def db(fixture_db):
    c = fixture_db["conn"]
    with c.cursor() as cur:   # repayments + fees today and yesterday, one on a deleted loan
        cur.execute("""
            INSERT INTO lending_loans (loan_id, application_id, borrower_id, customer_id, status, created_at, lender_name)
            VALUES ('td0000000000000000000001', 'APPTD1', 'tdb000000000000000000001', 'TDC1', 'active', now() - interval '20 days', 'L');
            INSERT INTO billing_payments (payment_id, user_id, loan_id, payment_type, status, amount, completed_at, _synced_at)
            VALUES ('tdp000000000000000000001', NULL, 'td0000000000000000000001', 'loan_repayment', 'completed', 1000, now(), now()),
                   ('tdp000000000000000000002', NULL, 'td0000000000000000000001', 'loan_repayment', 'completed', 2500,
                    ((CURRENT_DATE - 1)::timestamp + interval '10 hours') AT TIME ZONE 'Asia/Kolkata', now()),
                   ('tdp000000000000000000003', NULL, 'tdNOLOAN0000000000000001', 'loan_repayment', 'completed', 9999, now(), now()),
                   ('tdp000000000000000000004', NULL, 'td0000000000000000000001', 'loan_repayment', 'completed', 700,
                    ((CURRENT_DATE - 2)::timestamp + interval '23 hours 59 minutes') AT TIME ZONE 'Asia/Kolkata', now());
        """)
    c.commit()
    return c


def test_repayments_match_direct_count(db):
    out = svc.today("all")
    today_n, today_amt, yest_n, yest_amt = _one(db, """
        SELECT COUNT(*) FILTER (WHERE p.completed_at::date = CURRENT_DATE),
               COALESCE(SUM(p.amount) FILTER (WHERE p.completed_at::date = CURRENT_DATE), 0),
               COUNT(*) FILTER (WHERE p.completed_at::date = CURRENT_DATE - 1),
               COALESCE(SUM(p.amount) FILTER (WHERE p.completed_at::date = CURRENT_DATE - 1), 0)
        FROM billing_payments p JOIN lending_loans l ON l.loan_id = p.loan_id
        WHERE p.payment_type = 'loan_repayment' AND p.status = 'completed'""")
    assert out["today_repayments"] == today_n and float(out["today_repayments_amt"]) == float(today_amt)
    assert out["yesterday_repayments"] == yest_n and float(out["yesterday_repayments_amt"]) == float(yest_amt)
    assert today_n >= 1 and yest_n >= 1, "fixture must exercise both days"


def test_fees_match_direct_count(db):
    out = svc.today("all")
    today_n, yest_n = _one(db, """
        SELECT COUNT(*) FILTER (WHERE completed_at::date = CURRENT_DATE),
               COUNT(*) FILTER (WHERE completed_at::date = CURRENT_DATE - 1)
        FROM billing_payments WHERE payment_type = 'assessment_fee' AND status = 'completed'
          AND NOT COALESCE(is_simulation, FALSE)""")
    assert out["today_fees_count"] == today_n
    assert out["yesterday_fees_count"] == yest_n
    assert out["today_fresh_fees_count"] + out["today_repeat_fees_count"] == today_n


@pytest.mark.parametrize("platform", ["all", "web", "app"])
def test_runs_for_every_platform(db, platform):
    out = svc.today(platform)
    assert out["today_repayments"] >= 0 and out["today_fees_count"] >= 0
