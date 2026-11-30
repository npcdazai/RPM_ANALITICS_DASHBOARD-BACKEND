"""repeat_fee_expr (per-row EXISTS) labels every paid fee exactly like a full
ROW_NUMBER() ranking with the kyc_id tie-break, including a timestamp tie.
Local disposable fixture DB only."""
from app.repositories.overview import repeat_fee_expr


def test_repeat_fee_expr_matches_window_ranking(fixture_db):
    c = fixture_db["conn"]
    with c.cursor() as cur:
        # a user with two fees paid at the exact same instant (the tie case)
        cur.execute("""INSERT INTO billing_assessment_fees (kyc_id, user_id, assessment_fee_confirmed,
                                                            processing_fee_paid_at, assessment_fee_amount,
                                                            created_at, _synced_at)
                       VALUES ('zt00000000000000000000k2', 'zt0000000000000000000001', true,
                               '2026-10-05 10:00+05:30', 149, now(), now()),
                              ('zt00000000000000000000k1', 'zt0000000000000000000001', true,
                               '2026-10-05 10:00+05:30', 149, now(), now())""")
        cur.execute(f"""
            WITH w AS (
                SELECT kyc_id,
                       CASE WHEN ROW_NUMBER() OVER (PARTITION BY user_id
                                                    ORDER BY processing_fee_paid_at, kyc_id) = 1
                            THEN 0 ELSE 1 END AS by_window,
                       {repeat_fee_expr("b")} AS by_exists
                FROM billing_assessment_fees b
                WHERE b.assessment_fee_confirmed = true AND b.processing_fee_paid_at IS NOT NULL
            )
            SELECT count(*), count(*) FILTER (WHERE by_window <> by_exists),
                   max(by_exists) FILTER (WHERE kyc_id = 'zt00000000000000000000k1'),
                   max(by_exists) FILTER (WHERE kyc_id = 'zt00000000000000000000k2')
            FROM w""")
        total, mismatched, tie_low, tie_high = cur.fetchone()
        cur.execute("DELETE FROM billing_assessment_fees WHERE user_id = 'zt0000000000000000000001'")
    c.commit()
    assert total > 100 and mismatched == 0
    assert (tie_low, tie_high) == (0, 1)   # tie: lower kyc_id is the first fee
