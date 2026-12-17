-- 022: carry transaction_type through qm_compat.billing_payments as payment_type.
--
-- The view stubbed the column out as NULL::text. Every QuickMoney-inherited
-- query that asks for assessment fees filters on payment_type = 'assessment_fee',
-- so all of them matched nothing and reported zero fees collected -- most
-- visibly /api/overview/kpis, which showed total_fees 0 and total_fees_amt 0
-- while RapidMoney had 840,147 completed fee transactions.
--
-- A zero is the dangerous kind of wrong: it reads as "no fees yet" rather than
-- as a broken column, so nobody questions it.
--
-- RapidMoney's rapidmoney_transactions_table.transaction_type holds exactly the
-- values the inherited queries expect ('assessment_fee', 'loan_repayment'), so
-- the fix is to pass the column through instead of discarding it.
--
-- Column name, type and ordinal position are unchanged, so CREATE OR REPLACE
-- is accepted and no dependent view needs dropping.

CREATE OR REPLACE VIEW qm_compat.billing_payments AS
SELECT NULL::bpchar::objectid AS payment_id,
    transaction_type AS payment_type,
    user_id,
    kyc_id,
    loan_id,
    amount,
    currency::bpchar AS currency,
    status,
    NULL::text AS lender_id,
    NULL::text AS product_uuid,
    NULL::text AS gateway,
    gateway_order_id,
    NULL::text AS gateway_payment_id,
    NULL::text AS bank_reference,
    payment_method,
    NULL::timestamp with time zone AS payment_time,
    payment_link,
    payment_session_id,
    description,
    NULL::text AS source_system,
    NULL::text AS source_ref,
    platform,
    NULL::inet AS payer_ip,
    NULL::boolean AS is_simulation,
    NULL::jsonb AS raw_gateway,
    NULL::jsonb AS raw_metadata,
    NULL::timestamp with time zone AS initiated_at,
    (completed_at AT TIME ZONE 'Asia/Kolkata'::text) AS completed_at,
    (updated_at AT TIME ZONE 'Asia/Kolkata'::text) AS updated_at,
    NULL::timestamp with time zone AS _synced_at
   FROM rm_src.rapidmoney_transactions_table;
