"""Deterministic synthetic data for LOCAL DISPOSABLE test databases.

Generates a small QuickMoney-shaped dataset that exercises every branch the
dashboard SQL depends on: orphan KYCs (nearest-in-time fallback), several KYCs
per application, repeat customers (same phone across users), NULL phones,
the excluded test user, events between 00:00 and 05:30 IST (UTC-date vs
IST-date boundary), failed / simulated payments, several loans per
application, pending vs completed disbursements, lender and QuickMoney
rejections, NULL amounts, NULL / blank UTM sources and app-phone lists.

No real data. Every phone number is synthetic (prefix 9000…).
"""
from __future__ import annotations

import random
from datetime import date as date_, datetime, timedelta, timezone
from decimal import Decimal

from psycopg2.extras import Json, execute_values

from app.services._sql.journeys import TEST_USER_IDS

UTC = timezone.utc
START = datetime(2026, 8, 25, tzinfo=UTC)
SPAN_DAYS = 95


class Ids:
    def __init__(self):
        self.n = 0

    def __call__(self, prefix: str) -> str:
        self.n += 1
        return f"{prefix}{self.n:022x}"[:24]


def _ts(rng: random.Random, base: datetime, max_days: float) -> datetime:
    # Microsecond jitter keeps every timestamp unique, so ORDER BY … LIMIT 1
    # picks never tie (ties are resolved arbitrarily by the legacy SQL).
    return base + timedelta(seconds=rng.uniform(0, max_days * 86400),
                            microseconds=rng.randint(0, 999_999))


def generate(seed: int = 7, n_users: int = 420) -> dict[str, list[tuple]]:
    rng = random.Random(seed)
    ids = Ids()
    t: dict[str, list[tuple]] = {k: [] for k in (
        "core_users", "journey_workflows", "journey_workflow_utm", "kyc_profiles",
        "kyc_credit_scores", "billing_payments", "billing_assessment_fees",
        "lending_lender_integrations", "lending_loans", "lending_loan_disbursements",
        "lending_loan_terms", "lending_loan_bre_evaluations", "comms_firebase_logs")}

    phones = [f"9000{i:06d}" for i in range(n_users)]
    lenders = ["FINTREE FINANCE PRIVATE LIMITED", "RULOANS FINANCIAL SERVICES P LTD", None, ""]
    utms = ["cready", "CreadyLendingPage", "CreditLinks", "", None, "unknown"]
    steps = ["login_signup", "assessment_fee_payment", "ekyc_ckyc", "bank_details",
             "agreement_signing", "enach_mandate", "disbursement"]

    user_ids = [TEST_USER_IDS[0]] + [ids("u") for _ in range(n_users - 1)]
    for i, uid in enumerate(user_ids):
        r = rng.random()
        if r < 0.06:
            phone = None                                   # NULL phone
        elif r < 0.14:
            phone = f"+91 {phones[i - 1][:5]} {phones[i - 1][5:]}"   # repeat customer, other format
        else:
            phone = phones[i]
        created = _ts(rng, START, SPAN_DAYS)
        if rng.random() < 0.15:                            # 00:00–05:30 IST window
            created = created.replace(hour=rng.randint(18, 23), minute=rng.randint(31, 59))
        t["core_users"].append((uid, phone, created, rng.choice(["web", "mobile", None]), f"CUST{i:06d}"))
        if phone and rng.random() < 0.3:
            t["comms_firebase_logs"].append((ids("f"), phone))

        for wi in range(1 if rng.random() < 0.75 else 2):
            wid = ids("w")
            wcreated = created + timedelta(hours=rng.uniform(0, 400), microseconds=rng.randint(0, 999_999))
            has_app = rng.random() < 0.8
            app_id = f"APP{ids('a')}" if has_app else None
            status = rng.choice(["in_progress", "in_progress", "completed", "rejected"])
            rejected = status == "rejected"
            rejected_by = rng.choice(["QuickMoney", "quickmoney", "Fintree", ""]) if rejected else None
            step = rng.choice(steps)
            last_act = wcreated + timedelta(days=rng.uniform(0, 40))
            wlender = rng.choice(lenders)
            t["journey_workflows"].append((
                wid, uid, app_id, wcreated, step, status, rejected, rejected_by,
                rng.choice(["pan verification failed", "Approved amount not found.", " ", None]) if rejected else None,
                last_act, last_act, wlender))
            if rng.random() < 0.9:
                t["journey_workflow_utm"].append((
                    wid, rng.choice(utms), rng.choice(["cpc", "", None]),
                    rng.choice(["camp1", "camp2", None]),
                    wcreated + timedelta(seconds=rng.randint(1, 600)) if rng.random() < 0.9 else None))

            # KYC: matched by application, several per application, or orphan.
            kycs = []
            if has_app and rng.random() < 0.75:
                for _ in range(1 if rng.random() < 0.85 else 2):
                    kycs.append((ids("k"), app_id, wcreated + timedelta(minutes=rng.uniform(1, 3000))))
            elif has_app and rng.random() < 0.7:
                # orphan(s): application id with no workflow → nearest-in-time fallback
                for _ in range(rng.randint(1, 3)):
                    kycs.append((ids("k"), f"ORPH{ids('o')}",
                                 wcreated + timedelta(minutes=rng.uniform(-5000, 5000))))
            for kid, kapp, kcreated in kycs:
                t["kyc_profiles"].append((kid, uid, kapp, kcreated, rng.choice(lenders)))
                if rng.random() < 0.85:
                    t["kyc_credit_scores"].append((
                        kid, rng.choice([None, 0, 520, 650, 699, 700, 760, 820]),
                        rng.choice(["CIBIL", "EXPERIAN", None]),
                        kcreated + timedelta(hours=rng.uniform(0, 30))))
                if rng.random() < 0.55:
                    paid = kcreated + timedelta(hours=rng.uniform(0, 900))
                    if rng.random() < 0.15:
                        paid = paid.replace(hour=rng.randint(18, 23), minute=rng.randint(31, 59))
                    amt = Decimal(rng.choice([99, 99, 149, 199])) if rng.random() < 0.95 else None
                    confirmed = rng.random() < 0.9
                    t["billing_assessment_fees"].append((
                        kid, uid, confirmed, paid if rng.random() < 0.95 else None, amt,
                        kcreated + timedelta(minutes=5)))
                    for _ in range(rng.randint(1, 2)):
                        t["billing_payments"].append((
                            ids("p"), kid, uid, None, "assessment_fee",
                            rng.choice(["completed", "completed", "failed"]),
                            amt or Decimal(99), paid + timedelta(minutes=rng.uniform(0, 600)),
                            None, rng.random() < 0.05, rng.choice(["web", "mobile", None]), "upi"))

            if has_app and rng.random() < 0.6:
                for _ in range(rng.randint(1, 2)):
                    li_created = wcreated + timedelta(days=rng.uniform(0.1, 20))
                    st = rng.choice(["approved", "rejected", "pending"])
                    t["lending_lender_integrations"].append((
                        ids("i"), app_id, st, li_created,
                        li_created + timedelta(hours=5) if st == "approved" else None,
                        li_created + timedelta(hours=6) if st == "rejected" else None))

            if has_app and rng.random() < 0.45:
                for _ in range(1 if rng.random() < 0.8 else 2):
                    lid = ids("l")
                    lcreated = wcreated + timedelta(days=rng.uniform(0.5, 25))
                    lst = rng.choice(["active", "closed", "approved", "rejected"])
                    t["lending_loans"].append((
                        lid, app_id, uid, f"CUST{i:06d}", lst,
                        lcreated + timedelta(days=30) if lst == "closed" else None,
                        lcreated, rng.choice(lenders)))
                    principal = Decimal(rng.choice([3000, 5000, 8000, 12000, 25000, 60000]))
                    t["lending_loan_terms"].append((lid, principal, (principal * Decimal("0.15")).quantize(Decimal("0.01"))))
                    if rng.random() < 0.85:
                        dstatus = rng.choice(["completed", "completed", "pending"])
                        dat = lcreated + timedelta(hours=rng.uniform(1, 200))
                        if rng.random() < 0.15:
                            dat = dat.replace(hour=rng.randint(18, 23), minute=rng.randint(31, 59))
                        t["lending_loan_disbursements"].append((
                            lid, dstatus, principal if rng.random() < 0.97 else None,
                            (principal * Decimal("0.82")).quantize(Decimal("0.01")),
                            dat if dstatus == "completed" or rng.random() < 0.3 else None,
                            f"TX{lid}" if rng.random() < 0.9 else None))
                    if rng.random() < 0.8:
                        t["lending_loan_bre_evaluations"].append((
                            lid, lcreated - timedelta(hours=rng.uniform(0, 5)) if rng.random() < 0.95 else None,
                            rng.choice(["approved", "rejected", None]),
                            Decimal(str(round(rng.uniform(0, 900), 3))) if rng.random() < 0.9 else None,
                            Decimal(rng.choice([5000, 10000, 20000]))))
                    if lst in ("active", "closed") and rng.random() < 0.6:
                        for _ in range(rng.randint(1, 3)):
                            t["billing_payments"].append((
                                ids("p"), None, uid, lid, "loan_repayment",
                                rng.choice(["completed", "completed", "pending"]),
                                Decimal(rng.choice([1500, 2200, 5400, 9000])),
                                lcreated + timedelta(days=rng.uniform(5, 60)),
                                None, False, rng.choice(["web", "mobile", None]), "upi"))
    return t


COLUMNS = {
    "core_users": "user_id, phone_number, created_at, platform, customer_id",
    "journey_workflows": ("workflow_id, user_id, application_id, created_at, current_step, overall_status, "
                          "is_rejected, rejected_by, rejection_reason, last_activity_at, updated_at, lender_name"),
    "journey_workflow_utm": "workflow_id, utm_source, utm_medium, utm_campaign, utm_timestamp",
    "kyc_profiles": "kyc_id, user_id, application_id, created_at, lender_name",
    "kyc_credit_scores": "kyc_id, score, bureau, fetched_at",
    "billing_payments": ("payment_id, kyc_id, user_id, loan_id, payment_type, status, amount, completed_at, "
                         "payment_time, is_simulation, platform, payment_method"),
    "billing_assessment_fees": ("kyc_id, user_id, assessment_fee_confirmed, processing_fee_paid_at, "
                                "assessment_fee_amount, created_at"),
    "lending_lender_integrations": "integration_id, application_id, approval_status, created_at, approved_at, rejected_at",
    "lending_loans": "loan_id, application_id, borrower_id, customer_id, status, closed_at, created_at, lender_name",
    "lending_loan_disbursements": "loan_id, status, amount, net_disbursed_amount, disbursed_at, transaction_id",
    "lending_loan_terms": "loan_id, principal_amount, processing_fee",
    "lending_loan_bre_evaluations": "loan_id, evaluation_date, decision_status, processing_time_ms, assigned_limit",
    "comms_firebase_logs": "log_doc_id, phone_number",
}


def load_parity_extras(conn) -> None:
    """Adjustments used ONLY by the offline parity harness
    (scripts/intel_parity/run.py --rebuild), applied before the backfill.

    Blank lender names become NULL: the portal keeps '' as its own lender
    (COALESCE without NULLIF) while the backend frame treats it as missing.
    Production has no blank or padded lender names (checked read-only on
    2026-11-24), so the two definitions agree on real data; the fixture's ''
    lenders exist only to exercise the Executive Overview's NULLIF branch."""
    with conn.cursor() as cur:
        for t in ("kyc_profiles", "journey_workflows", "lending_loans"):
            cur.execute(f"UPDATE {t} SET lender_name = NULL WHERE TRIM(lender_name) = ''")
    conn.commit()


def load_intel_extras(conn, seed: int = 11) -> dict[str, int]:
    """Fill the columns / tables only the extended journey frame and the intel
    pages read (migration 013). Runs AFTER `load` with its own RNG, so the base
    dataset — and every existing parity test — is unchanged."""
    rng = random.Random(seed)
    ids = Ids()
    out: dict[str, int] = {}
    with conn.cursor() as cur:
        # KYC status / sync columns
        cur.execute("SELECT kyc_id, created_at FROM kyc_profiles ORDER BY kyc_id")
        kyc = cur.fetchall()
        upd = []
        for kid, created in kyc:
            done = rng.random() < 0.6
            upd.append((kid, rng.choice(["completed", "verified", "pending", None]) if done else "pending",
                        done and rng.random() < 0.5,
                        created + timedelta(hours=rng.uniform(1, 50)) if done else None,
                        created + timedelta(hours=rng.uniform(1, 80)),
                        rng.choice([None, "low bureau score", "policy"]) if rng.random() < 0.2 else None,
                        created + timedelta(hours=rng.uniform(20, 400)) if rng.random() < 0.5 else None))
        execute_values(cur, """
            UPDATE kyc_profiles k SET ekyc_status = v.s, aadhaar_verified = v.a,
                   aadhaar_verified_at = v.at::timestamptz, updated_at = v.u::timestamptz,
                   lender_rejection_reason = v.r, lender_last_sync_at = v.ls::timestamptz
            FROM (VALUES %s) v(id, s, a, at, u, r, ls) WHERE k.kyc_id = v.id::bpchar""", upd)
        # Profile details (PII-shaped, synthetic) and employment
        det, emp = [], []
        for kid, _ in kyc:
            if rng.random() < 0.65:
                det.append((kid, date_(rng.randint(1970, 2004), rng.randint(1, 12), rng.randint(1, 28)),
                            rng.choice(["Male", "female", "", None]), rng.choice(["Maharashtra", "Karnataka", None]),
                            f"4{rng.randint(10000, 99999)}"))
            if rng.random() < 0.55:
                emp.append((kid, rng.choice(["salaried", "self_employed", None]),
                            Json({"income_range": rng.choice(["0-15000", "15000-30000", "30000+", ""])})))
        execute_values(cur, "INSERT INTO kyc_user_details (kyc_id, dob, gender, state, pincode) VALUES %s", det)
        execute_values(cur, "INSERT INTO kyc_employment (kyc_id, employment_type, raw) VALUES %s", emp)
        out["kyc_user_details"], out["kyc_employment"] = len(det), len(emp)

        # Journey steps, step positions, UTM mediums
        cur.execute("SELECT workflow_id, created_at FROM journey_workflows ORDER BY workflow_id")
        wfs = cur.fetchall()
        steps, wupd = [], []
        for wid, created in wfs:
            if rng.random() < 0.6:
                dob = rng.choice(["1990-05-17", "1985-11-02", "1979-12-31", "17/05/1990", "2001-01-09"])
                steps.append((wid, "personal_details", "completed", created, created + timedelta(minutes=3),
                              Json({"gender": rng.choice(["male", "female"]), "date_of_birth": dob,
                                    "pin_code": rng.choice(["400001", "560001", ""])})))
            if rng.random() < 0.35:
                steps.append((wid, "address_submission", "completed", created, created + timedelta(hours=2),
                              Json({"state": rng.choice(["Gujarat", "Delhi", ""])})))
            if rng.random() < 0.25:
                wupd.append((wid, rng.choice(["credit_queue", "address_submission", "loan_application",
                                              "personal_details", "selfie_match"])))
        execute_values(cur, "INSERT INTO journey_workflow_steps (workflow_id, step_name, status, started_at, "
                            "completed_at, step_data) VALUES %s", steps)
        execute_values(cur, "UPDATE journey_workflows w SET current_step = v.s FROM (VALUES %s) v(id, s) "
                            "WHERE w.workflow_id = v.id::bpchar", wupd)
        cur.execute("SELECT workflow_id FROM journey_workflow_utm ORDER BY workflow_id")
        mupd = [(r[0], rng.choice(["123456789", "PartnerA", "unknown", "cpc"]))
                for r in cur.fetchall() if rng.random() < 0.3]
        execute_values(cur, "UPDATE journey_workflow_utm u SET utm_medium = v.m FROM (VALUES %s) v(id, m) "
                            "WHERE u.workflow_id = v.id::bpchar", mupd)
        out["journey_workflow_steps"] = len(steps)

        # Lender rejection reasons
        cur.execute("UPDATE lending_lender_integrations SET rejection_reason = 'bureau' "
                    "WHERE approval_status = 'rejected' AND right(integration_id, 1) IN ('1','3','5','7','9')")

        # Loan numbers, due dates, charges; interest and repayment totals
        cur.execute("SELECT loan_id, created_at, status, borrower_id FROM lending_loans ORDER BY loan_id")
        loans = cur.fetchall()
        lupd, mand = [], []
        for n, (lid, created, status, uid) in enumerate(loans):
            due = created + timedelta(days=rng.choice([15, 30, 45]))
            charges = Json({"overdue": {"total_charges": rng.choice([0, 250, 590])}}) if rng.random() < 0.3 else None
            lupd.append((lid, f"LN2026{n:06d}", due, charges))
            if status in ("active", "closed") and rng.random() < 0.4:
                for _ in range(rng.randint(1, 2)):
                    mand.append((ids("m"), uid, lid, "active", Decimal(rng.choice([1000, 2500, 4000])),
                                 rng.choice(["success", "success", "failed"]),
                                 due + timedelta(days=rng.uniform(-2, 20)), created))
        execute_values(cur, """
            UPDATE lending_loans l SET loan_number = v.n, due_date = v.d::timestamptz, charges = v.c::jsonb
            FROM (VALUES %s) v(id, n, d, c) WHERE l.loan_id = v.id::bpchar""", lupd)
        execute_values(cur, "INSERT INTO lending_mandates (mandate_row_id, user_id, loan_id, status, "
                            "collected_amount, presentment_status, presentment_updated_at, created_at) VALUES %s",
                       mand)
        cur.execute("UPDATE lending_loan_terms SET interest_amount = round(principal_amount * 0.12, 2), "
                    "total_amount = principal_amount + round(principal_amount * 0.12, 2) "
                    "WHERE principal_amount IS NOT NULL")
        out["lending_mandates"] = len(mand)

        # Lender API calls
        resp, calls = [], []
        for i in range(120):
            rid = ids("r")
            at = _ts(rng, START, SPAN_DAYS)
            resp.append((rid, f"APP{i}", rng.choice(["fintree", "ruloans"]), at))
            for s in range(rng.randint(1, 4)):
                ok = rng.random() < 0.85
                calls.append((rid, s, rng.choice(["create_lead", "bre_check", "sanction", "disburse"]),
                              200 if ok else rng.choice([400, 500, 504]), ok, at + timedelta(seconds=30 * s)))
        execute_values(cur, "INSERT INTO lending_lender_responses (response_id, application_id, lender_id, "
                            "created_at) VALUES %s", resp)
        execute_values(cur, "INSERT INTO lending_lender_response_calls (response_id, seq, api_name, "
                            "status_code, is_success, called_at) VALUES %s", calls)
        out["lending_lender_response_calls"] = len(calls)
    conn.commit()
    return out


def load(conn, data: dict[str, list[tuple]]) -> dict[str, int]:
    counts = {}
    with conn.cursor() as cur:
        for table, rows in data.items():
            if rows:
                execute_values(cur, f"INSERT INTO {table} ({COLUMNS[table]}) VALUES %s", rows)
            counts[table] = len(rows)
    conn.commit()
    return counts
