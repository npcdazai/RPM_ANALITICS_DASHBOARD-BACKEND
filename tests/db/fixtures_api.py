"""Fixture additions for the API-monitoring page (loaded by
scripts/intel_parity/run.py --rebuild via the tests/db/fixtures_*.py hook).

Adds the production columns that Mis_portal_manish/intel/ops.py::page_api reads
and the base fixture schema lacks: kyc_profiles.lender_id,
billing_payments.initiated_at / updated_at, lending_mandates.updated_at.
Deterministic (derived from existing columns). LOCAL DISPOSABLE DB ONLY.
"""


def load(conn) -> dict:
    with conn.cursor() as cur:
        cur.execute("ALTER TABLE kyc_profiles ADD COLUMN IF NOT EXISTS lender_id text")
        cur.execute("""UPDATE kyc_profiles SET lender_id = CASE
                         WHEN lender_name ILIKE 'fintree%' THEN 'fintree'
                         WHEN lender_name ILIKE 'ruloans%' THEN 'ruloans' END""")
        cur.execute("ALTER TABLE billing_payments ADD COLUMN IF NOT EXISTS initiated_at timestamptz")
        cur.execute("ALTER TABLE billing_payments ADD COLUMN IF NOT EXISTS updated_at timestamptz")
        cur.execute("""UPDATE billing_payments SET
                         initiated_at = CASE WHEN right(payment_id, 1) IN ('0','1','2') THEN NULL
                                             ELSE COALESCE(completed_at, payment_time) - interval '2 minutes' END,
                         updated_at = COALESCE(completed_at, payment_time)""")
        cur.execute("ALTER TABLE lending_mandates ADD COLUMN IF NOT EXISTS updated_at timestamptz")
        cur.execute("UPDATE lending_mandates SET updated_at = created_at + interval '1 hour', "
                    "status = CASE WHEN right(mandate_row_id, 1) IN ('1','4','7') THEN 'created' ELSE 'authorized' END")
        cur.execute("SELECT count(*) FROM lending_lender_response_calls")
        n = cur.fetchone()[0]
    conn.commit()
    return {"lender_response_calls": n}
