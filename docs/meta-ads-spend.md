# Ad spend and results per campaign (NRC-54)

Builds on NRC-51 (`docs/meta-ads-accounts.md`): each social set has one bound Meta ad account
with an encrypted token. This feature reads that account's campaigns, ads and Insights on a
schedule, stores them per day, and serves spend, results, status, freshness and pacing alerts.

## Dec 15 scope and what comes after

| Item | State |
|---|---|
| Scheduled sync via `ads_read`: spend, impressions, clicks, results, status per campaign and ad, last-synced time | Built, tested against a fake Meta |
| Freshness like NRC-45 (`as_of`, `last_synced_at`, `complete`, stale flag) | Built |
| Pacing alert when spend runs ahead of budget | Built |
| No Meta Pixel on study pages; nothing about patients sent to Meta | Holds: see Privacy |
| Spend in the API from the real sandbox and staging ad account | **Pending**: needs NRC's ad account bound through NRC-51 on staging (see Staging) |
| Campaign code on every lead, screened / enrolled per campaign, cost per enrolled per study and site | Built: totals per code, day and stage group, written by NRC Connect's recruitment module (or, while it is not live, an admin's import; `docs/ads.md`, Recruitment results) on the ad account's days, and shown as `recruitment` on the summary, campaigns and ads; `NOT_REPORTED` until recorded, never zero. `pending` is empty |

## Endpoints

All under `/v1/marketing`, need `X-Tenant-Id` and `membership:manage` (admin), like NRC-51's ad
account routes. Other tenants' set ids answer 404, as do a set without an ad account and an
unknown campaign. Dates are days in the ad account's time zone; `to_date` is inclusive; at most
93 days per request.

| Method and path | What |
|---|---|
| `GET /social-sets/{set}/ad-spend?from_date&to_date` | Totals, a daily series (days not synced yet are `synced: false` with null metrics), freshness, `campaigns` (listed by Meta at the last successful sync), `pacing_alert_count` and up to 50 `pacing_alerts` (AHEAD or OVER_BUDGET), and `recruitment` (recorded leads, screened, enrolled and cost per enrolled of the ad runs' codes) |
| `GET /social-sets/{set}/ad-campaigns?from_date&to_date&cursor&limit` | Campaigns with status, budget, lifetime spend, pacing and window metrics (cursor = Meta campaign id) |
| `GET /social-sets/{set}/ad-campaigns/{meta_campaign_id}/ads?...` | Ads of one campaign with status and window metrics |
| `POST /social-sets/{set}/ad-spend/sync` | Ask for a sync now: **202** with `requested_at` and the current freshness. Nothing calls Meta in the request; the set is marked due and the scheduled job takes it first on its next run. Poll `GET .../ad-spend` until `last_synced_at` (or `last_attempt_at` with a `last_error_code`) is after `requested_at`. 429 within `AD_SPEND_MANUAL_MIN_INTERVAL_SECONDS` of the last attempt or request, or while Meta's limit cools down; 409 if the ad account isn't readable or a sync is running; 501 when the sync is off or Meta isn't configured |

Money is a decimal string in the ad account currency, major units (`"12.34"` USD). Insights
reports spend that way; budgets come from Meta in minor units (cents) and are converted with
Meta's currency offsets (offset 1 for CLP, COP, CRC, HUF, ISK, IDR, JPY, KRW, PYG, TWD, VND).
`results` is Meta's `results` field (outcomes for the campaign's objective); null when Meta
reports none. `cost_per_result` = spend / results.

Contract: `contracts/openapi.json` (tag `ad-spend`). Examples: `contracts/examples/meta_ad_spend.json`.

## The sync

One sync of a set (`app/services/ad_spend.py::sync_social_set`), always run by the scheduled job:

1. Checks the ad account is usable (state CONNECTED or TEST_ONLY, token kept, `ads_read`
   granted) and takes the set's lease (`ad_spend_syncs.lease_until`), but only while the set is
   free and still due: a set another run synced or put in backoff since it was listed is left
   alone (the worker counts it as skipped, Meta is not called). The lease is longer than the
   slowest report slice the settings allow (7 listings x 100 pages x `HTTP_TIMEOUT_SECONDS`,
   plus 5 minutes; at least 15 minutes) and is extended by as much before each further slice. A
   sync writes only while the row still holds the lease it took: the write transaction locks the
   sync row (`FOR UPDATE`) and compares. A sync that
   outlived its lease anyway (another one took the set over) writes nothing and is logged
   (`ad spend sync lost its lease`). So two syncs of one set never both write, and older
   figures never land over newer ones.
2. Decrypts the stored token exactly as NRC-51 does (context `meta-ad-account:<tenant>:<id>`).
   It is never logged or returned.
3. Reads, all with GET and Graph version `META_GRAPH_VERSION` (`v26.0`, as NRC-51):
   `act_<id>/campaigns`, `act_<id>/adsets` (budgets only), `act_<id>/ads`, then
   `act_<id>/insights` with `level=campaign` and `level=ad` (with `adset_id`),
   `time_increment=1`, `time_range={since, until}`, fields `spend,impressions,clicks,results`,
   and with `date_preset=maximum` at `level=campaign` and `level=adset` for lifetime spend.
   The window is read in slices of 30 days, oldest first, and merged before anything is written.
   Paged; a listing over 100 pages fails the sync as `REPORT_TOO_LARGE` rather than store part
   of it, with a message naming the slice; the set then waits `AD_SPEND_RETRY_MAX_SECONDS` (6 h)
   instead of retrying every run.
4. Days read: the first sync reads `AD_SPEND_SYNC_BACKFILL_DAYS` (90); later ones re-read the
   last `AD_SPEND_SYNC_LOOKBACK_DAYS` (28, Meta revises recent days as attribution settles) plus
   any gap since the last sync. "Today" is the ad account's local day, computed in Postgres.
5. Writes everything in one transaction: campaigns and ads are upserted by Meta id (in chunks
   of 1,000, and each id once, the last row winning when Meta repeats one across pages), and the
   window's daily rows are replaced. **Syncing a day again overwrites it, never adds to it.**
   If the window starts after the day following the covered days (the set was not synced for
   longer than the backfill), the coverage restarts at the window, so the days in between show
   `synced: false`, not zeros.

Failures never touch the stored figures. The sync row records `last_outcome` (FAILED or
THROTTLED), `last_error_code` (`META_ERROR`, `THROTTLED`, `TOKEN_INVALID`, `REPORT_TOO_LARGE`,
`TOKEN_UNREADABLE`, `CANCELLED` when the job stopped mid-sync, or `INTERNAL_ERROR` for anything
else, such as a database error, which the worker also logs with its traceback), the message (Meta's, never a token), and
`next_attempt_at`: exponential backoff with jitter (`AD_SPEND_RETRY_BASE_SECONDS` 300 doubling
up to `AD_SPEND_RETRY_MAX_SECONDS` 6 h), or Meta's own estimate when it gives a longer one.
Every failure and a cancelled sync free the lease at once; only a process killed without its
SIGTERM grace (SIGKILL, a node lost) leaves the lease to run out. A token Meta rejects is left
to NRC-51's health check (`POST .../ad-account/check`) to mark EXPIRED or REVOKED.

Rate limits: error codes 4, 17, 613, 80000, 80003, 80004 and 80014 are throttling. The client
reads `X-Business-Use-Case-Usage`, `X-Ad-Account-Usage` and `X-FB-Ads-Insights-Throttle` on
every response and stops the sync (THROTTLED) once any reported use reaches
`AD_SPEND_USAGE_CEILING_PCT` (75%), waiting `estimated_time_to_regain_access` /
`reset_time_duration` when Meta gives them. There are no retries inside a sync: the next
scheduled run is the retry, after the backoff.

## Scheduling

`uv run python -m app.workers.ad_spend` is a one-shot run, like the upload cleanup job (NRC-3):
run it from a cron schedule (every 15 minutes; each set is only due once per
`AD_SPEND_SYNC_INTERVAL_SECONDS`, default 1 h). It connects as `marketing_worker`
(`WORKER_DATABASE_URL`) and needs `META_APP_ID`, `META_APP_SECRET` and `TOKEN_ENCRYPTION_KEY`
(the same key the API uses). It asks `ad_spend_sync_due(batch)` (SECURITY DEFINER, ids only)
for up to `AD_SPEND_SYNC_BATCH_SIZE` due sets across tenants: never synced first, then the ones
an admin asked for, then the longest waiting. A set bound to another ad account is due at once.
It syncs each under its own tenant (RLS), one after another. One set's failure is recorded and
the run moves on. On SIGTERM it takes no further set, gives the running sync
`AD_SPEND_STOP_GRACE_SECONDS` (20) to finish, then cancels it; the cancelled sync frees its set
(`CANCELLED`, figures kept) before the process exits. Keep the grace under the pod's
`terminationGracePeriodSeconds` (60 in the chart).

**Off unless configured:** `AD_SPEND_SYNC_ENABLED=false` (default) makes the job exit at once
without calling Meta and asking for a sync answer 501. The reads still serve stored figures, with
`sync_paused_reason` saying the sync is off.

**Helm CronJob** (`deploy/helm/nrc-marketing-api/templates/ad-spend-sync-cronjob.yaml`,
values `adSpendSync`, off by default): one run of `python -m app.workers.ad_spend` from the API
image at :07, :22, :37 and :52 UTC, under the connector worker's ServiceAccount, with
`secrets.adSpend` (the worker database Secret and the Meta Secret; the render fails without it).

- `concurrencyPolicy: Forbid`: runs never overlap. The claim would still keep two runs off one
  set, but they would compete for Meta's limit.
- `backoffLimit: 0`: a failed run isn't retried in place. Each set's failure is already recorded
  with its own backoff, and the next run comes within 15 minutes.
- `startingDeadlineSeconds: 300`, `activeDeadlineSeconds: 1800`. At the deadline the pod gets
  SIGTERM, so the running set is cancelled cleanly and the rest wait for the next run.
- `terminationGracePeriodSeconds: 60`, above `AD_SPEND_STOP_GRACE_SECONDS` (20) plus the
  cancelled sync freeing its set.
- 3 finished and 3 failed jobs are kept for their logs.

Why every 15 minutes and not hourly: a set is due again one interval after its last sync
*started*, and a run lists due sets when it starts. With runs exactly an hour apart, a set synced
a few seconds into one run isn't due yet when the next run starts, so most sets would sync only
every 2 h. `tests/test_chart_values.py` keeps the gap between runs below the interval. A run with
nothing due makes one query and exits.

`AD_SPEND_SYNC_ENABLED` goes in the chart's `env`, the ConfigMap the API shares, so turning it on
also lets admins ask for a sync through the API.

## Freshness

`freshness` in every read, with NRC-45's names where they fit:

- `source`: `meta_ads_insights`; `as_of`: when the response was read.
- `status`: FRESH (last successful sync within `AD_SPEND_STALE_AFTER_SECONDS`, 3 h), STALE
  (longer ago, whatever happened since: see `last_outcome`), or NEVER_SYNCED.
- `last_synced_at` (last success: the figures are Meta's as of then), `last_attempt_at`,
  `last_outcome`, `last_trigger` (SCHEDULED or MANUAL), `last_error_code`, `last_error_message`,
  `next_sync_after`.
- `synced_from_date` / `synced_to_date`: days the stored figures cover; `covers_window`.
  Totals, daily rows and campaign and ad metrics only count days within this coverage of the
  current binding: rows left from before a gap, or from an earlier binding of the same ad
  account, are not added in.
- `complete`: the window is covered and ended more than the lookback before the last synced
  day, so Meta won't revise it again (like NRC-45's `complete`).
- `sync_paused_reason`: the sync is off, or the ad account isn't readable (disconnected,
  expired, `ads_read` missing).

The UI should show "as of `last_synced_at`" and flag STALE or a set `last_error_code`.

## Pacing alert

Evaluated per campaign at every successful sync (`evaluate_pacing`), with
`AD_PACING_TOLERANCE_PCT` (default 20):

- Budget: the campaign's daily or lifetime budget. Without one, the sum of its ad sets'
  budgets, counting these ad sets, and actual spend is then those ad sets' spend only:
  - lifetime: every ad set Meta still lists (one that finished or was paused spent part of the
    lifetime spend); the flight runs from the earliest start to the latest end;
  - daily: the ad sets running now or that spent today (one paused this afternoon spent part of
    today's spend).
  A deleted ad set is not listed, so neither its budget nor its spend counts: A ($500, spent
  $400, deleted) and B ($500, spent $50, halfway) paces B's $50 against $250 (ON_TRACK), not the
  campaign's $450 (AHEAD). While no daily ad set qualifies (all paused, nothing spent), all ad
  sets show the budget the campaign would run with. No ad set left, or a mix of daily and
  lifetime budgets: NO_BUDGET.
- **Daily budget:** expected = budget x (time elapsed in the account's local day, at least 1 h)
  / (length of that day, 23 to 25 h on DST days); actual = today's spend (of the counted ad
  sets, for an ad set budget).
- **Lifetime budget:** expected = budget x (now - start, at least 1 day) / (stop - start),
  capped at the budget; actual = spend since the campaign began (`date_preset=maximum`).
- Shares are computed in Decimal from whole seconds. ratio = actual / expected.
  **OVER_BUDGET** when actual > the whole budget (today's, or the flight's); **AHEAD** when
  ratio >= 1 + tolerance/100; else ON_TRACK. Not ACTIVE, before its start, or from its stop
  time on: NOT_RUNNING. A campaign Meta no longer lists becomes NOT_RUNNING.

The minimum elapsed times keep the first minutes of delivery from alerting on cents. Meta may
spend up to 75% over a daily budget on a given day and balance it over the week, so a daily
OVER_BUDGET is a warning to look, not proof of overspend.

Alert state is in `pacing` on each campaign (`state`, `alert`, `ratio`, `expected_spend`,
`actual_spend`, `tolerance_pct`, `evaluated_at`) and in the summary's `pacing_alert_count` and
`pacing_alerts` (the first 50 by Meta campaign id). Over budget and ahead of budget are also
emailed to the tenant's alert recipients (`docs/policy-alerts.md`, "Alert emails (NRC-100)").
The count and the list only include
campaigns Meta listed at the last successful sync of the current binding, so there are none
before that sync. Entering
AHEAD or OVER_BUDGET writes `AD_PACING_ALERT` to `social_access_events` (the audit trail NRC-51
uses for ad account changes) and logs `ad pacing alert ...` at WARNING; leaving it writes
`AD_PACING_CLEARED`. A campaign staying in the same state writes nothing more.

## Alerts

Defined in `deploy/monitoring/alerts.yaml`.

- `AdSpendSyncFailing` (`ad spend sync failed ...`, `ad spend sync crashed ...`, `ad spend sync
  could not record its end ...`): read `last_error_code` on the set (`GET .../ad-spend`).
  `TOKEN_INVALID`: run NRC-51's check and reconnect the ad account. `THROTTLED` and `META_ERROR`
  back off by themselves; act only if they last past `AD_SPEND_RETRY_MAX_SECONDS`.
  `TOKEN_UNREADABLE`: `TOKEN_ENCRYPTION_KEY` differs from the one that sealed the token.
  `INTERNAL_ERROR`: the job log has the traceback.
- `AdSpendSyncRefusedToStart` (`ad spend sync refused to start: ...`): the message names what
  is missing, `META_APP_ID`, `META_APP_SECRET` or `TOKEN_ENCRYPTION_KEY` (Secret `marketing-meta`)
  or `WORKER_DATABASE_URL` (`marketing-db-worker`); check `secrets.adSpend` (docs/deploy.md),
  then wait for the next run.

## Privacy

- Only aggregate figures come from Meta: spend, impressions, clicks, results and statuses of
  our own campaigns and ads. No user-level data is requested (no breakdowns at all).
- Nothing about a patient, lead or study visitor is sent to Meta. Every call is a GET whose
  query has only `fields`, `limit`, `after`, `level`, `time_increment`, `time_range`,
  `date_preset` and `appsecret_proof` (a unit test checks this list).
- No Meta Pixel and no Conversions API: this service has no study pages and sends no events. A
  test fails if Pixel code (`fbq(`, `fbevents`, `connect.facebook.net`) or a Conversions API
  events call appears in `app/`. Study pages live in the web app; keeping the Pixel off them is
  that repository's rule too.
- Cost per enrolled (after Dec 15) will join our own lead data to these aggregates inside NRC's
  systems; nothing flows back to Meta.

## Linking NRC-52 campaigns later

NRC-52 (campaign create, activate and pause from an approved post) is not built. This feature
discovers campaigns from the ad account itself. `ad_campaigns` and `ad_daily_metrics` are keyed
by `meta_campaign_id` (and ads by `meta_ad_id`), so NRC-52's campaign rows only need to store the
Meta campaign id they create to join to spend, results and pacing; nothing here changes.

## Tables

`ad_spend_syncs` (one per set: freshness, error, backoff, lease, coverage), `ad_campaigns`,
`ad_campaign_ads`, `ad_daily_metrics` (one row per day per campaign and per ad). All have RLS
ENABLE + FORCE with `tenant_isolation`. `marketing_app` (the API) may SELECT the figures and
SELECT, INSERT and UPDATE `ad_spend_syncs` (asking for a sync upserts it). `marketing_worker`
may SELECT, INSERT and UPDATE the first three; `ad_daily_metrics` gets SELECT, INSERT and DELETE
(a sync replaces its window and never updates a row). The
worker may now SELECT `social_set_ad_accounts` (to decrypt the token). Migration
`7f19e5eae716` (after #69's `4c1e9b7a2f60`); its downgrade drops the figures, which the next
sync reads again.

## Settings

`AD_SPEND_SYNC_ENABLED` (false), `AD_SPEND_SYNC_INTERVAL_SECONDS` (3600),
`AD_SPEND_SYNC_LOOKBACK_DAYS` (28), `AD_SPEND_SYNC_BACKFILL_DAYS` (90),
`AD_SPEND_SYNC_BATCH_SIZE` (50), `AD_SPEND_USAGE_CEILING_PCT` (75),
`AD_SPEND_RETRY_BASE_SECONDS` (300), `AD_SPEND_RETRY_MAX_SECONDS` (21600),
`AD_SPEND_STALE_AFTER_SECONDS` (10800, not below the interval),
`AD_SPEND_MANUAL_MIN_INTERVAL_SECONDS` (300), `AD_SPEND_STOP_GRACE_SECONDS` (20),
`AD_PACING_TOLERANCE_PCT` (20). No new secret.

## What is simulated

Tests use the shared fake Meta (`tests/meta_world.py`, `FakeAdsGraph.ads_report`) with a
synthetic sandbox account, synthetic campaigns and figures; the HTTP client is tested against
`httpx.MockTransport` answers shaped like Meta's. No test calls Meta. Every example in
`contracts/examples/meta_ad_spend.json` is synthetic.

## Staging (CronJob on; spend evidence needs access)

"Done when sandbox and staging spend shows in the API with freshness" is pending:

- NRC-51 (merged to main in PR #61) deployed to staging, then NRC's sandbox ad account
  (`2235656277295249`, see `docs/meta-ads-accounts.md`) bound to a social set by an admin with a
  role on the staging Meta app. `ads_read` is used with standard access through app roles;
  Advanced Access through App Review is only needed for ad accounts of people without a role.
- `values-staging.yaml` turns the CronJob on (`adSpendSync.enabled`, name `ad-spend-sync`) with
  `AD_SPEND_SYNC_ENABLED: "true"`. It is safe before an ad account is bound: `helm upgrade
  --wait` doesn't wait for CronJobs, the migration hook creates the tables before the first run,
  the ServiceAccount (`connector-worker`) and both Secrets already exist, and a run with nothing
  due exits 0.
- Once bound: `POST /social-sets/{set}/ad-spend/sync` (or wait for the next run) and
  `GET .../ad-spend`, and keep the responses as evidence. The sandbox has no payment method, so
  its spend is 0.00 with real freshness; non-zero spend needs a funded NRC ad account (NRC-50).
- Check a run: `kubectl -n nrc-marketing get jobs -l app.kubernetes.io/component=ad-spend-sync`,
  then the job's log line `ad spend sync finished synced=... failed=... throttled=...`.
- Check on staging what this code reads leniently: the `results` shape
  (`[{"indicator", "values": [{"value"}]}]`), time formats, and whether deleted campaigns' days
  still come back from Insights.

## Meta API version and sources

Graph/Marketing API `v26.0`, pinned by `META_GRAPH_VERSION` as in NRC-51 (Meta's pages show v27.0
and v25.0 in examples). Checked 4 Dec 2026:

- Insights API overview (`ads_read`, insights edge per object):
  https://developers.facebook.com/docs/marketing-api/insights
- Ad account insights reference (`level`, `time_increment`, `time_range`, `date_preset=maximum`
  up to 37 months, `spend`, `impressions`, `clicks`, `results`, `cost_per_result`):
  https://developers.facebook.com/docs/marketing-api/reference/ad-account/insights/
- Campaign reference (`effective_status` values, `daily_budget`, `lifetime_budget`,
  `start_time`, `stop_time`): https://developers.facebook.com/docs/marketing-api/reference/ad-campaign-group/
- Ad set reference (`daily_budget`, `lifetime_budget`, `end_time`, `effective_status`):
  https://developers.facebook.com/docs/marketing-api/reference/ad-campaign
- Rate limiting (usage headers, error codes 4, 17, 613, 80000-80014, backoff):
  https://developers.facebook.com/docs/marketing-api/overview/rate-limiting
- Currencies and offsets: https://developers.facebook.com/docs/marketing-api/currencies

Meta's pages do not state the unit of budget fields; minor units (cents) is how the Marketing
API has always reported them and matches the examples (`daily_budget=1000`). Confirm on staging
against Ads Manager.
