# Analytics (NRC-45)

Backend for the NRC-46 dashboards: generation, validation and social-post figures. Each source
reports how fresh it is. A figure the API can't produce yet comes back as `unavailable` with a
reason and the tickets it waits on. It is never sent as zero.

Contract: `contracts/openapi.json` (tag `analytics`). Examples: `contracts/examples/analytics.json`
and, for exports, `contracts/examples/analytics_exports.json`.

## Endpoints

The reads are `GET`, under `/v1/marketing/analytics`, and need `X-Tenant-Id`. Exports are
further down.

| Path | What |
|---|---|
| `/generation` | Image jobs: outcomes, failed attempts, durations, failure codes, models, daily series, credits, provider spend |
| `/validation` | Validation runs: outcomes and rates, per input kind, rule issues, coverage gaps, correction cycles, daily series |
| `/social` | Approvals, publications, engagement, per-post usage (all unavailable for now) and the eight-network metric map |

Filters (query, all routes; unknown parameters get a 422):

- `from_date`, `to_date`: local calendar days, `to_date` inclusive, at most 366 days.
- `time_zone`: required IANA name (`Asia/Kolkata`, `America/New_York`, `UTC`). The database
  turns the days into UTC bounds (`window.start_at`, exclusive `window.end_at`) and buckets
  `daily` by local day, so DST days are 23 or 25 hours long. An unknown zone gets
  422 `UNKNOWN_TIME_ZONE`.
- `study_id`: optional; one of your studies, otherwise 404.

Access:

- `analytics:read` (reviewer, policy admin, publisher, admin). Creators get 403, and so does
  the policy approver role from NRC-4 until we decide it should see dashboards.
- Provider spend also needs `spend:read` (admin only). Without it `spend` is
  `unavailable / NOT_PERMITTED` and every other figure is unchanged.
- Figures cover your tenant (RLS plus an explicit tenant filter) and your studies only. A
  member of another tenant gets 403.
- Responses send `Cache-Control: no-store`.

## How figures are made

- The API aggregates in SQL, straight from `jobs`, `credit_reservations`, `assets` and
  `validation_runs` (CTE, `FILTER`, `percentile_cont`, `jsonb_array_elements` for rule results
  and coverage gaps). Python never loops over rows; it only fills zero days in the daily series.
- There are no projection tables. Every job and run is one row, created once per
  Idempotency-Key, and worker events only move a job's state. A replayed request or a
  redelivered event therefore cannot count twice, and reading the same window twice gives the
  same figures.
- Queries are bounded: at most 366 days, top-N lists (10 failure codes, 20 models, 20 rule
  issues, 10 gap rules), and the indexes `(tenant_id, created_at)` on `jobs` and
  `validation_runs` (migration `c4e8a2f61d37`, built `CONCURRENTLY`).
- The reads need no new tables or grants: `marketing_app` already reads all four sources. Exports
  add `analytics_exports` (migration `301954e06776`).

## Freshness (`sources`)

Each source is either `live` or `unavailable`.

- `as_of`: when the request read the data. Everything committed before it is counted.
- `latest_record_at`: the newest change in that source inside the window and scope.
- `unsettled_records`: rows that can still change. For jobs, those not SUCCEEDED, FAILED or
  CANCELLED (UNKNOWN included). For credits, those RESERVED or HELD.
- `complete` is true only when `window.period_closed` and nothing is unsettled.

The UI should label figures "as of `as_of`" and flag a source that isn't complete as partial.

## KPI dictionary

| Figure | Definition |
|---|---|
| jobs | Image jobs created in the window (one per accepted request) |
| success_rate | succeeded / (succeeded + failed); null when both are 0 |
| failed_attempts | Sum of `jobs.attempt_count`: provider calls refused or failed before the provider accepted the request |
| durations | `completed_at - created_at` of SUCCEEDED jobs: mean, p50, p95, max (ms) |
| credits | Credit units (not money) by reservation state; outstanding = RESERVED + HELD |
| ledger_committed_usd | The provider-reported cost of each committed job, or its estimate when the provider reported none. This is the rule `spend.settle` applies, so the total over all tenants equals `provider_spend.committed_usd_micros` / 1,000,000 |
| provider_reported_usd | Committed jobs whose provider status stated a cost |
| estimate_only_usd | Committed jobs without a stated cost: their estimate, never called actual |
| reserved_usd | Estimates still reserved: in flight or outcome UNKNOWN |
| pass / fail / needs_review rate | Count / finished runs; null when there are no finished runs |
| rule_issues | Per rule id: FAIL, NEEDS_REVIEW and UNABLE_TO_ASSESS results across runs |
| coverage | Runs with gaps, total gaps, gaps per rule (null = whole run), runs without a policy context manifest |
| corrections | Per item (one creative's brief or text) in the window: passed on its first run, passed after a later run, never passed; revalidation runs = runs after the first |

Money wire format (the API's one format for money): a USD amount as a JSON **string** with
exactly six decimal places, e.g. `"0.094000"` (OpenAPI `type: string`; at most 8 integer
digits). Parse it with a decimal type, never a float. The ledger stores integer micro-USD;
the API moves the decimal point six places (`Decimal(micros).scaleb(-6)`), so there is no
division, rounding or float anywhere, and `"0.094000"` is exactly 94,000 micro-USD. Rates are
4-decimal ratios (JSON numbers).
Validation PASS is not an approval. Generated, validated, approved and published counts are
kept apart.

Since NRC-7 (#31) a brief or caption check is a worker job: its run is stored once, finished,
when the worker is done (or copied at once from an equal finished run, which counts as a run of
its own). A check still queued or running is a job, not a run, so it is counted once its run is
stored; a request that joins an in-flight equal check shares that one run; a validation job that
fails before checking stores no run and is not counted. Validation jobs never appear in the
generation figures, which read `image_generation` jobs only.

## What waits on other tickets

Each item below is sent as `unavailable` with these `depends_on` values.

| Figure | Waits on | How it plugs in |
|---|---|---|
| `validation.image`, `spend.cost_per_usable_output` | NRC-8 (Firoz) | Image validation stores runs linked to the checked asset. Then set `IMAGE_VALIDATION_LIVE` in `app/services/analytics/validation.py`; the image row comes from the same `by_input_kind` query. Usable output = generated asset with a PASS image run; cost per usable output = ledger committed / usable outputs |
| `spend.confirmed_billed`, `social.per_post_usage` | NRC-42 (Firoz) | Read the usage ledger's confirmed amounts per post and attempt, kept separate from the estimates here. Reused assets are charged once |
| `social.approvals` | NRC-12 | Count approvals bound to exact versions |
| `social.publications` | NRC-14, NRC-15 | Count confirmed publications only. Scheduled, processing, manual handoff and UNKNOWN never count as published |
| `social.engagement` | NRC-14/15 plus the connectors (NRC-33 to NRC-38) and provider access | Insights poll per connected account: bounded backfill, cursors, dedupe, per-account rate budget. Store metric, unit, window/time zone, API version, collection time and completeness. A missing permission or delayed metric is null, never 0 |
| `social.cost_per_published_post` | NRC-42 and NRC-14/15 | Needs confirmed publications and per-post usage with reuse allocation |

When a section goes live, its type changes from `Unavailable` to `<Section> | Unavailable`
(discriminated by `status`), so the frontend's `status` check keeps working.

## Exports

Prabhu, 10 Dec: the export API is NRC-45, the button and screen NRC-46. An export is a file of
the same three responses the reads return, built in the background.

| Call | What |
|---|---|
| `POST /exports` | Same filters as the reads (`from_date`, `to_date`, `time_zone`, `study_id`) in the body, plus `format` (`csv` default, or `json`). Needs `Idempotency-Key`. Answers 202 with the export in state `queued` and a `Location` header |
| `GET /exports/{id}` | State: `queued`, `running`, `ready`, `failed` (with `failure_code`) or `expired` |
| `GET /exports/{id}/download` | Ready only: a presigned link (5 minutes by default, never past the export's expiry) plus file name, size and SHA-256. 409 `ANALYTICS_EXPORT_NOT_READY` (details.state) before that, 410 `ANALYTICS_EXPORT_EXPIRED` after |

Example: Asha (admin) exports November for both her studies as CSV. She polls until `ready`,
opens the link, and gets `nrc-analytics-2026-11-01-to-2026-11-30.csv`. A week later the link
call answers 410 and the hourly sweep has deleted the file.

What is in the file:

- `json`: `{"export": {...filters, study_count, includes_spend, as_of}, "generation": ...,
  "validation": ..., "social": ...}`, each exactly what the read endpoint returns for those
  filters (a test compares them, `as_of` aside).
- `csv`: one row per figure, columns `report, section, item, metric, value`. List entries are
  named in `item` (a day, `provider/model`, a rule id). Null is an empty cell, never 0.
  Unavailable sections keep their `status`, `reason` and `depends_on` rows. Estimated and
  provider-reported spend are separate rows; `spend.confirmed_billed` stays unavailable.
  Text that starts with `=`, `+`, `-` or `@` gets a leading `'` so spreadsheets don't run it.
- Aggregates and filters only: no person's id or name, not even the requester's.

Scope and access:

- Same capability as the reads (`analytics:read`). The studies and spend visibility are fixed
  when the export is requested: spend is in the file only if the requester had `spend:read`.
- Only the requester sees an export, and only while their studies (and `spend:read`, if the
  file holds spend) still cover it. Anyone else in the tenant, or the same person in another
  tenant, gets 404. A non-member of the tenant gets 403.
- At most `ANALYTICS_EXPORT_MAX_ACTIVE_PER_TENANT` (3) queued or running per tenant; the next
  gets 429 `ANALYTICS_EXPORT_LIMIT_REACHED` (retryable).

How it runs:

- The request writes the `analytics_exports` row and an outbox event
  (`analytics_export.run`, no job) in one transaction. The connector worker leases it like any
  other event, binds the tenant (RLS), commits `running`, computes the figures with the same
  services as the reads, stores the file in the media bucket under
  `analytics-exports/<tenant>/<export>.<csv|json>` and marks it `ready` with `expires_at`.
- Retries: a storage failure is retried with backoff up to `WORKER_EVENT_MAX_ATTEMPTS` (5),
  then `failed` / `STORAGE_UNAVAILABLE`. A crashed run's lease expires and counts as a failed
  attempt; at the cap it is `failed` / `ATTEMPTS_EXHAUSTED`. The key is fixed per export, so a
  retry overwrites its own file, and a redelivered event finds the export done and changes
  nothing. A replayed POST returns the same export (`Idempotent-Replayed: true`).
- Retention: `ANALYTICS_EXPORT_RETENTION_SECONDS` (7 days, at most 30). A ready export past it
  reads as `expired` at once. The sweep (`python -m app.workers.analytics_exports`, CronJob
  `analyticsExportSweep`, hourly, off by default) marks it expired and deletes every version
  of the file; a failed delete is retried next run.
- Deploying the sweep needs a Pod Identity role with `s3:ListBucketVersions` and
  `s3:DeleteObjectVersion` on `analytics-exports/` (Prabhu). The worker already writes to the
  media bucket.

## Eight-network metric map (`social.channel_capabilities`)

`app/services/analytics/channel_metrics.py` maps views, impressions, reach, reactions,
comments, shares, saves, clicks and watch time for each network to `supported`, `restricted`,
`unsupported` or `unverified`, with the provider metric names. Nothing is collected yet
(`collecting: false`). Views mean different things on different networks (Facebook and
Instagram count every display, YouTube counts replays and autoplay, LinkedIn and Pinterest count
video views only), so the UI must not add up reach or views across networks.

NRC-31 (branch `feature/NRC-31-account-groups`) has the channel capability registry
(`app/services/channel_capabilities/`, `Network`, an `analytics` support flag per record). Once
both are on main, `AnalyticsNetwork` here should become NRC-31's `Network` and this map should hang
off each registry record. This branch doesn't depend on that code.

Checked on 2026-12-01 against the official docs:

| Network | API and version | Docs |
|---|---|---|
| Facebook | Graph API v27.0 (Page/Post insights) | developers.facebook.com/docs/graph-api/reference/v24.0/insights, /documentation/pages-api/platforminsights/page/deprecated-metrics, /docs/graph-api/changelog |
| Instagram | Graph API v27.0 media insights | developers.facebook.com/docs/instagram-platform/reference/instagram-media/insights |
| Threads | Threads API v1.0 | developers.facebook.com/docs/threads/insights |
| TikTok | Display API v2 | developers.tiktok.com/doc/tiktok-api-v2-video-object, /tiktok-api-v2-video-list, /tiktok-api-scopes |
| LinkedIn | Community Management API, LinkedIn-Version 202611 | learn.microsoft.com/en-us/linkedin/marketing/community-management/organizations/share-statistics, /shares/video-analytics-api |
| YouTube | Analytics API v2, Data API v3 | developers.google.com/youtube/analytics/metrics, /revision_history, /youtube/v3/docs/videos |
| Pinterest | API v5 (OpenAPI 5.32.0) | developers.pinterest.com/docs/analytics-and-reports/organic-reporting/, github.com/pinterest/api-description |
| Snapchat | Public Profile API v1 | developers.snap.com/marketing-api/Public-Profile-API/Metrics |

Still open in the provider docs, each marked `unverified`:

- Facebook comments and shares. They are probably Post fields rather than insights metrics.
- TikTok reach and watch time. The Business Organic API docs returned 403.
- Snapchat's OAuth scope name and data delay.

## Tests

`tests/test_analytics.py` covers:

- Counts, rates, durations, credits and the spend split.
- Roles (403, spend not permitted, 401) and tenant and study isolation (403, 404, no mixing).
- Time zones: the Asia/Kolkata day boundary and the 25-hour New York DST day.
- Freshness: unsettled jobs, open periods, complete windows.
- Filter validation (422).
- An idempotent job replay plus a redelivered worker event, with identical figures before and
  after, and a validation replay.
- Reconciliation of spend with `provider_spend` (SIMULATED provider).
- Unavailable sections, the eight-network map, and the example drift check.

`tests/test_analytics_exports.py` covers request to worker to ready to download, the JSON
matching the reads, spend kept apart and nulls left empty in the CSV, spend left out without
`spend:read`, cross-tenant 404/403, expiry on read and by the sweep, a storage outage, a crashed
run given up, idempotent retries (one row, one event, one file version) and the tenant limit.
