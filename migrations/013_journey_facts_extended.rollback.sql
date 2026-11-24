-- Rollback of 013_journey_facts_extended.sql. Deploy the previous worker first.
BEGIN;
DROP TABLE IF EXISTS analytics.campaign_daily;
DROP TABLE IF EXISTS analytics.campaign_touches;
DROP TABLE IF EXISTS analytics.loan_payments;
DROP TABLE IF EXISTS analytics.loan_book;
DROP INDEX IF EXISTS analytics.journey_facts_signup_idx;
DROP INDEX IF EXISTS analytics.journey_facts_disb_idx;
DROP INDEX IF EXISTS analytics.journey_facts_af_idx;
DROP INDEX IF EXISTS analytics.journey_facts_chl_idx;
DROP INDEX IF EXISTS analytics.journey_facts_phash_idx;
DROP INDEX IF EXISTS analytics.journey_facts_loan_idx;
ALTER TABLE analytics.journey_facts
    DROP COLUMN IF EXISTS customer_id, DROP COLUMN IF EXISTS application_id,
    DROP COLUMN IF EXISTS utm_medium, DROP COLUMN IF EXISTS channel, DROP COLUMN IF EXISTS phone_hash,
    DROP COLUMN IF EXISTS journey_rejection_reason, DROP COLUMN IF EXISTS lender_rejection_reason,
    DROP COLUMN IF EXISTS rej_category, DROP COLUMN IF EXISTS kyc_started_at, DROP COLUMN IF EXISTS kyc_done_at,
    DROP COLUMN IF EXISTS kyc_done, DROP COLUMN IF EXISTS af_attempts, DROP COLUMN IF EXISTS app_done,
    DROP COLUMN IF EXISTS loan_number, DROP COLUMN IF EXISTS due_at, DROP COLUMN IF EXISTS charges_applied,
    DROP COLUMN IF EXISTS interest_amount, DROP COLUMN IF EXISTS repay_amount, DROP COLUMN IF EXISTS disbursed_txn_at,
    DROP COLUMN IF EXISTS gender, DROP COLUMN IF EXISTS dob, DROP COLUMN IF EXISTS age, DROP COLUMN IF EXISTS state,
    DROP COLUMN IF EXISTS pincode, DROP COLUMN IF EXISTS employment_type, DROP COLUMN IF EXISTS income_range,
    DROP COLUMN IF EXISTS step_idx, DROP COLUMN IF EXISTS restarted, DROP COLUMN IF EXISTS first_disb_at,
    DROP COLUMN IF EXISTS loan_seq, DROP COLUMN IF EXISTS repeat_loan, DROP COLUMN IF EXISTS repeat_af,
    DROP COLUMN IF EXISTS repeat_cust, DROP COLUMN IF EXISTS campaign_family;
DROP FUNCTION IF EXISTS analytics.try_date(text);
COMMIT;
