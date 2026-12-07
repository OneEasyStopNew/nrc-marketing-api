# Analytics (NRC-45)

Backend for the NRC-46 dashboards: generation, validation and social-post figures. Each source
reports how fresh it is. A figure the API can't produce yet comes back as `unavailable` with a
reason and the tickets it waits on. It is never sent as zero.

Contract: `contracts/openapi.json` (tag `analytics`). Examples: `contracts/examples/analytics.json`.

## Endpoints

All are `GET`, read-only, under `/v1/marketing/analytics`, and need `X-Tenant-Id`.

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
- No new tables or grants: `marketing_app` already reads all four sources.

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
| Async exports, retention policy | Not built | Planned with the NRC-46 export work |

When a section goes live, its type changes from `Unavailable` to `<Section> | Unavailable`
(discriminated by `status`), so the frontend's `status` check keeps working.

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
