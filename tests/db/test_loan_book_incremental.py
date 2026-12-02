"""Incremental loan book (02-Dec-2026): an incremental pass leaves exactly
what a full rebuild produces, and touches only changed loans. Local fixture
DB only."""
import pytest

from app.workers import rollup as worker


def _q(conn, sql, params=None):
    with conn.cursor() as cur:
        cur.execute(sql, params)
        rows = cur.fetchall() if cur.description else None
    conn.commit()
    return rows


def _snapshot(conn):
    return _q(conn, """
        SELECT md5(coalesce((SELECT string_agg(md5(b::text), ',' ORDER BY b.loan_id) FROM
               (SELECT loan_id, journey_id, loan_number, lender, channel, loan_seq, repeat_loan, principal_amount,
                       interest_amount, repay_amount, disbursed_at, due_at, closed_at, loan_status, collected,
                       first_paid_at, last_paid_at, fully_paid_at, balance, paid_int, paid_prin, paid_pen,
                       os_int, os_prin, os_pen, principal_os FROM analytics.loan_book) b), '')
            || coalesce((SELECT string_agg(md5(p::text), ',' ORDER BY p.loan_id, p.seq)
                         FROM analytics.loan_payments p), '')),
               (SELECT count(*) FROM analytics.loan_book), (SELECT count(*) FROM analytics.loan_payments)""")[0]


@pytest.fixture(scope="module")
def wconn(fixture_db):
    conn = worker.connect()
    worker.run_backfill(conn)
    yield conn
    conn.close()


def test_incremental_pass_equals_full_rebuild(fixture_db, wconn):
    c = fixture_db["conn"]
    loan = _q(c, "SELECT loan_id, journey_id FROM analytics.loan_book ORDER BY loan_id LIMIT 1")
    assert loan, "fixture must have loans in the book"
    loan_id = loan[0][0]
    # a new manual repayment, and a NACH debit, on an existing loan
    _q(c, """INSERT INTO billing_payments (payment_id, loan_id, payment_type, status, amount, completed_at, _synced_at)
             VALUES ('lbinc0000000000000000001', %s, 'loan_repayment', 'completed', 123, now(), now())""", (loan_id,))
    _q(c, """INSERT INTO lending_mandates (mandate_row_id, loan_id, presentment_status, collected_amount,
                                           presentment_updated_at, _synced_at)
             VALUES ('lbinc0000000000000000m01', %s, 'success', 77, now() - interval '5 days', now())""", (loan_id,))
    before = _snapshot(c)
    res = worker.run_incremental(wconn)
    assert worker.LOAN_BOOK_SOURCE not in res.failed
    incremental = _snapshot(c)
    assert incremental != before, "the new payments must show up"
    paid = _q(c, "SELECT collected FROM analytics.loan_book WHERE loan_id = %s", (loan_id,))[0][0]
    assert paid >= 200   # 123 + 77 at least
    worker.refresh_loan_book(wconn, full=True)
    assert _snapshot(c) == incremental, "incremental pass must equal a full rebuild"


def test_nothing_changed_rebuilds_nothing(fixture_db, wconn):
    c = fixture_db["conn"]
    worker.run_incremental(wconn)            # settle
    before = _snapshot(c)
    # advance the watermark past every change, then a pass with no changes
    _q(c, "UPDATE analytics.rollup_watermarks SET synced_upto = now() + interval '1 hour' WHERE source = %s",
       (worker.LOAN_BOOK_SOURCE,))
    n, changed = worker.refresh_loan_book(wconn, full=False, loans=set())
    assert not changed and _snapshot(c) == before and n == before[1]


def test_full_rebuild_until_backfilled(fixture_db, wconn):
    c = fixture_db["conn"]
    _q(c, "UPDATE analytics.rollup_watermarks SET backfilled_at = NULL WHERE source = %s", (worker.LOAN_BOOK_SOURCE,))
    try:
        n, _ = worker.refresh_loan_book(wconn, full=False, loans=set())
        assert n == _snapshot(c)[1] and n > 0
    finally:
        _q(c, "UPDATE analytics.rollup_watermarks SET backfilled_at = now() WHERE source = %s", (worker.LOAN_BOOK_SOURCE,))
