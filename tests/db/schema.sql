-- Fixture schema for LOCAL DISPOSABLE test databases only.
-- Subset of the production public schema: only the columns the dashboard
-- queries, the journey frame and the rollup worker touch. Column types match
-- production (verified read-only from information_schema, 2026-11-24).

CREATE TABLE core_users (
    user_id       character(24) PRIMARY KEY,
    phone_number  text,
    created_at    timestamptz,
    platform      text,
    customer_id   text,
    _synced_at    timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE journey_workflows (
    workflow_id       character(24) PRIMARY KEY,
    user_id           character(24) NOT NULL,
    application_id    text,
    created_at        timestamptz,
    current_step      text,
    overall_status    text,
    is_rejected       boolean,
    rejected_by       text,
    rejection_reason  text,
    last_activity_at  timestamptz,
    updated_at        timestamptz,
    lender_name       text,
    loan_id           character(24),
    workflow_started_at timestamptz,   -- production column; funnel activity "repeat" (03-Dec-2026)
    _synced_at        timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE journey_workflow_utm (
    workflow_id    character(24) PRIMARY KEY,
    utm_source     text,
    utm_medium     text,
    utm_campaign   text,
    utm_timestamp  timestamptz,
    updated_at     timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE kyc_profiles (
    kyc_id          character(24) PRIMARY KEY,
    user_id         character(24) NOT NULL,
    application_id  text,
    created_at      timestamptz,
    lender_name     text,
    ekyc_status              text,
    aadhaar_verified         boolean,
    aadhaar_verified_at      timestamptz,
    updated_at               timestamptz,
    lender_rejection_reason  text,
    lender_last_sync_at      timestamptz,
    _synced_at      timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE kyc_user_details (
    kyc_id      character(24) PRIMARY KEY,
    dob         date,
    gender      text,
    state       text,
    pincode     text,
    _synced_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE kyc_employment (
    kyc_id           character(24) PRIMARY KEY,
    employment_type  text,
    monthly_income   numeric,
    raw              jsonb,
    _synced_at       timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE journey_workflow_steps (
    workflow_id   character(24) NOT NULL,
    step_name     text NOT NULL,
    step_code     text,
    status        text,
    started_at    timestamptz,
    completed_at  timestamptz,
    step_data     jsonb,
    _synced_at    timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE lending_mandates (
    mandate_row_id          character(24) PRIMARY KEY,
    user_id                 character(24),
    loan_id                 character(24),
    status                  text,
    collected_amount        numeric,
    presentment_status      text,
    presentment_updated_at  timestamptz,
    created_at              timestamptz,
    _synced_at              timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE lending_lender_responses (
    response_id          character(24) PRIMARY KEY,
    user_id              character(24),
    application_id       text,
    loan_account_number  text,
    lender_id            text,
    api_call_count       integer,
    created_at           timestamptz,
    updated_at           timestamptz,
    _synced_at           timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE lending_lender_response_calls (
    response_id  character(24) NOT NULL,
    seq          integer NOT NULL,
    api_name     text,
    status_code  integer,
    is_success   boolean,
    called_at    timestamptz,
    payload      jsonb,
    response     jsonb,
    _synced_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (response_id, seq)
);

CREATE TABLE kyc_credit_scores (
    kyc_id      character(24) PRIMARY KEY,
    score       integer,
    bureau      text,
    fetched_at  timestamptz,
    _synced_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE billing_payments (
    payment_id      character(24) PRIMARY KEY,
    kyc_id          character(24),
    user_id         character(24),
    loan_id         character(24),
    payment_type    text,
    status          text,
    amount          numeric(14,2),
    completed_at    timestamptz,
    payment_time    timestamptz,
    is_simulation   boolean,
    platform        text,
    payment_method  text,
    _synced_at      timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE billing_assessment_fees (
    kyc_id                    character(24) PRIMARY KEY,
    user_id                   character(24),
    assessment_fee_confirmed  boolean,
    processing_fee_paid_at    timestamptz,
    assessment_fee_amount     numeric(14,2),
    created_at                timestamptz,
    _synced_at                timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE lending_lender_integrations (
    integration_id   character(24) PRIMARY KEY,
    application_id   text,
    approval_status  text,
    created_at       timestamptz,
    approved_at      timestamptz,
    rejected_at      timestamptz,
    rejection_reason text,
    _synced_at       timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE lending_loans (
    loan_id         character(24) PRIMARY KEY,
    application_id  text,
    borrower_id     character(24),
    customer_id     text,
    status          text,
    closed_at       timestamptz,
    created_at      timestamptz,
    lender_name     text,
    loan_number     text,
    due_date        timestamptz,
    charges         jsonb,
    _synced_at      timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE lending_loan_disbursements (
    loan_id               character(24) PRIMARY KEY,
    status                text,
    amount                numeric(14,2),
    net_disbursed_amount  numeric(14,2),
    disbursed_at          timestamptz,
    transaction_id        text,
    _synced_at            timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE lending_loan_terms (
    loan_id           character(24) PRIMARY KEY,
    principal_amount  numeric(14,2),
    processing_fee    numeric(14,2),
    interest_amount   numeric(14,2),
    total_amount      numeric(14,2),
    _synced_at        timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE lending_loan_bre_evaluations (
    loan_id             character(24) PRIMARY KEY,
    evaluation_date     timestamptz,
    decision_status     text,
    processing_time_ms  numeric(10,3),
    assigned_limit      numeric(12,2),
    _synced_at          timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE comms_firebase_logs (
    log_doc_id    character(24) PRIMARY KEY,
    phone_number  text,
    _synced_at    timestamptz NOT NULL DEFAULT now()
);

-- qcm tables used by the auth-state query (subset of migrations 001/003/005).
CREATE SCHEMA qcm;
CREATE TABLE qcm.groups (id bigserial PRIMARY KEY, name text NOT NULL UNIQUE);
CREATE TABLE qcm.app_users (
    id             bigserial PRIMARY KEY,
    username       text NOT NULL UNIQUE,
    password_hash  text NOT NULL DEFAULT 'x',
    role           text NOT NULL DEFAULT 'viewer',
    group_id       bigint REFERENCES qcm.groups(id),
    disabled_at    timestamptz,
    token_version  integer NOT NULL DEFAULT 1
);
CREATE UNIQUE INDEX app_users_username_lower ON qcm.app_users (lower(username));
CREATE TABLE qcm.group_permissions (
    group_id        bigint NOT NULL REFERENCES qcm.groups(id) ON DELETE CASCADE,
    permission_key  text NOT NULL,
    PRIMARY KEY (group_id, permission_key)
);
