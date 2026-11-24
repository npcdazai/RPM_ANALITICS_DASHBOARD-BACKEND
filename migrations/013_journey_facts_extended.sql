-- 013_journey_facts_extended.sql
--
-- STATUS: WRITTEN, NOT APPLIED. Rollback: 013_journey_facts_extended.rollback.sql
-- Depends on: 009 (analytics schema). Apply BEFORE deploying the rollup worker
-- version that writes these columns, then run a FULL backfill:
--     python -m app.workers.rollup backfill --source journey_facts
--     python -m app.workers.rollup backfill --source loan_book
--
-- What it adds (INTEL_PORT_PLAN.md §0.2, §0.3, §0.5):
--   * analytics.try_date(text)          safe text→date cast used by the frame
--   * analytics.journey_facts           + the portal's JOURNEY_SQL columns and
--                                       derived / cross-journey flags
--   * analytics.loan_book               one row per disbursed loan with a due date
--   * analytics.loan_payments           every repayment, split interest → principal → penal
--   * analytics.campaign_touches        WhatsApp click / delivery per hashed phone
--   * analytics.campaign_daily          per send-day campaign counts and cost
--
-- PII: dob, gender and pincode are stored only here; phones only as a peppered
-- sha256 (`phone_hash`). Never copy these columns into caches or logs.
--
-- Idempotent. One transaction.

BEGIN;

CREATE OR REPLACE FUNCTION analytics.try_date(t text) RETURNS date
LANGUAGE plpgsql IMMUTABLE AS $$
BEGIN
    RETURN t::date;
EXCEPTION WHEN others THEN
    RETURN NULL;
END $$;

ALTER TABLE analytics.journey_facts
    -- identity and source
    ADD COLUMN IF NOT EXISTS customer_id              text,
    ADD COLUMN IF NOT EXISTS application_id           text,
    ADD COLUMN IF NOT EXISTS utm_medium               text,
    ADD COLUMN IF NOT EXISTS channel                  text,
    ADD COLUMN IF NOT EXISTS phone_hash               text,
    -- rejection
    ADD COLUMN IF NOT EXISTS journey_rejection_reason text,
    ADD COLUMN IF NOT EXISTS lender_rejection_reason  text,
    ADD COLUMN IF NOT EXISTS rej_category             text,
    -- KYC progress
    ADD COLUMN IF NOT EXISTS kyc_started_at           timestamptz,
    ADD COLUMN IF NOT EXISTS kyc_done_at              timestamptz,
    ADD COLUMN IF NOT EXISTS kyc_done                 boolean,
    ADD COLUMN IF NOT EXISTS af_attempts              integer,
    ADD COLUMN IF NOT EXISTS app_done                 boolean,
    -- loan
    ADD COLUMN IF NOT EXISTS loan_number              text,
    ADD COLUMN IF NOT EXISTS due_at                   timestamptz,
    ADD COLUMN IF NOT EXISTS charges_applied          numeric(14,2),
    ADD COLUMN IF NOT EXISTS interest_amount          numeric(14,2),
    ADD COLUMN IF NOT EXISTS repay_amount             numeric(14,2),
    ADD COLUMN IF NOT EXISTS disbursed_txn_at         timestamptz,
    -- profile (PII)
    ADD COLUMN IF NOT EXISTS gender                   text,
    ADD COLUMN IF NOT EXISTS dob                      date,
    ADD COLUMN IF NOT EXISTS age                      numeric(6,2),
    ADD COLUMN IF NOT EXISTS state                    text,
    ADD COLUMN IF NOT EXISTS pincode                  text,
    ADD COLUMN IF NOT EXISTS employment_type          text,
    ADD COLUMN IF NOT EXISTS income_range             text,
    -- flow and repeats (cross-journey flags: recomputed per customer by the worker)
    ADD COLUMN IF NOT EXISTS step_idx                 smallint,
    ADD COLUMN IF NOT EXISTS restarted                boolean,
    ADD COLUMN IF NOT EXISTS first_disb_at            timestamptz,
    ADD COLUMN IF NOT EXISTS loan_seq                 integer,
    ADD COLUMN IF NOT EXISTS repeat_loan              boolean,
    ADD COLUMN IF NOT EXISTS repeat_af                boolean,
    ADD COLUMN IF NOT EXISTS repeat_cust              boolean,
    ADD COLUMN IF NOT EXISTS campaign_family          text;

CREATE INDEX IF NOT EXISTS journey_facts_signup_idx ON analytics.journey_facts (signup_at);
CREATE INDEX IF NOT EXISTS journey_facts_disb_idx   ON analytics.journey_facts (disbursed_at) WHERE disbursed;
CREATE INDEX IF NOT EXISTS journey_facts_af_idx     ON analytics.journey_facts (af_at) WHERE af_paid;
CREATE INDEX IF NOT EXISTS journey_facts_chl_idx    ON analytics.journey_facts (channel, lender);
CREATE INDEX IF NOT EXISTS journey_facts_phash_idx  ON analytics.journey_facts (phone_hash);
CREATE INDEX IF NOT EXISTS journey_facts_loan_idx   ON analytics.journey_facts (loan_id) WHERE loan_id IS NOT NULL;

-- One row per disbursed loan that has a due date (ops.py:72-132). DPD and the
-- NPA columns depend on "now" and on the npa_days rule, so they are computed
-- at query time from this table + analytics.loan_payments
-- (app/services/_sql/loan_book.py).
CREATE TABLE IF NOT EXISTS analytics.loan_book (
    loan_id            character(24) PRIMARY KEY,
    journey_id         character(24) NOT NULL,
    loan_number        text,
    lender             text,
    channel            text,
    utm_source         text,
    campaign_family    text,
    ckey               text,
    loan_seq           integer,
    repeat_loan        boolean,
    principal_amount   numeric(14,2),
    interest_amount    numeric(14,2),
    charges_applied    numeric(14,2),
    processing_fee     numeric(14,2),
    repay_amount       numeric(14,2),        -- repayment due (principal when blank)
    signup_at          timestamptz,
    disbursed_at       timestamptz,
    due_at             timestamptz NOT NULL,
    closed_at          timestamptz,
    loan_status        text,
    collected          numeric(14,2) NOT NULL DEFAULT 0,
    first_paid_at      timestamptz,
    last_paid_at       timestamptz,
    fully_paid_at      timestamptz,
    balance            numeric(14,2) NOT NULL DEFAULT 0,
    charges_collected  numeric(14,2) NOT NULL DEFAULT 0,
    paid_int           numeric(14,2) NOT NULL DEFAULT 0,
    paid_prin          numeric(14,2) NOT NULL DEFAULT 0,
    paid_pen           numeric(14,2) NOT NULL DEFAULT 0,
    os_int             numeric(14,2) NOT NULL DEFAULT 0,
    os_prin            numeric(14,2) NOT NULL DEFAULT 0,
    os_pen             numeric(14,2) NOT NULL DEFAULT 0,
    principal_os       numeric(14,2) NOT NULL DEFAULT 0,
    refreshed_at       timestamptz   NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS loan_book_due_idx    ON analytics.loan_book (due_at);
CREATE INDEX IF NOT EXISTS loan_book_number_idx ON analytics.loan_book (loan_number);

-- Every repayment of a loan in the book (REPAY_SQL, data.py:99-110), with the
-- waterfall split of the payment: interest first, then principal, then penal.
CREATE TABLE IF NOT EXISTS analytics.loan_payments (
    loan_id     character(24) NOT NULL,
    seq         integer       NOT NULL,      -- order of the payment within the loan
    paid_at     timestamptz   NOT NULL,
    amount      numeric(14,2) NOT NULL,
    mode        text          NOT NULL,      -- Manual | NACH
    method      text,
    cum         numeric(14,2) NOT NULL,      -- running total including this payment
    p_int       numeric(14,2) NOT NULL,
    p_prin      numeric(14,2) NOT NULL,
    p_pen       numeric(14,2) NOT NULL,
    PRIMARY KEY (loan_id, seq)
);
CREATE INDEX IF NOT EXISTS loan_payments_paid_idx ON analytics.loan_payments (paid_at);

-- WhatsApp campaign touches copied from the campaign DB by
-- app/workers/campaigns_import.py. pri 1 = click, 2 = delivered / read.
CREATE TABLE IF NOT EXISTS analytics.campaign_touches (
    phone_hash   text        NOT NULL,
    touch_at     timestamptz NOT NULL,
    pri          smallint    NOT NULL,
    family       text        NOT NULL,
    campaign_id  text        NOT NULL
);
CREATE INDEX IF NOT EXISTS campaign_touches_lookup_idx
    ON analytics.campaign_touches (phone_hash, pri, touch_at DESC);

-- One row per campaign (send day), counts and cost as last synced.
CREATE TABLE IF NOT EXISTS analytics.campaign_daily (
    campaign_id    text PRIMARY KEY,
    send_day       date NOT NULL,
    family         text NOT NULL,
    campaign_name  text,
    campaign_type  text,
    lender         text,
    total          integer, sent integer, delivered integer, read integer,
    clicked        integer, failed integer,
    cost           numeric(14,2),
    refreshed_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS campaign_daily_day_idx ON analytics.campaign_daily (send_day);

COMMIT;
