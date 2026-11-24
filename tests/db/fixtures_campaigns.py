"""Synthetic WhatsApp campaign DB for the LOCAL DISPOSABLE fixture database.

`load(conn)` creates schema `campaign_src` with the portal's campaign tables
(Mis_portal_manish/campaigns/schema.sql, run with search_path campaign_src)
and fills it consistently with the fixture's QuickMoney data:

  * qm_events  — built from the fixture's own operational tables with the
                 portal's QM_EVENTS_SQL (campaigns/sync.py), exactly as the
                 portal's sync copies them (IST wall-clock timestamps)
  * campaigns / campaign_contacts — contacts drawn from fixture phones whose
                 journeys start within 7 days after the send (so clicks and
                 deliveries credit real applications, AF payments, disbursals),
                 plus non-customer phones, status-only clicks and read-only rows

The parity harness (scripts/intel_parity/run.py --rebuild) auto-loads this
module; the portal side reads campaign_src through search_path, the backend
side copies it into analytics.* with app.workers.campaigns_import.run_fixture_import.
No real data: phones come from the synthetic fixture (prefix 9000…) or 8000….
"""
from __future__ import annotations

import os
import random
from datetime import date, datetime, timedelta
from pathlib import Path

from psycopg2.extras import execute_values

from app.services._sql.journeys import TEST_USER_IDS

_PORTAL = Path(os.environ.get("MIS_PORTAL_DIR", Path(__file__).resolve().parents[3] / "Mis_portal_manish"))

_NOT_TEST = ", ".join(f"'{u}'" for u in TEST_USER_IDS) or "''"
# campaigns/sync.py QM_EVENTS_SQL (exclusions.not_test inlined), written into campaign_src.qm_events.
QM_EVENTS_SQL = rf"""
INSERT INTO campaign_src.qm_events (phone, user_id, customer_id, event, at, amount, lender)
with u as (select user_id, customer_id, right(regexp_replace(coalesce(phone_number,''), '\D', '', 'g'), 10) phone, created_at
             from public.core_users where user_id not in ({_NOT_TEST}))
select u.phone, u.user_id, u.customer_id, 'signup' as event, u.created_at at time zone 'Asia/Kolkata' as at, null::numeric amount, null::text lender
  from u where length(u.phone) = 10
union all
select u.phone, u.user_id, u.customer_id, 'application', w.created_at at time zone 'Asia/Kolkata', null, w.lender_name
  from public.journey_workflows w join u on u.user_id = w.user_id
union all
select u.phone, u.user_id, u.customer_id, 'af_paid', p.completed_at at time zone 'Asia/Kolkata', p.amount, k.lender_name
  from public.billing_payments p join u on u.user_id = p.user_id left join public.kyc_profiles k on k.kyc_id = p.kyc_id
 where p.payment_type = 'assessment_fee' and p.status = 'completed' and coalesce(p.is_simulation, false) = false
union all
select u.phone, u.user_id, u.customer_id, 'disbursed',
       coalesce(k.lender_last_sync_at, d.disbursed_at) at time zone 'Asia/Kolkata', t.principal_amount, l.lender_name
  from public.lending_loans l join public.lending_loan_disbursements d on d.loan_id = l.loan_id and d.status = 'completed'
  join u on u.user_id = l.borrower_id
  left join public.lending_loan_terms t on t.loan_id = l.loan_id
  left join lateral (select * from public.kyc_profiles k2 where k2.application_id = l.application_id
                      order by k2.created_at desc limit 1) k on true
union all
select u.phone, u.user_id, u.customer_id, 'rejected', w.last_activity_at at time zone 'Asia/Kolkata', null, w.rejected_by
  from public.journey_workflows w join u on u.user_id = w.user_id
 where w.is_rejected and w.last_activity_at is not null
"""

FAMILIES = [("CashNow Lead", "Lead"), ("Salary Lead", "Lead"),
            ("AF Reminder", "In-funnel: AF not paid"), ("Comeback", None)]


def load(conn, seed: int = 23) -> dict:
    schema = (_PORTAL / "campaigns" / "schema.sql").read_text(encoding="utf-8")
    rng = random.Random(seed)
    with conn.cursor() as cur:
        cur.execute("DROP SCHEMA IF EXISTS campaign_src CASCADE")
        cur.execute("CREATE SCHEMA campaign_src")
        cur.execute("SET search_path = campaign_src")
        cur.execute(schema)
        cur.execute("RESET search_path")
        cur.execute(QM_EVENTS_SQL)
        # Fixture ids are 23 chars, so char(24) user_ids come back space-padded
        # from journey_workflows while text copies are not; production ids are
        # 24 hex chars (no padding). Pad here so the portal's merge_asof on
        # user_id (metrics._campaign_events) matches as it does in production.
        cur.execute("UPDATE campaign_src.qm_events SET user_id = rpad(user_id, 24) WHERE user_id IS NOT NULL")

        # Journeys of 10-digit phones, IST wall clock (what contacts are matched against).
        cur.execute("""
            SELECT right(regexp_replace(coalesce(u.phone_number,''), '\\D', '', 'g'), 10) AS phone,
                   w.created_at AT TIME ZONE 'Asia/Kolkata' AS at
            FROM public.journey_workflows w JOIN public.core_users u USING (user_id)
            WHERE length(right(regexp_replace(coalesce(u.phone_number,''), '\\D', '', 'g'), 10)) = 10
            ORDER BY w.workflow_id""")
        journeys = cur.fetchall()

        camps, contacts = [], []
        d = date(2026, 8, 26)
        n = 0
        while d <= date(2026, 11, 24):
            for fam, ctype in FAMILIES:
                if rng.random() < 0.45:
                    continue
                n += 1
                cid = f"C{n:05d}"
                name = f"{fam} {d:%d%b} Part{rng.randint(1, 2)}.csv"
                send = datetime(d.year, d.month, d.day, rng.randint(9, 13), rng.randint(0, 59))
                rows: dict[str, tuple] = {}
                for phone, at in journeys:              # people who start a journey in the next 7 days
                    if send < at < send + timedelta(days=7) and rng.random() < 0.35:
                        dlv = send + timedelta(minutes=rng.uniform(1, 90))
                        r = rng.random()
                        if r < 0.45 and dlv < at:         # clicked before applying
                            clk = dlv + (at - dlv) * rng.uniform(0.1, 0.9)
                            rows[phone] = (cid, phone, "CLICKED", send, dlv, dlv, clk)
                        elif r < 0.55:                    # click reported only as a status
                            rows[phone] = (cid, phone, "CLICKED", send, dlv, dlv, None)
                        elif r < 0.65:                    # read receipt only
                            rows[phone] = (cid, phone, "READ", send, None, dlv, None)
                        else:
                            rows[phone] = (cid, phone, "DELIVERED", send, dlv, None, None)
                for i in range(rng.randint(5, 25)):       # non-customers and failures
                    ph = f"8000{rng.randint(0, 999999):06d}"
                    st = rng.choice(["SENT", "DELIVERED", "READ", "CLICKED", "FAILED"])
                    dlv = send + timedelta(minutes=rng.uniform(1, 120)) if st in ("DELIVERED", "READ", "CLICKED") else None
                    rows.setdefault(ph, (cid, ph, st, send, dlv, dlv if st in ("READ", "CLICKED") else None,
                                         dlv + timedelta(minutes=5) if st == "CLICKED" else None))
                contacts += rows.values()
                tot = len(rows)
                camps.append((cid, f"P{n}", name, fam, d, "QM", rng.choice(["Fintree", "Ruloans", None]),
                              ctype, tot, tot, sum(1 for r in rows.values() if r[4]),
                              sum(1 for r in rows.values() if r[5]), sum(1 for r in rows.values() if r[2] == "CLICKED"),
                              sum(1 for r in rows.values() if r[2] == "FAILED"),
                              round(tot * rng.uniform(0.6, 1.2), 2)))
            d += timedelta(days=1)
        execute_values(cur, """INSERT INTO campaign_src.campaigns (campaign_id, project_id, campaign_name, family,
                                   send_date, entity, lender, campaign_type, total, sent, delivered, read, clicked,
                                   failed, cost) VALUES %s""", camps)
        execute_values(cur, """INSERT INTO campaign_src.campaign_contacts (campaign_id, phone, status, sent_at,
                                   delivered_at, read_at, clicked_at) VALUES %s""", contacts)
        # One family re-typed by hand (exercises campaign_type_overrides).
        cur.execute("INSERT INTO campaign_src.campaign_type_overrides (family, campaign_type) "
                    "VALUES ('Comeback', 'In-funnel: Other')")
        cur.execute("INSERT INTO campaign_src.sync_runs (started_at, finished_at) "
                    "VALUES ('2026-11-24 09:00+05:30', '2026-11-24 09:05+05:30')")
        cur.execute("SELECT count(*) FROM campaign_src.qm_events")
        n_ev = cur.fetchone()[0]
    conn.commit()
    return {"campaigns": len(camps), "campaign_contacts": len(contacts), "qm_events": n_ev}
