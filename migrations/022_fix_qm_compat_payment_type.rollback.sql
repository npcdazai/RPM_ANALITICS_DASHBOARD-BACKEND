-- Revert 022: stub payment_type back to NULL (restores the zero-fees bug).
CREATE OR REPLACE VIEW qm_compat.billing_payments AS
SELECT NULL::bpchar::objectid AS payment_id,
    NULL::text AS payment_type,
    user_id, kyc_id, loan_id, amount,
    currency::bpchar AS currency, status,
    NULL::text AS lender_id, NULL::text AS product_uuid, NULL::text AS gateway,
    gateway_order_id, NULL::text AS gateway_payment_id, NULL::text AS bank_reference,
    payment_method, NULL::timestamp with time zone AS payment_time,
    payment_link, payment_session_id, description,
    NULL::text AS source_system, NULL::text AS source_ref, platform,
    NULL::inet AS payer_ip, NULL::boolean AS is_simulation,
    NULL::jsonb AS raw_gateway, NULL::jsonb AS raw_metadata,
    NULL::timestamp with time zone AS initiated_at,
    (completed_at AT TIME ZONE 'Asia/Kolkata'::text) AS completed_at,
    (updated_at AT TIME ZONE 'Asia/Kolkata'::text) AS updated_at,
    NULL::timestamp with time zone AS _synced_at
   FROM rm_src.rapidmoney_transactions_table;
