# Schema migration map — `rapidmoney_*` (old) → domain-prefixed (new)

The backend was written against an old monolithic schema (`rapidmoney_*` tables).
The live `QuickMoney_internal` database uses a new domain-prefixed schema. This
document is the **authoritative mapping** for porting every SQL query. Full
column lists for the live DB are in `scratchpad/schema.txt` (regenerate with the
introspection query if needed) — always confirm a column exists there before using it.

Verified against the live DB on 2026-09-16.

## Golden rules

1. **Never invent a column.** If the old code used a column that has no
   equivalent in the new table, flag it — do not guess a replacement.
2. Column names mostly carry over **except** where called out below.
3. The old `rapidmoney_kyc_table` was **one table**; it is now **split** across
   several tables keyed by `kyc_id`. This is the biggest change — read section B.
4. Test every ported query against the live DB (see "Testing" at the bottom).
   Success = the query executes and returns a sane shape. Data is seed-sized, so
   small/zero counts are expected and fine.

## A. Straight table renames (columns mostly unchanged — verify each in schema.txt)

| Old table | New table | Notes |
|---|---|---|
| `rapidmoney_users_table` | `core_users` | `user_id`, `customer_id`, `phone_number`, `created_at`, `status`, `last_login`, `email`, `is_profile_complete`, `profile_completion_percentage` all present. |
| `rapidmoney_firebase_logs_table` | `comms_firebase_logs` | `phone_number` present. |
| `rapidmoney_loans_table` | `lending_loans` | `loan_id`, `borrower_id`, `customer_id`, `created_at`, `lender_name`, `status`, `loan_purpose`, `loan_type`, `application_date` present. |
| `rapidmoney_workflows_table` | `journey_workflows` | `workflow_id`, `user_id`, `application_id`, `current_step`, `workflow_started_at`, `is_rejected`, `rejection_reason`, `rejected_by`, `drop_off_step`, `overall_status` present. |
| `rapidmoney_workflow_steps` | `journey_workflow_steps` | `workflow_id`, `step_code`, `step_name`, `status`, `started_at`, `completed_at` present. `step_code` values verified: `ekyc_ckyc`, `bank_details`, `agreement_signing`, `enach_mandate`, etc. carry over. |
| `rapidmoney_workflow_utm` | `journey_workflow_utm` | `workflow_id`, `utm_source`, `utm_medium`, `utm_campaign`, `utm_term`, `utm_content` present. |
| `rapidmoney_loan_disbursement_table` | `lending_loan_disbursements` | `loan_id`, `status` (`completed`/`pending`), `amount`, `net_disbursed_amount`, `disbursed_at`, `bank_name`, `account_number` present. Keyed by `loan_id` (no own id). |
| `rapidmoney_loan_terms_table` | `lending_loan_terms` | `loan_id`, `interest_rate`, `interest_amount`, `tenure_months`, `tenure_days`, `emi_amount`, `processing_fee`, `principal_amount` present. |
| `rapidmoney_loan_bre_evaluation_table` | `lending_loan_bre_evaluations` | keyed by `loan_id`. `decision_status`, `decision_reason`, `assigned_limit`, `evaluation_date`, `rules_passed`, `rules_failed`, `red_flags_count`, `processing_time_ms`, `simulation_mode`, `success` present. Check old code's column names against these. |
| `rapidmoney_kyc_credit_score_table` | `kyc_credit_scores` | keyed by `kyc_id` (**was `user_id`** — see section B for the join). Columns: `score`, `bureau`, `band`, `fetched_at`. Old `credit_score`→`score`, old `created_at`→`fetched_at` (verify old names in credit.py). |
| `rapidmoney_branch_events` | `attr_branch_events` | `event_id`, `export_date`, `name`, `event_type`, `timestamp_iso`, `first_event_for_user`, `customer_event_alias`, `deep_linked`, `campaign`, `custom_data` present. |
| `rapidmoney_branch_user_data` | `attr_branch_user_data` | `event_id`, `developer_identity`, `brand`, `model`, `os_version`, `app_version`, `geo_city_en`, `geo_country_code`, `platform` present. |
| `rapidmoney_branch_event_data` | `attr_branch_event_data` | `event_id`, `revenue`, `currency`, `custom_data` present. |
| `rapidmoney_branch_touch_attribution` | `attr_branch_touch_attribution` | `event_id`, `advertising_partner_name`, `agency`, `campaign`, `channel`, `feature`, `touch_type` present. `days_to_event`/`hours_to_event` → `days_from_touch_to_event`/`hours_from_touch_to_event` live on `attr_branch_events`, not here — flag if used. |

## B. The KYC split (the hard part)

Old `rapidmoney_kyc_table` was a single wide table joined to users on `user_id`.
It is now several tables, all keyed by **`kyc_id`**, linked to a user via
`kyc_profiles`:

```
core_users.user_id  ──<  kyc_profiles.user_id
                          kyc_profiles.kyc_id  ──  kyc_user_details.kyc_id
                                               ──  kyc_employment.kyc_id
                                               ──  kyc_address_verification.kyc_id
                                               ──  kyc_credit_scores.kyc_id
                                               ──  billing_assessment_fees.kyc_id
```

Where each old `rapidmoney_kyc_table` column now lives:

| Old column (on `rapidmoney_kyc_table`) | New table.column |
|---|---|
| `kyc_id`, `user_id`, `customer_id`, `application_id`, `status` | `kyc_profiles` (same names) |
| `assessment_fee_confirmed`, `assessment_fee_amount`, `processing_fee_paid_at`, `processing_fee_paid`, `assessment_fee_status` | **`billing_assessment_fees`** (also has `kyc_id` **and `user_id`**) |
| `full_name`, `date_of_birth`→**`dob`**, `gender`, `pan_number`, `city`, `state`, `pincode`, `address_line1/2` | `kyc_user_details` |
| `employment_type`, `company_name`, `monthly_income` | `kyc_employment` |
| `score`/`credit_score`, `bureau`, `band` | `kyc_credit_scores` |
| aadhaar/selfie/ekyc verification flags, `approved_amount`, lender_* | `kyc_profiles` |

Practical guidance:
- A query that only counts assessment-fee payments per user can hit
  **`billing_assessment_fees`** directly (it carries `user_id`), no join needed.
  Example: old
  `FROM rapidmoney_kyc_table WHERE assessment_fee_confirmed=true AND processing_fee_paid_at IS NOT NULL`
  → `FROM billing_assessment_fees WHERE assessment_fee_confirmed=true AND processing_fee_paid_at IS NOT NULL`.
- A query needing KYC status/application_id → `kyc_profiles`.
- A query needing both AF columns and profile columns → join
  `kyc_profiles p JOIN billing_assessment_fees b USING (kyc_id)`.
- "total KYC" style counts (old: `COUNT(*) FROM rapidmoney_kyc_table`) → `kyc_profiles`.

## C. Other structural moves

**`rapidmoney_kyc_user_details_table` → `kyc_user_details`** — now keyed by
**`kyc_id`** (was `user_id`). To join to a user: go through `kyc_profiles`
(`u.user_id = p.user_id` then `p.kyc_id = d.kyc_id`). `date_of_birth` → **`dob`**.
Address `city`/`state`/`pincode` live **here** now.

**`rapidmoney_kyc_emp_details_table` → `kyc_employment`** — keyed by `kyc_id`
(was `user_id`). Same join-through-`kyc_profiles` rule.

**`rapidmoney_kyc_address_verification_table` → `kyc_address_verification`** —
keyed by `kyc_id`, but **only holds `method`/`verified`/`verified_at`**. The
`city`/`state`/`pincode` that old code read from this table now live on
**`kyc_user_details`**. Repoint address/geography reads to `kyc_user_details`.

**`rapidmoney_loan_applications_table` → `lending_loan_applications`** — now keyed
by **`loan_id`** (was `borrower_id`). Columns: `requested_amount`,
`preferred_tenure`, `monthly_income`, `existing_emi`, `employment_type`,
`purpose_details`, `source`. **`loan_purpose` is NOT here** — it lives on
`lending_loans.loan_purpose`. To go from a user to their application:
`core_users.user_id = lending_loans.borrower_id` then
`lending_loans.loan_id = lending_loan_applications.loan_id`.

**`rapidmoney_transactions_table` → `billing_payments`** — `transaction_type` →
**`payment_type`** (values `assessment_fee`, `loan_repayment`). `status` values
`completed`/`failed`. Has `amount`, `kyc_id`, `user_id`, `loan_id`,
`payment_method`, `completed_at`, `initiated_at`, `payment_time`. **No
`transaction_date`** — use `completed_at` (or `payment_time`).

## D. Report views

**`rapidmoney_assessment_fee_report` → `v_assessment_fee_report`** — columns:
`payment_id`, `application_date`, `transaction_date`, `amount`, `status`,
`repeat_count`, `sourcing`, `no_of_days`, `customer_name`, `lender_name`,
`type_of_loan`. If the old code selected differently-named columns, map by meaning
and flag anything missing. (Note: funnel.py computes its own repeat flag from
`billing_payments` + `kyc_profiles`; it may not need this view — check the code.)

**`rapidmoney_repayment_report` → `v_repayment_report`** — columns: `loan_id`,
`loan_number`, `application_id`, `lender_name`, `paid_at` (**was `payment_date`**,
now `timestamptz` — cast `::date` where the old code compared to a date),
`paid_amount` (**was `paid_total`**), `emi`, `loan_amount`, `pf`,
`outstanding_reported`. It already carries `lender_name`, so the old join to
`rapidmoney_loans_table` for the lender name may be removable.

## Testing

Load `.env`, connect with psycopg2, and run each ported query with representative
params. A query is ported correctly when it executes without
`UndefinedColumn`/`UndefinedTable` and returns the expected columns. Example
harness:

```python
import os, psycopg2
from dotenv import load_dotenv
load_dotenv(".env")
c = psycopg2.connect(host=os.getenv("DB_HOST"), port=int(os.getenv("DB_PORT","5432")),
                     user=os.getenv("DB_USER"), password=os.getenv("DB_PASSWORD"),
                     dbname=os.getenv("DB_NAME"), connect_timeout=15)
```

Or hit the running endpoint (`uvicorn app.main:app --port 8010`) with a minted
token and assert HTTP 200.
