# Usage page: generation balance, paid attempts and prices (NRC-42, NRC-62)

Endpoints under `/v1/marketing/usage`, read by the web app's Usage page (`src/api/usage.ts`).
Examples: `contracts/examples/usage.json`.

| Endpoint | Who | What |
|---|---|---|
| `GET /usage/balance` | `spend:read` (admin) | Balance now, reserved, low-balance level, Top up link |
| `GET /usage/balance-entries` | `spend:read` | Recorded console figures and top-ups, newest first |
| `POST /usage/balance-entries` | `membership:manage` (admin) | Record the console balance (`SNAPSHOT`) or funds added (`TOP_UP`) |
| `GET /usage/attempts` | `spend:read` | Paid generation attempts with estimate, bill and refund, totals for the range |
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
own spending from the same console figure, so each sees more than is left. Splitting a shared
balance is the tenant allocation work (NRC-43, later PR); until then record the console figure
for one organisation only, or treat the number as an upper bound.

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
