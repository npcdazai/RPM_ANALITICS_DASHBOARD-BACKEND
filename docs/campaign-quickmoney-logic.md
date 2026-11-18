# Campaign page: logic for the Quick.Money rows

Scope: only these two rows of the Campaign page (`/campaign` in the CMS dashboard):

| Entity chip | Lander column | Source filter |
|---|---|---|
| `QCY` | `Quick.Money` | `entity = 'QCY' AND lender = 'Quick.Money'` |
| `Quick.Money P&L` | `Quick.Money` | `entity = 'Quick.Money P&L' AND lender = 'Quick.Money'` |

Other QCY landers (CP, LP, MMB, Muthoot, SC, Zype, INFUNNEL) and `Quick.Money P&L / INFUNEL` (note the spelling) are different rows. They are out of scope here.

## Code locations

- Backend: `/home/ubuntu/creadyLendingPage/Backend/Cready-Lending-Page_CMS-Backend`
  - Route: `src/routes/v1/campaign.js`. `GET /campaign` is the page data, and `GET /campaign/portal-detail` is the drill-down.
  - Controller: `src/controllers/v1/campaign.controller.js`
  - Service: `src/service/v1/campaign.services.js`. See `getCampaignStats` (around line 258), `getCampaignPortalDetail` (around line 348), and the constants `SPEND_RATE_CASE`, `RPM_RPM_EXCLUDE`, and `buildProviderClause`.
  - DB connection: `src/config/leadops.js`. This is a separate Sequelize connection to the leadops Postgres. It goes through an SSH tunnel that the module opens itself (`src/config/leadopsTunnel.js`) when `LEADOPS_SSH_TUNNEL=true`.
- Frontend: `/home/ubuntu/creadyLendingPage/LMS/Cready-Lending-Page_CMS-Frontend`
  - `src/pages/LeadManagement/Campaign/Campaign.jsx` is the cards, the entity chips and the breakdown grid.
  - `src/pages/LeadManagement/Campaign/CampaignPortalDetail.jsx` is the drill-down page, reached through the eye icon.

## Data source

The only source is the table `public.campaignportal_campaigns` on the leadops DB. It holds one row per WhatsApp campaign blast. The relevant columns are:

- `entity`: the business entity (`QCY`, `Quick.Money P&L`, ...).
- `lender`: the lender or product code (`Quick.Money`, ...). **The app calls this `lander` everywhere.** That name is an old typo, and the SQL aliases it with `lender AS lander`.
- `date`: the campaign date, **as TEXT holding an IST date**. Every comparison casts it with `"date"::date`.
- `total`, `sent`, `delivered`, `read`, `clicked`, `failed`: integer counts per blast.
- `account`, `provider`, `template_category`, `name`: used by the filters and the spend rate.

Note that `"read"` is a reserved word and must be quoted.

Live values on 2026-10-02:
- **QCY / Quick.Money**: accounts `Rupy-1` and `SML-D`, provider `smartping`, all rows `UTILITY`. Names look like `QuickMoney_Clicks_NoSignup_QM_campaign_021026_PartN` and `QCY_WA_SIGNUP_02102026`.
- **Quick.Money P&L / Quick.Money**: account `Quicky`, provider `smartping`, all rows `UTILITY`. Names look like `QuickMoney_Infunnel_SignupAFNotPaid_...` and `QuickMoney_Infunnel_AFPaidNotDisbursed_...`.

The table is refreshed during the day, so numbers for "Today" keep growing.

## Backend logic (`getCampaignStats`)

`GET /campaign?type=today&perPage=1&currentPage=1` runs this query. Every filter shown is applied to every row of the table, not just the Quick.Money rows.

```sql
SELECT lender AS lander, entity,
       COALESCE(SUM(total),0)     AS total,
       COALESCE(SUM(sent),0)      AS sent,
       COALESCE(SUM(delivered),0) AS delivered,
       COALESCE(SUM("read"),0)    AS "read",
       COALESCE(SUM(clicked),0)   AS clicked,
       COALESCE(SUM(failed),0)    AS failed,
       COALESCE(SUM(delivered * (CASE
           WHEN upper(template_category)='MARKETING' AND name ILIKE '%MARKETING%' THEN 0.87
           ELSE 0.105 END)),0)    AS spend
  FROM public.campaignportal_campaigns
 WHERE account IS DISTINCT FROM 'Aryan_RPM'                                 -- global exclusion
   AND NOT (LOWER(TRIM(entity))='rpm' AND LOWER(TRIM(lender))='rpm')        -- RPM_RPM_EXCLUDE
   AND LOWER(TRIM(provider)) IS DISTINCT FROM 'onextel'                     -- Campaign page = non-RCS
   AND <date clause>
 GROUP BY lender, entity
 ORDER BY entity DESC, lender ASC;
```

### Filters

- **`account IS DISTINCT FROM 'Aryan_RPM'`**: Quick.Money rows are never on that account, so this filter has no effect on them. NULL accounts are kept.
- **RPM/RPM exclusion**: has no effect on Quick.Money.
- **Provider**: the Campaign page sends no `provider`, so it excludes `onextel` (RCS). The Quick.Money rows are `smartping`, so they show on the Campaign page and **not** on the RCS Campaign page.
- **Date**: all dates are in IST, worked out on the DB side. `CURRENT_DATE` is not used, because the server runs on UTC.
  - `today`: `"date"::date = (now() AT TIME ZONE 'Asia/Kolkata')::date`
  - `yesterday`: the same expression minus 1.
  - `month`: from the 1st of the current IST month up to IST today, inclusive.
  - custom (`fromDate` and `toDate`): `"date"::date BETWEEN :cFrom::date AND :cTo::date`
  - `All`: no date filter, so it sums every date.

### Spend (Price)

- Spend is **delivered × rate**, computed per source row and then summed.
- The rate is **₹0.87** only when `template_category = 'MARKETING'` (case-insensitive) **and** `name ILIKE '%MARKETING%'`. Otherwise it is **₹0.105** (utility).
- All current Quick.Money rows are `UTILITY`, so both rows effectively use **spend = delivered × 0.105**.
- The RCS rate (₹0.07 flat) applies only when `provider=onextel`, which is not the case for these rows.
- Price is formatted on the backend as `'₹' + spend.toFixed(1)`, with no thousands separator (for example `₹57656.4`).

### Other details

- **Response shape**: `summary.campaign = { total, sent, delivered, read, clicked, failed, price, breakdown: [{ lander, entity, total, sent, delivered, read, clicked, failed, price }] }`. The top-level fields are the rollup across **all** entities.
- **Timeout**: the leadops query is raced against a 25-second timeout. If it fails or times out, `getCampaign` catches the error and returns zeros with an empty breakdown, so the page shows 0 instead of an error.
- **Caching**: `getCampaign` is wrapped in `withCache` with a TTL of 3 minutes. The key is `campaign1:` plus every query parameter, including `type`, the dates and `provider`. This is why "Updated Xs ago" can lag the source by up to about 3 minutes.
- **Other fields in the same response**: the user-list, `application` and `afPaid` fields come from other databases and are **not** used by these cards or the grid.

## Frontend logic (`Campaign.jsx`)

- **Default date**: the page opens on `filter_date: "today"`. The DATE chips map to `type`: All → none, Today → `today`, Yest → `yesterday`, Month → `month`, Custom → `fromDate`/`toDate`. Changing the date refetches the data. Refresh also refetches, but the backend cache may still serve the same data.
- **ENTITY chips**:
  - The options are the distinct non-empty `entity` values in the breakdown.
  - Filtering is **client-side only**: `allRows.filter(r => r.entity === selectedEntity)`. This is an exact, case-sensitive match. There is no API call.
  - The grid then shows only that entity's rows. For QCY that is CP, LP and Quick.Money. For Quick.Money P&L it is only Quick.Money, because INFUNEL had no rows today.
- **Headline cards when an entity is selected**:
  - The cards are recomputed by `aggregateCampaign(entityRows)`. It sums total, sent, delivered, read, clicked and failed over that entity's rows.
  - Spend is computed by parsing each row's `price` string (stripping everything except digits and `.`), summing the results, and reformatting as `₹` with `en-IN` grouping and one decimal place.
  - So the entity Spend card is a sum of values that were **already rounded per row**. It shows thousands separators (`₹58,631.8`), while the grid rows don't (`₹57656.4`).
  - The "Totals scoped to entity [X] show all" bar appears, and "show all" clears the selection.
  - With no entity selected, the cards use the backend rollup (`summary.campaign`).
- **Card percentages**: `Math.round(metric / total * 100)`, where `total` is the **Total** card (for example, Delivered 8,003 / 11,425 = 70%). They are not funnel-relative. Colour: ≥50% is green, ≥20% is amber, otherwise red.
- **Grid**: client-side search over entity and lander (substring, case-insensitive) with 10 rows per page.
- **Drill-down (eye icon)**: navigates to `/campaign/portal-detail?entity=...&lander=...&type=...&fromDate=...&toDate=...`, which calls `GET /campaign/portal-detail`.
  - That endpoint runs `SELECT * FROM public.campaignportal_campaigns` with the same Aryan_RPM, RPM/RPM, provider and date filters. It matches `entity = :entity AND lender = :lander` exactly. An empty value or `—` matches NULL or `''`. Results are ordered by `"date" DESC`.
- **Rate legend**: "WA Rate: UTILITY ₹0.105 (from 1 Aug 2026, was ₹0.11) | MARKETING ₹0.87" is **hard-coded display text**. The backend applies 0.105 to **every** date. Dates before 2026-08-01 (under All, Month or a Custom range) are therefore priced at 0.105, not 0.11.

## Verified against the screenshots (Today, 2026-10-02)

| Row | Total | Sent | Delivered | Read | Clicked | Failed | Price |
|---|---|---|---|---|---|---|---|
| QCY / Quick.Money | 592,146 = 280,097 (Rupy-1) + 312,049 (SML-D) | 587,227 | 549,109 | 240,153 | 34,288 | 9,604 | ₹57,656.4 = 549,109 × 0.105 |
| Quick.Money P&L / Quick.Money | 11,425 | 8,125 | 8,003 | 5,188 | 1,338 | 3,090 | ₹840.3 = 8,003 × 0.105 |

The QCY entity cards (Total 614,239, Spend ₹58,631.8) are CP + LP + Quick.Money summed. The Quick.Money P&L cards equal its single row.

## SQL to reproduce one row (read-only, run against leadops)

```sql
SELECT entity, lender,
       SUM(total) total, SUM(sent) sent, SUM(delivered) delivered,
       SUM("read") "read", SUM(clicked) clicked, SUM(failed) failed,
       ROUND(SUM(delivered * CASE WHEN upper(template_category)='MARKETING'
                                   AND name ILIKE '%MARKETING%' THEN 0.87 ELSE 0.105 END)::numeric, 1) spend
  FROM public.campaignportal_campaigns
 WHERE entity IN ('QCY','Quick.Money P&L') AND lender = 'Quick.Money'
   AND account IS DISTINCT FROM 'Aryan_RPM'
   AND LOWER(TRIM(provider)) IS DISTINCT FROM 'onextel'
   AND "date"::date = (now() AT TIME ZONE 'Asia/Kolkata')::date
 GROUP BY entity, lender;
```

To run it from Node in the backend repo, use `require('./src/config/leadops')` together with `QueryTypes.SELECT`. This opens the SSH tunnel automatically. The connection settings are the `LEADOPS_*` variables in `.env`.

## Gotchas

1. The column is `lender`, but the API and UI call it `lander`.
2. `date` is text. Always cast it with `::date` and compare it against IST, not `CURRENT_DATE`.
3. Entity filtering happens in the browser. The API always returns every entity.
4. The entity Spend card adds up prices that were rounded per row, with different formatting from the grid. Small ±0.1 differences are expected.
5. The 3-minute backend cache plus intraday table refreshes mean live numbers drift slightly from any screenshot.
6. Rows with `provider = onextel` are excluded here and appear only on the RCS Campaign page, which uses a flat ₹0.07 rate.
7. The ₹0.11 → ₹0.105 change on 1 Aug 2026 appears only in the UI text. The backend has no date-based rate.
