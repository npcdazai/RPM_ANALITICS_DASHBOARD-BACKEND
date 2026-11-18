# Total Applications Export — Complete Implementation Spec

**Audience:** another Claude session that must reproduce, port, or re-implement this export so that **the filters behave identically and the output file is byte-for-byte equivalent** to the current production report.

**Source of truth in this repo:**

| Concern | Location |
|---|---|
| HTTP route | `app/api/v1/endpoints/user_export.py` |
| All logic | `app/services/user_export_service.py` (class `UserExportService`) |
| Main entry point | `UserExportService.export_users_to_xlsx()` — lines 1293–1809 |
| Legacy duplicate — **do not use** | `app/services/export.py` |

Everything below is derived from reading that code. Where behavior is surprising, it is called out as **[QUIRK]** — quirks must be preserved to keep output identical, even where they look like bugs. Genuine defects are listed separately at the end under "Known Defects".

---

## 1. What this report is

An XLSX download of **loan applications**, one row per application, enriched from four MongoDB collections. Despite living under a route called `/export/users/...` and being produced by a class called `UserExportService`, **the report is application-grained, not user-grained**. A borrower who applied three times produces three rows.

The name comes from the download filename, set in `user_export.py:98`:

```python
export_type = "Total_Application_Report"
```

### HTTP contract

```
GET /export/users/xlsx
```

Full path depends on `settings.API_V1_PREFIX` (default `/api-api/v1`), so typically:
`GET /api-api/v1/export/users/xlsx`

**Auth:** `Depends(require_permission(Permission.GENERATE_REPORTS))`
(The docstring in the file claims "Permissions Required: None (Public access)" — that text is stale and wrong. The guard is real.)

**Response:** `StreamingResponse`

```python
media_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
headers = {
    "Content-Disposition": f"attachment; filename={filename}",
    "Access-Control-Expose-Headers": "Content-Disposition",
}
```

**Filename rule** (`user_export.py:94-102`):

```python
now = datetime.utcnow()
date_str = now.strftime("%d-%b-%Y")          # e.g. 31-Oct-2025

export_type = "Total_Application_Report"
if role:                                      # role query param present
    export_type = role.value.title() if hasattr(role, 'value') else str(role).title()

filename = f"{export_type}_{date_str}.xlsx"   # Total_Application_Report_31-Oct-2025.xlsx
```

So the "Total Applications" name only applies when `role` is **not** supplied. Passing `role=borrower` yields `Borrower_31-Oct-2025.xlsx` with otherwise identical content.

---

## 2. Data model

Four collections, accessed directly via `get_database()` (raw Motor, **not** through the repository layer, despite repositories being instantiated in `__init__`).

### `loan_workflows` — the driving collection

The report iterates this. Fields read:

| Field | Use |
|---|---|
| `_id` | pagination cursor tiebreak |
| `user_id` | **stored as a string**, joins to `users._id` |
| `application_id` | row identity; joins to `kyc` / `loans` |
| `current_step` | status fallback |
| `overall_status` | primary status source |
| `utm_parameters` | `.utm_source`, `.utm_extsource`, `.timestamp` |
| `rejected_by` | column 29 |
| `created_at` | **sort key, pagination cursor, and the report's "Application date"** |
| `updated_at` | projected, unused |
| `applicant_from` | projected as `{"$ifNull": ["$applicant_from", "OG"]}` |
| `lender_id` | joins to `lenders._id` |
| `assessment_fee_platform`, `platform`, `platform_changed`, `signup_platform` | columns 32–34 |

### `users`

`_id`, `phone_number`, `email`, `customer_id`, `role`, `status`, `created_at`, `personal_details`.
**[QUIRK]** `_id` may be either `ObjectId` or a raw string, so the lookup does `{"$or": [{"_id": {"$in": obj_ids}}, {"_id": {"$in": user_ids}}]}`. Docs are then validated into the `User` Pydantic model; **rows that fail validation are silently dropped** (bare `except: continue`).

### `kyc`

`user_id`, `application_id`, `personal_details`, `address_verification`, `employment_details`, `status`, `kyc_status`, `processing_fee_paid`, `assessment_fee_confirmed`, `assessment_fee_status`, `processing_fee_paid_at`, `lender_ckyc_number`, `lender_loan_account_number`, `created_at`, `updated_at`.

### `loans`

`borrower_id`, `user_id`, `application_id`, `application_date`, `status`, `created_at`, `loan_terms`, `bank_account`, `disbursement`, `due_date`.
**[QUIRK]** The borrower FK is inconsistent — could be `borrower_id` or `user_id`, `ObjectId` or string. The query ORs all four combinations.

### `lenders`

`_id`, `business_details.business_name`.

---

## 3. Query parameters (exact semantics)

```python
role:                 Optional[UserRole]  = None
application_status:   Optional[str]       = None
assessment_fee_paid:  Optional[str]       = None
start_date:           Optional[datetime]  = None
end_date:             Optional[datetime]  = None
applicant_from:       Optional[str]       = None
lender_id:            Optional[str]       = None
```

> The endpoint declares these as plain `Optional[str]`, but the service normalizes them through `_normalize_multi_filter_values()`, which accepts comma-separated strings and list-likes. So `?application_status=disbursed,rejected` works.

### 3.1 `role` — **applies a default that is easy to miss**

`export_users_to_xlsx` lines 1485–1490:

```python
if role_filter:
    if user.role != role_filter.value:
        continue
else:
    if user.role != "borrower":      # <-- DEFAULT
        continue
```

**With no `role` param, the export silently restricts to `borrower` users only.** This is intended behavior and must be preserved.

### 3.2 `application_status` — two-stage filter

Values are lowercased/trimmed/deduped by `_normalize_multi_filter_values()`.

**Stage A — prefilter** (`_get_user_ids_by_application_status`, lines 423–499) resolves values to a `user_id` set:

| Value | Query |
|---|---|
| `disbursed` | `loan_workflows: {overall_status: "completed"}` |
| `rejected` | `loan_workflows: {overall_status: {$in: ["rejected","failed"]}}` **plus** `kyc: {$or: [{status:"rejected"},{kyc_status:"rejected"}]}` |
| `ready for disbursement` / `ready_for_disbursement` | `loan_workflows: {current_step: {$regex:"^disbursement$", $options:"i"}}` |
| `credit_queue` | `loan_workflows: {current_step: {$regex:"^credit_queue$", $options:"i"}}` |
| `assessment_fee_paid` | **skipped here** — handled in stage B only |
| anything else | `loan_workflows: {current_step: {$regex:"^<value>$", $options:"i"}}` |

All workflow queries get `created_at` bounded by `start_date`/`end_date` via the `_with_dates()` helper.
**[QUIRK]** The `kyc` query inside the `rejected` branch is **deliberately not** date-bounded — commented in-code as intentional, because `kyc.created_at` can differ from the workflow's. This means `rejected` scans the whole `kyc` collection.

If the prefilter returns empty → **return a header-only workbook immediately** (lines 1317–1322).

Then, if a date range was given, intersect against users having an in-range workflow (lines 1328–1347), to keep the `$in` bounded:

```python
async for row in db["loan_workflows"].aggregate([
    {"$match": {"created_at": date_q}},
    {"$group": {"_id": "$user_id"}},
]):
    in_range_user_ids.add(str(row["_id"]))
allowed_user_ids_set &= in_range_user_ids
```

Empty after intersection → header-only workbook again.

**Stage B — post-filter**, per row, after `application_status` is derived (line 1594):

```python
if status_match_values and str(application_status).lower().strip() not in status_match_values:
    continue
```

where `status_match_values = {v for v in status_filter_values if v != "assessment_fee_paid"}`.

**Both stages must run.** Stage A only narrows the scan; Stage B is what actually guarantees correctness, because the derived status (section 5.1) is not a stored field.

**Special value `assessment_fee_paid`:** passing it in `application_status` acts as a boolean gate (line 1604):

```python
if assessment_fee_from_status_filter and assessment_fee_paid != "Yes":
    continue
```

### 3.3 `assessment_fee_paid` — independent filter

Normalized, then narrowed to `{"yes","no"}` only (line 1367). Applied at line 1608:

```python
if assessment_fee_paid_filter_set and assessment_fee_paid.lower() not in assessment_fee_paid_filter_set:
    continue
```

### 3.4 `start_date` / `end_date` — applied in **three** places

1. In the prefilter queries (`_with_dates`).
2. In the workflow pagination query itself (`created_at: {$gte, $lte}`).
3. Again per row against `application_date` (lines 1563–1567):

```python
if (start_date or end_date) and isinstance(application_date, datetime):
    if start_date and application_date < start_date: continue
    if end_date   and application_date > end_date:   continue
```

Inclusive on both ends. `application_date` is `wf.created_at` (falling back to `user.created_at`), so #3 is normally redundant with #2 — but it catches the fallback case.

**Timezone:** filtering is done on **raw UTC** values. IST conversion happens only at render time. Do not shift the filter bounds.

### 3.5 `applicant_from`

Lines 1479–1482:

```python
wf_applicant_from = wf.get("applicant_from")
if applicant_from is not None and applicant_from.lower() != "all":
    if wf_applicant_from != applicant_from:
        continue
```

Case-**sensitive** exact match against the workflow field (which defaults to `"OG"` via `$ifNull`). The literal string `"all"` (any case) disables the filter. Typical values: `OG`, `HB`.

### 3.6 `lender_id`

Pushed straight into the workflow query as `{"lender_id": lender_id}` — exact string match, no ObjectId coercion.

---

## 4. Algorithm

```
export_users_to_xlsx(filters)
│
├─ 1. Normalize application_status + assessment_fee_paid into lowercase token lists
│
├─ 2. If status prefilter present (excluding "assessment_fee_paid"):
│       allowed_user_ids_set = _get_user_ids_by_application_status(...)
│       if empty            -> return header-only workbook
│       if date range given -> intersect with users having in-range workflows
│       if empty            -> return header-only workbook
│
├─ 3. Decide counting strategy for reapply_counter:
│       lazy = bool(allowed_user_ids_set is not None or start_date or end_date or lender_id)
│       if not lazy: total_apps_by_user = _count_unique_applications_per_user(db, None)   # whole collection
│
├─ 4. Open streaming XlsxWriter workbook, write header row at row 0
│
├─ 5. LOOP: keyset-paginate loan_workflows, 5000 at a time,
│           sorted (created_at DESC, _id DESC)
│    │
│    ├─ advance cursor from last doc of the page
│    ├─ collect distinct user_ids / application_ids / lender_ids for the page
│    ├─ asyncio.gather 5 bulk lookups (users, lenders, kyc-by-app, loans-by-app, latest-kyc)
│    ├─ if lazy: count applications for any not-yet-counted user_ids in this page
│    ├─ build repeat_counter map from ALL loans of these users (sorted created_at ASC)
│    │
│    ├─ for each workflow in page order:
│    │     skip if no user_id, or user not found
│    │     apply applicant_from filter
│    │     apply role filter (defaults to borrower)
│    │     resolve kyc_record / loan_record  (per-app, else latest-kyc fallback)
│    │     dedupe on (user_id, application_id)
│    │     compute reapply_counter / repeat_counter
│    │     derive ~40 fields
│    │     apply date post-filter
│    │     derive application_status  -> apply status post-filter
│    │     derive assessment_fee_paid -> apply fee filters
│    │     append formatted row
│    │
│    └─ flush batch via asyncio.to_thread(_write_xlsx_rows, ...)
│
└─ 6. await asyncio.to_thread(wb.close); out.seek(0); return BytesIO
```

### Ordering guarantee

Rows appear in **`loan_workflows.created_at` DESC, `_id` DESC** order — newest application first. Sr No (column 1) is assigned sequentially **after** all filtering, so it is always a dense `1..N`.

### Pagination — keyset, not skip/offset

```python
conditions.append({
    "$or": [
        {"created_at": {"$lt": last_created_at}},
        {"created_at": last_created_at, "_id": {"$lt": last_id}},
    ]
})
```

Required index: `{created_at: -1, _id: -1}` on `loan_workflows`.

### Deduplication

```python
if application_id != "N/A":
    s = seen_apps_by_user.setdefault(user_id, set())
    if application_id in s:
        continue
    s.add(application_id)
```

**[QUIRK]** Workflows with **no** `application_id` are never deduped — every such workflow emits its own row with `Application ID = "N/A"`.

---

## 5. Field derivation rules

### 5.1 `application_status` — 5-step fallback chain (lines 1570–1591)

Not a stored field. Resolve in exactly this order, stopping at the first hit:

```python
application_status = "N/A"

# 1. workflow.overall_status, mapped
if workflow_overall_status != "N/A":
    s = str(workflow_overall_status).lower()
    if s == "completed":                 application_status = "disbursed"
    elif s in ["rejected", "failed"]:    application_status = "rejected"

# 2. workflow.current_step
if application_status == "N/A" and workflow_current_step != "N/A":
    application_status = "ready_for_disbursement" if str(workflow_current_step).lower() == "disbursement" \
                         else workflow_current_step

# 3. loan.status
if application_status == "N/A" and loan_record and loan_record.get("status"):
    application_status = str(loan_record["status"])

# 4. kyc.status or kyc.kyc_status
if application_status == "N/A" and kyc_record:
    ks = kyc_record.get("status") or kyc_record.get("kyc_status")
    if ks: application_status = str(ks)

# 5. user.status
if application_status == "N/A":
    application_status = user.status.value
```

**[QUIRK]** `overall_status` values other than `completed`/`rejected`/`failed` (e.g. `in_progress`) do **not** set the status — they fall through to step 2.

At render time it is cosmetically transformed: `str(app_status).replace("_", " ").title()` → `ready_for_disbursement` becomes `Ready For Disbursement`. **The status post-filter compares against the pre-transform value.**

### 5.2 `assessment_fee_paid` — "Yes" if ANY of five signals (line 1599)

```python
assessment_fee_paid = "No"
if kyc_record:
    if (kyc_record.get("processing_fee_paid", False)
        or kyc_record.get("assessment_fee_confirmed", False)
        or kyc_record.get("assessment_fee_status") == "paid"
        or kyc_record.get("processing_fee_paid") == "paid"
        or kyc_record.get("processing_fee_paid_at", None) is not None):
        assessment_fee_paid = "Yes"
```

### 5.3 `reapply_counter` — the per-borrower application tally

Counting aggregation (`_count_unique_applications_per_user`, lines 1270–1290):

```python
pipeline = [
    {"$match": match},                                    # {} or {"user_id": {"$in": [...]}}
    {"$match": {"application_id": {"$nin": [None, ""]}}},
    {"$group": {"_id": {"user_id": "$user_id", "app_id": "$application_id"}}},  # unique pairs
    {"$group": {"_id": "$_id.user_id", "total": {"$sum": 1}}},
]
# allowDiskUse=True
```

Two invocation strategies (lines 1352–1358, 1424–1430):

- **Unfiltered full export** → one collection-wide aggregation up front.
- **Any filter present** (`allowed_user_ids_set`, `start_date`, `end_date`, or `lender_id`) → `lazy_count_apps = True`; count per batch for only the users seen, tracked in `counted_user_ids` so nobody is counted twice.

The count is **always over the whole collection for that user** — it is not narrowed by the date range. So a user with 5 lifetime applications shows `total = 5` even in a one-week export.

Then inverted so oldest = 1, newest = N (lines 1509–1511):

```python
seen_count_by_user[user_id] = seen_count_by_user.get(user_id, 0) + 1
total = total_apps_by_user.get(user_id, seen_count_by_user[user_id])   # safe fallback
reapply_counter = max(1, total - seen_count_by_user[user_id] + 1)
```

Because iteration is newest-first, the first row seen for a user gets `total`, the next `total-1`, and so on.

### 5.4 `repeat_counter` — closed loans before this application

Built per batch (lines 1435–1466). Fetches **all** loans for the page's users, sorts ascending by `created_at`, and walks forward carrying a running count of `status == "closed"`:

```python
for loan in user_loans:                       # ASC by created_at
    repeat_counter_by_application[app_id] = closed_count
    if str(loan.get("status", "")).lower() == "closed":
        closed_count += 1
closed_count_by_user[uid] = closed_count
```

Lookup falls back to the user's total closed count when the application has no loan:

```python
repeat_counter = repeat_counter_by_application.get(application_id,
                                                   closed_count_by_user.get(user_id, 0))
```

**[QUIRK]** `repeat_counter_by_application` is keyed by `application_id` **only**, not `(user_id, application_id)` — a collision across users would cross-contaminate. Also `closed_count_by_user` is only defined inside `if user_ids:`; it would `NameError` on an empty page, but an empty page breaks the loop earlier so it is unreachable in practice.

### 5.5 Identity fields — KYC first, user record second

```python
customer_name = kyc.personal_details.full_name  or user.personal_details.full_name  or "N/A"
pan_number    = kyc.personal_details.pan_number or user.personal_details.pan_number or "N/A"
date_of_birth = kyc.personal_details.date_of_birth or user.personal_details.date_of_birth or "N/A"
```

**[QUIRK] The two DOB paths use different formats.** From KYC: `"%Y-%m-%d"`. From the user fallback: `"%d-%m-%Y"`. Preserve both.

`kyc_record` resolution order: exact `(user_id, application_id)` match, else the user's latest KYC by `created_at` DESC.

### 5.6 `age`

Computed from whichever DOB string was produced, trying both formats:

```python
for fmt in ("%Y-%m-%d", "%d-%m-%Y"):
    try:
        dob_date = datetime.strptime(date_of_birth, fmt); break
    except ValueError: pass

today = datetime.utcnow()
age = str(today.year - dob_date.year - ((today.month, today.day) < (dob_date.month, dob_date.day)))
```

### 5.7 Loan fields (only when a `loan_record` exists)

```python
loan_status -> ln_status  only if in ["active", "overdue", "closed"]  else "N/A"

principal_amount -> f"₹{float(pa):,.2f}"
interest_amount  -> f"₹{float(ia):,.2f}"
processing_fee   -> f"₹{float(pf):,.2f}"

interest_rate    -> r = float(ir)
                    f"{(r*12):.2f}%" if r < 10 else f"{r:.2f}%"    # [QUIRK] monthly→annual heuristic

tenure           -> f"{int(tenure_days)} days"    if tenure_days present
                    else f"{int(tenure_months)} months"

bank_account_number / bank_name:
    from loan.bank_account.{account_number,bank_name}
    if still "N/A", fall back to loan.disbursement.{account_number,bank_name}

due_date -> only rendered if loan_status in ["active","overdue","closed","ready_for_disbursement"]
```

Every numeric conversion is wrapped in `try/except` falling back to `str(value)`.

### 5.8 Address & employment (KYC only, no user fallback)

```python
pincode = kyc.address_verification.pincode
state   = kyc.address_verification.state
current_address = ", ".join(filter(None, [address_line1, address_line2, city, state]))
# [QUIRK] state appears twice in the sheet: its own column AND the tail of current_address

employment_type = kyc.employment_details.employment_type
company_name    = kyc.employment_details.company_name or kyc.employment_details.employer_name
```

### 5.9 Lender & UTM

```python
lender_name     = lenders_by_id.get(str(wf["lender_id"]))   # lenders.business_details.business_name
ckyc_no         = kyc.lender_ckyc_number
lender_loan_id  = kyc.lender_loan_account_number
rejected_by     = wf.rejected_by or "N/A"
sourcing_source = wf.utm_parameters.utm_source
external_source = wf.utm_parameters.utm_extsource
timestamp       = wf.utm_parameters.timestamp
```

### 5.10 Date/number formatting at render time (`_format_row_for_xlsx`)

| Field | Rule |
|---|---|
| `application_date` | `+5:30` then `"%m/%d/%Y"` |
| `timestamp` | `+5:30` then `"%m/%d/%Y %H:%M"`; ISO strings parsed after stripping trailing `Z`; unparseable → passed through raw |
| `due_date` | `"%m/%d/%Y %H:%M"` — **[QUIRK] no IST offset applied** |
| `assessment_fee_paid_at` | `+5:30` then `"%d-%m-%Y"` — computed earlier, in the row loop |
| `mobile_number` | strip `+` and `-`; empty result → `"N/A"` |
| `application_status` | `.replace("_", " ").title()` |

IST is a hardcoded `timedelta(hours=5, minutes=30)`; no `pytz`/`zoneinfo` is used.

---

## 6. Output specification

Sheet name: **`User Data`**. Header at row 0. 40 columns.

| # | Header | Source |
|---|---|---|
| 1 | Sr No | sequential, post-filter, 1-based |
| 2 | Cust ID | `users.customer_id` |
| 3 | Application ID | `loan_workflows.application_id` |
| 4 | Reapply Counter | derived (§5.3) |
| 5 | Repeat Counter | derived (§5.4) |
| 6 | Application date | `loan_workflows.created_at` → IST `%m/%d/%Y` |
| 7 | Customer Name | KYC → user |
| 8 | DOB | KYC `%Y-%m-%d` / user `%d-%m-%Y` |
| 9 | Mobile No. | `users.phone_number`, stripped |
| 10 | Email ID | `users.email` |
| 11 | Age | derived from DOB |
| 12 | Pan No. | KYC → user |
| 13 | Application status | derived chain (§5.1), Title Cased |
| 14 | Loan status | `loans.status` if active/overdue/closed |
| 15 | Assessment fess Paid Y/N | `"Yes"`/`"No"` (§5.2) — **header typo `fess` is intentional** |
| 16 | Bank Account Number | loan bank_account → disbursement |
| 17 | Bank Name | loan bank_account → disbursement |
| 18 | Loan Amount | `₹{:,.2f}` |
| 19 | Interest Rate | `{:.2f}%`, ×12 if < 10 |
| 20 | Interest Amount | `₹{:,.2f}` |
| 21 | Loan Tenure | `"N days"` or `"N months"` |
| 22 | Pincode | KYC address_verification |
| 23 | State | KYC address_verification |
| 24 | Current Address | joined address parts |
| 25 | Employment Type | KYC employment_details |
| 26 | Company Name | `company_name` → `employer_name` |
| 27 | CKYC NO | `kyc.lender_ckyc_number` |
| 28 | Lender Loan Number | `kyc.lender_loan_account_number` |
| 29 | Rejected By | `loan_workflows.rejected_by` |
| 30 | Sourcing Source | `utm_parameters.utm_source` |
| 31 | External Source | `utm_parameters.utm_extsource` |
| 32 | Assessment Fee Platform | `loan_workflows.assessment_fee_platform` |
| 33 | Signup Platform | `loan_workflows.signup_platform` |
| 34 | Platform Changed | `loan_workflows.platform_changed` (bool, default `False`) |
| 35 | Timestamp | `utm_parameters.timestamp` → IST `%m/%d/%Y %H:%M` |
| 36 | Processing Fee | `₹{:,.2f}` |
| 37 | Due Date | `%m/%d/%Y %H:%M`, no IST shift |
| 38 | Assessment Fee Date | `kyc.processing_fee_paid_at` → IST `%d-%m-%Y` |
| 39 | Applicant From | `loan_workflows.applicant_from` (`$ifNull` → `"OG"`) |
| 40 | Lender | `lenders.business_details.business_name` |

Missing values are the **string** `"N/A"`, never blank/null — except columns 14 and 39, whose `.get()` calls have no default and can emit `None` (rendered as an empty cell). Preserve that asymmetry.

**Header constant, verbatim:**

```python
XLSX_HEADERS = [
    "Sr No", "Cust ID", "Application ID", "Reapply Counter", "Repeat Counter", "Application date", "Customer Name", "DOB",
    "Mobile No.", "Email ID", "Age", "Pan No.", "Application status", "Loan status",
    "Assessment fess Paid Y/N", "Bank Account Number", "Bank Name", "Loan Amount",
    "Interest Rate", "Interest Amount", "Loan Tenure", "Pincode", "State",
    "Current Address", "Employment Type", "Company Name", "CKYC NO", "Lender Loan Number", "Rejected By", "Sourcing Source",
    "External Source", "Assessment Fee Platform", "Signup Platform", "Platform Changed", "Timestamp", "Processing Fee", "Due Date", "Assessment Fee Date", "Applicant From", "Lender"
]
```

---

## 7. Performance constraints — must be preserved

These are deliberate and load-bearing at production volume.

| Constraint | Implementation |
|---|---|
| **No `skip`/`offset`** | keyset pagination on `(created_at, _id)` |
| **No 16 MB BSON overflow** | every `$in` chunked at `IN_QUERY_CHUNK = 5000` |
| **Bounded RAM** | `xlsxwriter.Workbook(target, {"constant_memory": True})` — streams to temp files |
| **Event loop not blocked** | row serialization and `wb.close()` run under `asyncio.to_thread` |
| **Parallel enrichment** | 5 lookups per page via `asyncio.gather` |
| **Batch size** | `WF_BATCH_SIZE = 5000`, `USER_BATCH_SIZE = 5000` |
| **Lazy counting** | whole-collection aggregation avoided whenever any filter is present |

Serialization is sequential per batch by design — the comment at line 1796 notes the workbook must never be touched from two threads at once.

**Required indexes:**
- `loan_workflows`: `{created_at: -1, _id: -1}`, `{user_id: 1}`, `{application_id: 1}`, `{lender_id: 1}`, `{overall_status: 1}`, `{current_step: 1}`
- `kyc`: `{user_id: 1, application_id: 1}`, `{user_id: 1, created_at: -1}`
- `loans`: `{borrower_id: 1, created_at: 1}`, `{application_id: 1}`

---

## 8. Reference implementation

Reproduce these members of `UserExportService` exactly. Class constants:

```python
USER_BATCH_SIZE = 5000
IN_QUERY_CHUNK  = 5000
```

### 8.1 `_normalize_multi_filter_values` (static)

```python
@staticmethod
def _normalize_multi_filter_values(raw_value):
    """Normalize single/multi-select query values into unique lowercase tokens."""
    if raw_value is None:
        return []
    if isinstance(raw_value, str):
        candidates = raw_value.split(",")
    elif isinstance(raw_value, (list, tuple, set)):
        candidates = []
        for item in raw_value:
            if item is None:
                continue
            candidates.extend(str(item).split(","))
    else:
        candidates = [str(raw_value)]

    out, seen = [], set()
    for value in candidates:
        normalized = str(value).lower().strip()
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        out.append(normalized)
    return out
```

### 8.2 `_fetch_workflows_page_by_created_desc`

```python
async def _fetch_workflows_page_by_created_desc(
    self, db, last_created_at, last_id, limit,
    allowed_user_ids_set=None, lender_id=None, start_date=None, end_date=None,
):
    wf_collection = db["loan_workflows"]
    query, conditions = {}, []

    if start_date or end_date:
        created_range = {}
        if start_date: created_range["$gte"] = start_date
        if end_date:   created_range["$lte"] = end_date
        conditions.append({"created_at": created_range})

    if last_created_at and last_id:
        conditions.append({"$or": [
            {"created_at": {"$lt": last_created_at}},
            {"created_at": last_created_at, "_id": {"$lt": last_id}},
        ]})

    if len(conditions) == 1:
        query.update(conditions[0])
    elif conditions:
        query["$and"] = conditions

    if allowed_user_ids_set is not None:
        query["user_id"] = {"$in": list(allowed_user_ids_set)}
    if lender_id:
        query["lender_id"] = lender_id

    cursor = wf_collection.find(query, {
        "_id": 1, "user_id": 1, "application_id": 1, "current_step": 1,
        "overall_status": 1, "utm_parameters": 1, "rejected_by": 1,
        "created_at": 1, "updated_at": 1,
        "applicant_from": {"$ifNull": ["$applicant_from", "OG"]},
        "lender_id": 1, "assessment_fee_platform": 1, "platform": 1,
        "platform_changed": 1, "signup_platform": 1,
    }).sort([("created_at", -1), ("_id", -1)]).limit(limit)

    return await cursor.to_list(length=limit)
```

### 8.3 Bulk enrichment helpers

```python
KYC_PROJECTION = {
    "user_id": 1, "application_id": 1, "personal_details": 1,
    "address_verification": 1, "employment_details": 1,
    "status": 1, "kyc_status": 1, "processing_fee_paid": 1,
    "assessment_fee_confirmed": 1, "assessment_fee_status": 1,
    "processing_fee_paid_at": 1, "lender_ckyc_number": 1,
    "lender_loan_account_number": 1, "created_at": 1, "updated_at": 1,
}


async def _bulk_fetch_latest_kyc_by_user_ids(self, db, user_ids):
    """Latest KYC per user_id. Fallback when application_id is missing."""
    out = {}
    if not user_ids:
        return out
    for i in range(0, len(user_ids), self.IN_QUERY_CHUNK):
        chunk = user_ids[i:i + self.IN_QUERY_CHUNK]
        cursor = db["kyc"].find({"user_id": {"$in": chunk}},
                                KYC_PROJECTION).sort("created_at", -1)
        async for k in cursor:
            uid = k.get("user_id")
            if not uid:
                continue
            uid_str = str(uid)
            if uid_str not in out:      # first == latest, sort is DESC
                out[uid_str] = k
    return out


async def _bulk_fetch_users_by_ids(self, db, user_ids):
    out = {}
    obj_ids = []
    for uid in user_ids:
        try:
            obj_ids.append(ObjectId(uid))
        except Exception:
            pass

    cursor = db["users"].find(
        {"$or": [{"_id": {"$in": obj_ids}}, {"_id": {"$in": user_ids}}]},
        {"_id": 1, "phone_number": 1, "email": 1, "customer_id": 1,
         "role": 1, "status": 1, "created_at": 1, "personal_details": 1},
    )
    for doc in await cursor.to_list(length=None):
        doc = self.user_repository._convert_objectid_to_string(doc)
        try:
            u = User.model_validate(doc)
            out[str(u.id)] = u
        except Exception:
            continue          # invalid users silently dropped
    return out


async def _bulk_fetch_lenders_by_ids(self, db, lender_ids):
    out = {}
    obj_ids = []
    for lid in lender_ids:
        try:
            obj_ids.append(ObjectId(lid))
        except Exception:
            pass
    if not obj_ids:
        return out
    cursor = db["lenders"].find({"_id": {"$in": obj_ids}},
                                {"_id": 1, "business_details.business_name": 1})
    for doc in await cursor.to_list(length=None):
        name = (doc.get("business_details") or {}).get("business_name")
        out[str(doc["_id"])] = name or "N/A"
    return out


async def _bulk_fetch_kyc_by_user_and_app(self, db, user_ids, application_ids):
    """Latest KYC per (user_id, application_id)."""
    out = {}
    if not user_ids or not application_ids:
        return out
    cursor = db["kyc"].find(
        {"user_id": {"$in": user_ids}, "application_id": {"$in": application_ids}},
        KYC_PROJECTION,
    ).sort("created_at", -1)
    async for k in cursor:
        uid, aid = k.get("user_id"), k.get("application_id")
        if not uid or not aid:
            continue
        key = (str(uid), str(aid))
        if key not in out:
            out[key] = k
    return out


async def _bulk_fetch_loans_by_user_and_app(self, db, user_ids, application_ids):
    """Latest loan per (user_id, application_id)."""
    out = {}
    if not user_ids or not application_ids:
        return out

    borrower_ids_objectid = []
    for uid in user_ids:
        try:
            borrower_ids_objectid.append(ObjectId(uid))
        except Exception:
            pass

    cursor = db["loans"].find(
        {
            "application_id": {"$in": application_ids},
            "$or": [                                   # FK shape is inconsistent
                {"borrower_id": {"$in": borrower_ids_objectid}},
                {"borrower_id": {"$in": user_ids}},
                {"user_id": {"$in": borrower_ids_objectid}},
                {"user_id": {"$in": user_ids}},
            ],
        },
        {"borrower_id": 1, "user_id": 1, "application_id": 1, "application_date": 1,
         "status": 1, "created_at": 1, "loan_terms": 1, "bank_account": 1,
         "disbursement": 1, "due_date": 1},
    ).sort("created_at", -1)

    async for loan in cursor:
        uid = loan.get("borrower_id") or loan.get("user_id")
        app_id = loan.get("application_id")
        if not uid or not app_id:
            continue
        key = (str(uid), str(app_id))
        if key not in out:
            out[key] = loan
    return out
```

### 8.4 `_get_user_ids_by_application_status`

```python
async def _get_user_ids_by_application_status(
    self, db, application_status_filter, start_date=None, end_date=None, applicant_from=None,
):
    filter_values = self._normalize_multi_filter_values(application_status_filter)
    if not filter_values:
        return []

    matching_user_ids = set()
    workflow_collection = db["loan_workflows"]

    created_range = {}
    if start_date: created_range["$gte"] = start_date
    if end_date:   created_range["$lte"] = end_date

    def _with_dates(q):
        if created_range:
            q = dict(q)
            q["created_at"] = created_range
        return q

    for filter_value in filter_values:
        if filter_value == "assessment_fee_paid":
            continue

        if filter_value == "disbursed":
            q = _with_dates({"overall_status": "completed"})
            async for wf in workflow_collection.find(q, {"user_id": 1}):
                if wf.get("user_id"): matching_user_ids.add(str(wf["user_id"]))

        elif filter_value == "rejected":
            q = _with_dates({"overall_status": {"$in": ["rejected", "failed"]}})
            async for wf in workflow_collection.find(q, {"user_id": 1}):
                if wf.get("user_id"): matching_user_ids.add(str(wf["user_id"]))

            # INTENTIONALLY not date-bounded: kyc.created_at may differ from the
            # workflow's, and bounding here would drop qualifying users.
            kyc_query = {"$or": [{"status": "rejected"}, {"kyc_status": "rejected"}]}
            async for kyc in db["kyc"].find(kyc_query, {"user_id": 1}):
                if kyc.get("user_id"): matching_user_ids.add(str(kyc["user_id"]))

        elif filter_value in ("ready for disbursement", "ready_for_disbursement"):
            q = _with_dates({"current_step": {"$regex": "^disbursement$", "$options": "i"}})
            async for wf in workflow_collection.find(q, {"user_id": 1}):
                if wf.get("user_id"): matching_user_ids.add(str(wf["user_id"]))

        elif filter_value == "credit_queue":
            q = _with_dates({"current_step": {"$regex": "^credit_queue$", "$options": "i"}})
            async for wf in workflow_collection.find(q, {"user_id": 1}):
                if wf.get("user_id"): matching_user_ids.add(str(wf["user_id"]))

        else:
            q = _with_dates({"current_step": {"$regex": f"^{filter_value}$", "$options": "i"}})
            async for wf in workflow_collection.find(q, {"user_id": 1}):
                if wf.get("user_id"): matching_user_ids.add(str(wf["user_id"]))

    return list(matching_user_ids)
```

### 8.5 `_count_unique_applications_per_user`

```python
async def _count_unique_applications_per_user(self, db, allowed_user_ids_set=None):
    match = {}
    if allowed_user_ids_set is not None:
        match["user_id"] = {"$in": list(allowed_user_ids_set)}

    pipeline = [
        {"$match": match},
        {"$match": {"application_id": {"$nin": [None, ""]}}},
        {"$group": {"_id": {"user_id": "$user_id", "app_id": "$application_id"}}},
        {"$group": {"_id": "$_id.user_id", "total": {"$sum": 1}}},
    ]

    out = {}
    async for row in db["loan_workflows"].aggregate(pipeline, allowDiskUse=True):
        out[str(row["_id"])] = int(row.get("total", 0))
    return out
```

### 8.6 Workbook helpers

```python
def _init_writeonly_workbook(self):
    """openpyxl path — used ONLY for the empty-result short circuit."""
    wb = Workbook(write_only=True)
    ws = wb.create_sheet("User Data")
    ws.append(self.XLSX_HEADERS)
    return wb, ws


def _init_xlsxwriter_workbook(self, target):
    """constant_memory streams rows through temp files with bounded RAM;
    ~2x faster than openpyxl write-only at this volume."""
    wb = xlsxwriter.Workbook(target, {"constant_memory": True})
    ws = wb.add_worksheet("User Data")
    ws.write_row(0, 0, self.XLSX_HEADERS)
    return wb, ws


@staticmethod
def _write_xlsx_rows(ws, start_row, rows):
    """Synchronous; call via asyncio.to_thread."""
    for offset, values in enumerate(rows):
        safe = [v if isinstance(v, (str, int, float, bool)) or v is None else str(v)
                for v in values]
        ws.write_row(start_row + offset, 0, safe)
```

### 8.7 `_format_row_for_xlsx`

```python
def _format_row_for_xlsx(self, idx, user_data):
    app_date_str = "N/A"
    if user_data.get("application_date"):
        app_date = user_data["application_date"]
        if isinstance(app_date, datetime):
            app_date_str = (app_date + timedelta(hours=5, minutes=30)).strftime("%m/%d/%Y")
        else:
            app_date_str = str(app_date)

    timestamp_str = "N/A"
    if user_data.get("timestamp"):
        ts = user_data["timestamp"]
        try:
            if isinstance(ts, datetime):
                timestamp_str = (ts + timedelta(hours=5, minutes=30)).strftime("%m/%d/%Y %H:%M")
            elif isinstance(ts, str):
                try:
                    dt = datetime.fromisoformat(ts.rstrip('Z'))
                    timestamp_str = (dt + timedelta(hours=5, minutes=30)).strftime("%m/%d/%Y %H:%M")
                except Exception:
                    timestamp_str = ts
            else:
                timestamp_str = str(ts)
        except Exception:
            timestamp_str = str(ts)

    due_date_str = "N/A"
    if user_data.get("due_date"):
        due_date = user_data["due_date"]
        due_date_str = due_date.strftime("%m/%d/%Y %H:%M") if isinstance(due_date, datetime) else str(due_date)

    mobile_num = user_data.get("mobile_number", "N/A")
    if mobile_num != "N/A" and mobile_num:
        clean_number = mobile_num.replace("+", "").replace("-", "").strip()
        mobile_num = clean_number if clean_number else "N/A"

    app_status = user_data.get("application_status", "N/A")
    if app_status != "N/A":
        app_status = str(app_status).replace("_", " ").title()

    return [
        idx,
        user_data.get("customer_id", "N/A"),
        user_data.get("application_id", "N/A"),
        user_data.get("reapply_counter", "N/A"),
        user_data.get("repeat_counter", "N/A"),
        app_date_str,
        user_data.get("customer_name", "N/A"),
        user_data.get("date_of_birth", "N/A"),
        mobile_num,
        user_data.get("email", "N/A"),
        user_data.get("age", "N/A"),
        user_data.get("pan_number", "N/A"),
        app_status,
        user_data.get("loan_status"),            # no default — may be None
        user_data.get("assessment_fee_paid", "No"),
        user_data.get("bank_account_number", "N/A"),
        user_data.get("bank_name", "N/A"),
        user_data.get("loan_amount", "N/A"),
        user_data.get("interest_rate", "N/A"),
        user_data.get("interest_amount", "N/A"),
        user_data.get("loan_tenure", "N/A"),
        user_data.get("pincode", "N/A"),
        user_data.get("state", "N/A"),
        user_data.get("current_address", "N/A"),
        user_data.get("employment_type", "N/A"),
        user_data.get("company_name", "N/A"),
        user_data.get("ckyc_no", "N/A"),
        user_data.get("lender_loan_id", "N/A"),
        user_data.get("rejected_by", "N/A"),
        user_data.get("sourcing_source", "N/A"),
        user_data.get("external_source", "N/A"),
        user_data.get("assessment_fee_platform", "N/A"),
        user_data.get("signup_platform", "N/A"),
        user_data.get("platform_changed", "N/A"),
        timestamp_str,
        user_data.get("processing_fee", "N/A"),
        due_date_str,
        user_data.get("assessment_fee_paid_at", "N/A"),
        user_data.get("applicant_from"),         # no default — may be None
        user_data.get("lender_name", "N/A"),
    ]
```

### 8.8 Main orchestrator — structure

Full body is `user_export_service.py:1293-1809`; read it directly rather than retyping. Skeleton with the ordering that matters:

```python
async def export_users_to_xlsx(self, role_filter=None, application_status_filter=None,
                               assessment_fee_paid_filter=None, start_date=None,
                               end_date=None, applicant_from=None, lender_id=None) -> BytesIO:
    db = get_database()
    status_filter_values = self._normalize_multi_filter_values(application_status_filter)
    assessment_fee_filter_values = self._normalize_multi_filter_values(assessment_fee_paid_filter)

    allowed_user_ids_set = None
    seen_apps_by_user, seen_count_by_user = {}, {}

    # --- stage A prefilter ---
    status_prefilter_values = [v for v in status_filter_values if v != "assessment_fee_paid"]
    if status_prefilter_values:
        filtered_user_ids = await self._get_user_ids_by_application_status(
            db, status_prefilter_values, start_date, end_date)
        if not filtered_user_ids:
            return self._empty_workbook()
        allowed_user_ids_set = set(filtered_user_ids)

        if start_date or end_date:
            date_q = {}
            if start_date: date_q["$gte"] = start_date
            if end_date:   date_q["$lte"] = end_date
            in_range = set()
            async for row in db["loan_workflows"].aggregate([
                {"$match": {"created_at": date_q}},
                {"$group": {"_id": "$user_id"}},
            ]):
                if row.get("_id"): in_range.add(str(row["_id"]))
            allowed_user_ids_set &= in_range
            if not allowed_user_ids_set:
                return self._empty_workbook()

    # --- counting strategy ---
    total_apps_by_user, counted_user_ids = {}, set()
    lazy_count_apps = bool(allowed_user_ids_set is not None or start_date or end_date or lender_id)
    if not lazy_count_apps:
        total_apps_by_user = await self._count_unique_applications_per_user(db, None)

    out = BytesIO()
    wb, ws = self._init_xlsxwriter_workbook(out)

    written_rows = 0
    status_filter_set = set(status_filter_values)
    assessment_fee_from_status_filter = "assessment_fee_paid" in status_filter_set
    status_match_values = {v for v in status_filter_values if v != "assessment_fee_paid"}
    assessment_fee_paid_filter_set = {v for v in assessment_fee_filter_values if v in {"yes", "no"}}

    last_created_at, last_oid = None, None
    WF_BATCH_SIZE = 5000

    while True:
        workflows = await self._fetch_workflows_page_by_created_desc(
            db=db, last_created_at=last_created_at, last_id=last_oid,
            limit=WF_BATCH_SIZE, allowed_user_ids_set=allowed_user_ids_set,
            lender_id=lender_id, start_date=start_date, end_date=end_date)
        if not workflows:
            break

        last_created_at = workflows[-1].get("created_at")
        last_oid = workflows[-1].get("_id")

        user_ids = list({str(wf["user_id"]) for wf in workflows if wf.get("user_id")})
        application_ids = list({str(wf["application_id"]) for wf in workflows if wf.get("application_id")})
        lender_ids = list({str(wf["lender_id"]) for wf in workflows if wf.get("lender_id")})

        (users_by_id, lenders_by_id, kyc_by_user_app,
         loans_by_user_app, latest_kyc_by_user) = await asyncio.gather(
            self._bulk_fetch_users_by_ids(db, user_ids),
            self._bulk_fetch_lenders_by_ids(db, lender_ids),
            self._bulk_fetch_kyc_by_user_and_app(db, user_ids, application_ids),
            self._bulk_fetch_loans_by_user_and_app(db, user_ids, application_ids),
            self._bulk_fetch_latest_kyc_by_user_ids(db, user_ids),
        )

        if lazy_count_apps:
            uncounted = {uid for uid in user_ids if uid not in counted_user_ids}
            if uncounted:
                total_apps_by_user.update(
                    await self._count_unique_applications_per_user(db, uncounted))
                counted_user_ids.update(uncounted)

        # repeat_counter map — see §5.4 for the exact walk
        repeat_counter_by_application, closed_count_by_user = {}, defaultdict(int)
        if user_ids:
            ...  # verbatim from lines 1435-1466

        batch_rows = []
        for wf in workflows:
            ...  # filters + derivations in the order of §4; see lines 1470-1794
            written_rows += 1
            batch_rows.append(self._format_row_for_xlsx(written_rows, row))

        if batch_rows:
            start_row = written_rows - len(batch_rows) + 1
            await asyncio.to_thread(self._write_xlsx_rows, ws, start_row, batch_rows)

    await asyncio.to_thread(wb.close)
    out.seek(0)
    return out
```

**The order of the per-row filter checks is significant** — a row can be skipped at seven different points, and `written_rows` (Sr No) must only increment for rows that survive all of them:

1. no `user_id` → skip
2. user not found in `users_by_id` → skip
3. `applicant_from` mismatch → skip
4. `role` mismatch (default `borrower`) → skip
5. duplicate `(user_id, application_id)` → skip
6. `application_date` outside range → skip
7. `application_status` not in `status_match_values` → skip
8. `assessment_fee_paid` gate / filter → skip

Note the counters at §5.3 are incremented at step 5 — **before** steps 6–8. This means a filtered-out row still consumes a `seen_count_by_user` slot, so `reapply_counter` values remain anchored to the user's true lifetime sequence rather than being renumbered per export. Preserve this.

---

## 9. Known defects (present in the current code)

Do **not** replicate these; fix them in a port. Listed so you can recognize them.

1. **`GET /export/users/count` and `GET /export/users/preview` always return 500.** Both call `export_service.get_all_users_data(...)` (`user_export.py:148`, `:200`), which does not exist on `UserExportService` — it is defined only on the legacy `app/services/export.py:42`. The `AttributeError` is swallowed by a broad `except Exception` and re-raised as a 500. `UserExportService.get_users_data_for_export()` (line 1849) has the same dangling call.

2. **Those two endpoints have no auth dependency at all.** `/count` (`user_export.py:124-130`) and `/preview` (`:174-181`) declare no `current_user`. `/preview` is designed to return up to 100 rows of full borrower PII — name, DOB, mobile, email, PAN, address, bank account number. Defect #1 is currently the only thing stopping it from serving. **If you fix #1 without adding `Depends(require_permission(...))`, you open a PII leak.**

3. **~460 lines of dead code.** `_iter_user_rows()` (lines 693–1155) has no callers, along with `_fetch_users_page_by_cursor_desc`, `_bulk_fetch_kyc_by_user_ids`, `_bulk_fetch_workflows_by_user_ids`, `_bulk_fetch_loans_by_user_ids`, and `_build_first_loan_and_appids`. These are the superseded user-centric implementation. `app/services/export.py` (794 lines) is a near-duplicate service imported by nothing. Lines 200–248 are a commented-out copy of `_bulk_fetch_latest_kyc_by_user_ids`.

4. **Stale docstrings.** All three endpoint docstrings claim "Permissions Required: None (Public access)", and `user_export.py:77` logs `"Public user initiating user export"`. The XLSX route is in fact permission-guarded.

5. **Unbounded `rejected` prefilter.** The KYC arm scans the whole `kyc` collection regardless of date range (intentional, but a real cost at scale).

6. **`repeat_counter_by_application` keyed by `application_id` alone**, not `(user_id, application_id)` — cross-user collision risk if application IDs are not globally unique.

---

## 10. Verification checklist

To confirm a port produces identical output:

- [ ] Sheet named `User Data`; header row matches `XLSX_HEADERS` exactly, including the `"Assessment fess Paid Y/N"` typo.
- [ ] 40 columns, in the order of §6.
- [ ] Rows ordered `loan_workflows.created_at` DESC, `_id` DESC.
- [ ] Sr No is dense `1..N` over surviving rows only.
- [ ] With no `role` param, only `borrower` users appear.
- [ ] A repeat borrower produces multiple rows; `Reapply Counter` descends from N (newest row) to 1 (oldest).
- [ ] `Application date` and `Timestamp` are IST-shifted; `Due Date` is **not**.
- [ ] `Application status` is Title Cased with underscores replaced.
- [ ] Currency cells are `₹1,234.00`; interest rate is `12.00%` with the ×12 rule for values < 10.
- [ ] Missing values render as the string `N/A`, except columns 14 and 39 which may be blank.
- [ ] `?application_status=disbursed,rejected` (comma-separated) works.
- [ ] `?applicant_from=all` disables that filter; `?applicant_from=OG` is case-sensitive.
- [ ] Empty prefilter result yields a header-only file, not an error.
- [ ] Filename is `Total_Application_Report_<DD-Mon-YYYY>.xlsx` with no `role`, `<Role>_<DD-Mon-YYYY>.xlsx` with one.

---

## 11. Related surface

`UserExportService` is also instantiated by `app/services/background_scheduler.py:80`, which drives a scheduled **CSV-to-S3** export via `export_loan_applications_to_csv()` (line 1812) using `generate_csv()` (1921) and `upload_csv_to_s3()` (1933). That is a **separate pipeline** with a different column set — out of scope for this spec, but be aware it shares the class and will be affected by refactors.
