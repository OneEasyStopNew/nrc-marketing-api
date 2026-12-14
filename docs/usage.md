# Usage page: balance, paid attempts, reconciliation, alerts, allocation, forecasts (NRC-42, NRC-43, NRC-62)

Endpoints under `/v1/marketing/usage`, read by the web app's Usage page (`src/api/usage.ts`).
Examples: `contracts/examples/usage.json`.

| Endpoint | Who | What |
|---|---|---|
| `GET /usage/balance` | `spend:read` (admin) | Balance now, reserved, low-balance level, Top up link |
| `GET /usage/balance-entries` | `spend:read` | Recorded console figures and top-ups, newest first |
| `POST /usage/balance-entries` | `membership:manage` (admin) | Record the console balance (`SNAPSHOT`) or funds added (`TOP_UP`) |
| `GET /usage/attempts` | `spend:read` | Paid generation attempts with estimate, bill and refund, totals for the range |
| `GET /usage/alerts` | `spend:read` | Billing alerts, open first (last 50) |
| `GET /usage/allocation` | `spend:read` | This organisation's monthly cap and how much of it is used |
| `PUT /usage/allocation` | `membership:manage` (admin) | Set or remove the monthly cap |
| `POST /usage/forecasts` | `spend:read` | How many images a plan can afford, and whether it fits (read-only) |
| `GET /usage/prices` | `creative:read` | Price per image of each enabled model |

## Why the balance is recorded, not read

Higgsfield's API runs on a prepaid USD balance that is topped up only in its own console. Its
documentation lists no balance endpoint and no top-up endpoint
(https://docs.higgsfield.ai/docs/enterprise/usage-and-billing.md,
https://docs.higgsfield.ai/docs/concepts/billing-and-retention.md). So:

1. An admin opens the console (the Top up link, `USAGE_RECHARGE_URL`), adds funds there, and
   records the balance it shows: `POST /usage/balance-entries {"kind": "SNAPSHOT", "amount": "50.00"}`.
2. `GET /usage/balance` returns that figure, plus any `TOP_UP` recorded after it, less every
   generation the module billed after it (provider-reported cost, else the job's exact estimate,
   which Higgsfield documents as the amount a successful request is charged). `source` is `LIVE`
   with `basis` `LEDGER`; `snapshot` says which figure it started from. Never below zero.
   It also says how much of that is trustworthy: `snapshot_age_seconds` and `stale` (older than
   `USAGE_SNAPSHOT_MAX_AGE_HOURS`: the amount may be out of date), and `billed_since_snapshot` split
   into `billed_confirmed_` (the provider reported the cost), `billed_estimated_` (counted at the
   job's estimate, since Higgsfield reports no cost per request) and `billed_at_reserve_` (counted
   at `GENERATION_UNPRICED_RESERVE_USD_PER_IMAGE` because it quoted no dollar price: an upper
   bound, not the charge; see `jobs.provider_estimate_basis`).
   `available_to_spend` = `amount` - `reserved` - `USAGE_SAFETY_RESERVE_USD`, never below zero.
3. Record a new `SNAPSHOT` whenever the console figure differs (a refund, spending outside the
   module). Entries are insert-only and keep who recorded them.

`available_to_spend` is right only when one organisation uses the provider account (production).
Organisations that share an account (staging, until NRC's own key is used) each subtract only their
own spending from the same console figure, so each sees more than is left. Record the console
figure for one organisation only, or treat the number as an upper bound; the monthly allocation
(below) keeps each organisation to its own share.

One provider account per environment: production uses NRC's own Higgsfield key, so the module's
records cover all spending on it. With auto top-up turned on in the console, generation does not
stop at zero; record the top-ups or a new snapshot to keep the figure right.

## Attempt status

| Status | Meaning | Amount shown |
|---|---|---|
| `RESERVED` | Sent or about to be, not settled | estimate held (`reserved`) |
| `UNKNOWN` | Provider outcome unknown; held until reconciled | estimate held |
| `CONFIRMED` | Billed | `confirmed` (`confirmed_from`: `PROVIDER` or `ESTIMATE`) |
| `REFUNDED` | Reached the provider, failed, nothing billed | `refunded` |
| `FAILED` | Released before it was sent | nothing |

Outcome: `USED` (the version's latest image), `REPLACED` (a later image of the same version),
`NO_OUTPUT`.

`confirmed_from` is `PROVIDER` both when the provider's status response stated the cost and when
the hourly usage report confirmed it (below); `reconciled_at` is when that happened.

## Hourly usage reconciliation (NRC-42)

Higgsfield reports no cost per request, but its usage report (`GET /models/usage`, hourly buckets
per model and API key) states how many images each hour billed and at what price. A CronJob runs
`python -m app.workers.usage_reconcile` every hour (Helm `usageReconcile`, off by default; it also
needs `USAGE_RECONCILE_ENABLED=true` and live generation mode).

Each run:

1. Reads the last `USAGE_RECONCILE_LOOKBACK_HOURS`, skipping hours younger than
   `USAGE_RECONCILE_LAG_MINUTES` (the report lags). Only rows of this environment's own key are
   kept; the key id itself is never stored (a short SHA-256 fingerprint, `key_ref`, is).
2. Stores every bucket (global table, worker only; tenants never see it).
3. For each model and hour, compares the report's count with the module's billed generations
   (with the neighbouring hour merged in when a job finished near the boundary). Only an exact
   count match confirms anything:
   - a fixed-price model at one unit price: each job gets that price (`USAGE_FLAT`);
   - an hour with exactly one image of a token-priced model: that job gets the hour's cost
     (`USAGE_SINGLE`);
   - several images of a token-priced model in one hour stay at their estimate.
   An equal count is not proof that the provider's figure is ours: the report counts per key, so
   a request from outside the module can stand in for one of ours that is late or was never
   billed. So nothing is confirmed unless `USAGE_RECONCILE_DEDICATED_KEY=true` (the key is used
   by this environment's worker alone) and no hour of the window shows usage our jobs don't
   explain. Otherwise the run still stores the figures and counts matches, mismatches and the
   confirmations it withheld, and every job stays estimated. Staging shares its key, so it never
   confirms.
   A confirmed job's cost is written once; the global spend total moves by the difference.
4. Stores each organisation's computed balance (`usage_balance_records`, basis `COMPUTED`; never a
   console `SNAPSHOT`, so staleness still shows) and updates its alerts.

A run that fails (provider error, timeout, too many jobs, one tenant's step) is recorded with an
error code and changes nothing it had not committed; the next run covers the same window.

## Alerts

At most one open alert per kind; the hourly run opens and clears them, so a change shows on the
next run.

| Kind | Opens when | Clears once |
|---|---|---|
| `LOW_BALANCE` | balance less reserved is at or below `USAGE_LOW_BALANCE_USD` | it is above again |
| `STALE_SNAPSHOT` | the console figure is older than `USAGE_SNAPSHOT_MAX_AGE_HOURS` | a new figure is recorded |
| `RECHARGE_NEEDED` | the provider refused a generation for lack of funds after the latest figure or top-up | a new figure or top-up is recorded |
| `UNCONFIRMED_USAGE` | billed generations of a fixed-price model still unconfirmed after `USAGE_UNCONFIRMED_ALERT_HOURS` (token-priced ones often stay estimated, so they never alert); only with `USAGE_RECONCILE_DEDICATED_KEY=true`, since a shared key confirms nothing | the report confirms them or they leave the window |

## Monthly allocation (NRC-43)

An admin can cap this organisation's generation spend (images and clips) per UTC calendar month
(`PUT /usage/allocation {"amount": "25.00"}`; `null` removes it). No cap until one is set. Used
this month = billed (confirmed cost, else estimate) plus what running generations hold.

- `POST /creative-jobs` answers 429 `GENERATION_LIMIT_REACHED` with `details.reason`
  `ALLOCATION_EXHAUSTED` when the model's highest price is more than what remains, after
  counting generations already admitted and not priced yet (at their model's highest price).
  A token-priced model's highest price is `GENERATION_MAX_COST_USD_PER_IMAGE`.
  A clip's highest price is `VIDEO_MAX_COST_USD_PER_CLIP`, the most the worker lets a clip cost.
- The worker checks the job's exact estimate again when it reserves it, against the month the
  job was created in; a job that no longer fits fails `ALLOCATION_EXHAUSTED`, unbilled.

Both checks run under the organisation's generation admission lock, so two jobs never take the
last of the allocation together.

## Forecasts (NRC-43)

`POST /usage/forecasts {"items": [{"model": "...", "count": 40}]}` prices a plan against what can
be spent: `available_to_spend`, capped by what remains of the allocation. Read-only: nothing is
reserved, and every generation is priced and reserved again when it is submitted.

- Price per attempt: this organisation's provider-confirmed generations within
  `USAGE_PRICE_MAX_AGE_DAYS` (`price_source` `USAGE`: the latest flat price, or the average
  single-image cost of a token-priced model), else the checked estimate (`PINNED`). A
  token-priced model gets a range up to `GENERATION_MAX_COST_USD_PER_IMAGE` (its quote can be
  anything up to the cap; admission uses the same highest price).
- Each planned image counts `1 + USAGE_REGENERATION_ALLOWANCE` attempts.
- Per line: `affordable_min`/`affordable_max` (images of that model alone, rounded down).
  For the plan: `fit` is `FITS`, `MAY_FIT` (only at the expected price) or `DOES_NOT_FIT`.
- `status` `UNAVAILABLE` with `reason` `NO_BALANCE` or `STALE_BALANCE` (lines are still priced),
  `VIDEO_NOT_PRICED` for a video line (no video spend policy yet) or `MODEL_NOT_ENABLED`.
- At most `USAGE_FORECAST_MAX_ITEMS` lines; more is a 422.
