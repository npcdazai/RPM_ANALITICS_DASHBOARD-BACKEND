# Platform split (web vs app) — what works, what doesn't, what to fix

Status as of 2026-09-28. Written for the backend and mobile-app engineers who
own signup, payment and disbursement writes.

## Summary

Only payments record where a transaction actually happened. Disbursements have
no platform column at all, so the overview breakdown shows a total for them and
"—" for Web/App.

Sign-ups are reported from `core_users.platform`, but **read that row with care**:
every signup is stamped `web` by default, and the default is provably wrong. All
73 users who have made a `mobile` repayment carry `platform = 'web'` and
`signup_platform = 'web'` on their signup record. A 0% app share on sign-ups
means "not captured", not "measured zero". Fixing item 1 below makes the row
truthful with no dashboard change, because it already reads the real column.

## What the data actually contains

| Column | Values | Verdict |
| --- | --- | --- |
| `billing_payments.platform` (assessment fees) | `web` × 49,992 | Real, but no app volume has ever arrived |
| `billing_payments.platform` (repayments) | `mobile` × 229, NULL × 8 | Real — the only column with app traffic |
| `core_users.platform` | `web` × 65,895, NULL × 5 | Unusable — stamped `web` for everyone |
| `core_users.signup_platform` | `web` × 65,889, NULL × 11 | Unusable — same |
| `kyc_profiles.platform` | `web`, NULL | Unusable |
| `journey_workflows.signup_platform` / `assessment_fee_platform` | `web`, NULL | Unusable |
| `journey_workflows.device_info` | `{}` on all 66,038 rows | Empty |
| `core_users.app_version` | `1.0` × 6 | Negligible |
| `comms_push_tokens`, `core_user_devices` | 0 rows | Empty tables |
| `attr_branch_user_data.platform` | `ANDROID_APP` × 408 | Real, but **cannot be joined** (see below) |

`lending_loan_disbursements` has no platform column at all.

## The two blockers

### 1. Clients don't send a platform, or the API overwrites it

`core_users.platform` and `signup_platform` are `web` for 65,895 of 65,900
users. That is not a measurement — it's a default. Either the app doesn't send a
platform on signup, or the signup handler hardcodes `web`.

Confirming evidence: 1,356 of the 1,399 users that the old dashboard logic
labelled "app" carry `signup_platform = 'web'` on their own workflow row.

### 2. Branch attribution can't be joined to users

`attr_branch_user_data` is the one source that positively identifies Android app
users (408 `ANDROID_APP` event rows, 31 distinct identities). It cannot be used,
because its `developer_identity` is a different ID namespace:

```
attr_branch_user_data.developer_identity   CUST20262643901
core_users.customer_id                     CUST2026000532
```

Zero of 65,900 users match. The join in `app/routers/branch.py` (`WHERE
bu.developer_identity = %s` against `customer_id`) therefore returns nothing.

## What to change

1. **Stamp the real platform at signup.** The client must send `web` / `android`
   / `ios`, and the signup handler must persist it to `core_users.platform`
   without defaulting. `signup_platform` should record the same value at the
   same moment. This is the highest-value fix: the dashboard already reads this
   column and accepts `mobile`, `android` and `ios` as app, so the Sign Ups row
   becomes truthful the moment real values start arriving. Until then it reports
   100% web for everyone, including the 73 users we know use the app.

2. **Carry platform onto the assessment-fee payment.** `billing_payments`
   already has the column and the dashboard already reads it. Every AF payment
   recorded so far is `web`; if app users pay fees, that write is dropping the
   value.

3. **Give disbursements a platform, or make it derivable.** Simplest is to
   inherit from the originating workflow once (1) is fixed, rather than adding a
   column to `lending_loan_disbursements`.

4. **Reconcile the Branch identity.** Either set Branch's `developer_identity`
   to the same `customer_id` the core DB issues, or land a mapping table. This
   also fixes the per-user Branch journey drill-in, which is currently empty for
   every customer.

5. **Normalise the vocabulary.** Payments say `mobile`; Branch says
   `ANDROID_APP`; the proposal above says `android`. Pick one set of values and
   document it, otherwise the dashboard needs a translation layer per source.

## How the dashboard reads it today

`GET /overview/platform-summary` returns per metric:

```json
{ "all": 2079, "web": 2079, "app": 0, "unknown": 0, "tracked": true }
```

- `tracked: false` → no platform column exists for that metric; `web`/`app` are
  `null` and the UI renders "—". Currently disbursals only.
- `unknown` → the row's payment has no platform value. Excluded from App %.
- For tracked metrics, `web + app + unknown == all`.

## Acceptance checks

Each of these returns nothing useful today and should return real values once
the work above lands.

```sql
-- 1. Signups actually vary by platform
SELECT platform, COUNT(*) FROM core_users
WHERE created_at >= CURRENT_DATE GROUP BY 1;

-- 2. App users pay assessment fees
SELECT platform, COUNT(*) FROM billing_payments
WHERE payment_type = 'assessment_fee' GROUP BY 1;

-- 3. Branch identities resolve to real customers
SELECT COUNT(*) FROM core_users u
WHERE u.customer_id IN (SELECT developer_identity FROM attr_branch_user_data);
```

## Still outstanding in the dashboard

The `?platform=web|app` query parameter on `/overview/kpis`, `/overview/today`
and `/overview/hourly-fees` still uses the old `comms_firebase_logs` inference
(`app/services/_sql/platform.py`). Those endpoints report the same false split this
document describes. They were left unchanged because the toggle drives several
pages; they should either move to `billing_payments.platform` or be removed once
the upstream writes land.

One latent bug there regardless: the web filter uses
`phone_number NOT IN (SELECT phone_number FROM comms_firebase_logs)`. That
column has no NULLs today, but a single NULL would make the predicate NULL for
every row and silently report **zero** web volume everywhere. `NOT EXISTS` is
immune.
