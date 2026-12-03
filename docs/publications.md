# Publishing to Facebook Pages (NRC-14)

A publisher sends an approved creative version to a connected Facebook Page, now or at a local
time, and sees the confirmed outcome. Builds on NRC-13 (connected accounts, encrypted Page
tokens), NRC-31 (social sets, the publish gate, the capability registry) and NRC-6 (the durable
job/outbox worker). Instagram runs on the same records and worker:
[instagram-publishing.md](instagram-publishing.md) (NRC-15). Frontend samples:
`contracts/examples/publications.json` and `instagram_publications.json`.

## API (role `publisher`, capability `publication:manage`)

| Call | What it does |
|---|---|
| `POST /publications` | `creative_id`, `creative_version`, `approval_id`, `approval_manifest_hash`, `channel_account_id`, `content_type` (`text`, `image`, `short_video`, `multi_image`, `story`), `asset_id` (single media) or `asset_ids` (`multi_image`, in order), and `publish_now: true` or `scheduled_local_time` + `timezone` (IANA). `Idempotency-Key` required. Answers `202` after the publication, attempt 1, its carrier job and the dispatch event are committed. |
| `GET /publications`, `GET /publications/{id}` | Newest first, filters `state`, `creative_id`, `channel_account_id`. Readers see only their studies and accounts their groups can see (others are 404). Reading never calls Meta. |
| `POST /publications/{id}/reschedule` | `If-Match` version. QUEUED or SCHEDULED only. |
| `POST /publications/{id}/cancel` | `If-Match`. Refused once the post may be live (`details.residual_risk`). |
| `POST /publications/{id}/retry` | `If-Match`. FAILED or BLOCKED only; a new attempt. Never for UNKNOWN. |
| `POST /publications/{id}/reconcile` | UNKNOWN: `lookup`, `confirmed_published` (+ post id, verified with Meta), `confirmed_not_published`. See the runbook. |
| `GET /publishing-controls`, `POST .../pause`, `POST .../resume` | Tenant emergency pause. |

At scheduling the API runs, in order: the approval guard (NRC-12), visibility of the creative and
account, the time (refused: unknown zone, a time skipped or repeated by a DST change, under
`PUBLICATION_MIN_LEAD_SECONDS` or over `PUBLICATION_MAX_SCHEDULE_DAYS`), the content checks
(current version, study recruiting, brief PASS against the active policy, caption for text, media
type and media authorization), and NRC-31's `evaluate`, whose `DispatchAuthorization` is stored.
One live publication per version and account (`PUBLICATION_EXISTS`).

## States

```mermaid
stateDiagram-v2
    [*] --> QUEUED: publish now
    [*] --> SCHEDULED: local time + zone
    [*] --> BLOCKED: no approval guard (NRC-12 not wired)
    QUEUED --> VALIDATING: due, not paused, account not backing off
    SCHEDULED --> VALIDATING
    VALIDATING --> BLOCKED: a check refused (nothing sent)
    VALIDATING --> SUBMITTING: all checks passed, committed before the Meta call
    SUBMITTING --> QUEUED: Meta certainly refused, retryable (per-account backoff)
    SUBMITTING --> FAILED: Meta rejected it, or retries used up
    SUBMITTING --> BLOCKED: token invalid or permission missing
    SUBMITTING --> PROCESSING: Meta accepted (ids stored)
    SUBMITTING --> UNKNOWN: timeout or unreadable answer after sending
    PROCESSING --> PUBLISHED: Meta confirms (permalink from Meta)
    PROCESSING --> FAILED: video processing failed
    PROCESSING --> UNKNOWN: not confirmed within PUBLICATION_PROCESSING_TIMEOUT_SECONDS
    UNKNOWN --> PUBLISHED: lookup by recorded id, or a person's post id verified
    UNKNOWN --> FAILED: lookup proves nothing was published, or a person confirms it
    QUEUED --> CANCELLED
    SCHEDULED --> CANCELLED
    BLOCKED --> QUEUED: retry
    FAILED --> QUEUED: retry
```

`state_code` says why it is BLOCKED/FAILED/UNKNOWN, or why it still waits
(`PUBLISHING_PAUSED`, `ACCOUNT_BACKOFF`, `ACCOUNT_DAILY_LIMIT`, `PROVIDER_RETRY`). Block codes:
`app/services/publication_checks.py` (`BlockReason`) plus NRC-31's `DispatchBlock` values.

## Dispatch (connector worker)

`uv run python -m app.workers.connector` now also handles `publication.dispatch` events. For each:

1. The event's `schedule_version` and attempt must be current, else it is suppressed (a
   reschedule, cancel or retry can never be undone by an old or duplicate event).
2. Due? Paused (`PUBLISHING_PAUSED` or the tenant pause)? Later than
   `PUBLICATION_MISSED_WINDOW_SECONDS` (BLOCKED `SCHEDULE_MISSED`)? Account backing off or over
   `PUBLICATION_MAX_PER_ACCOUNT_PER_DAY`? Then QUEUED/SCHEDULED to VALIDATING, committed.
3. One transaction: the approval guard first, then the publication row lock and version guard,
   `dispatch_gate.check_dispatch` (records DISPATCH_ALLOWED/BLOCKED), the content and media
   checks again and the Page token; then SUBMITTING, committed before Meta is called.
4. Meta call. Ids are stored as soon as Meta returns them (for a reel the video id before the
   upload). PUBLISHED only after a lookup confirms it; the permalink is Meta's.

A timeout after the request may have reached Meta is UNKNOWN, never a resend. With a recorded id
the worker looks it up; without one it stops for a person (runbook below).

**Schedule authority.** The publication row is the schedule; its outbox event's `available_at`
is the timer, so a restarted worker loses nothing. `repair_schedules` (every
`PUBLICATION_RECONCILE_INTERVAL_SECONDS` in the worker loop) re-creates the event of any due
publication that has none for its current `schedule_version` (via the
`publications_needing_dispatch()` SECURITY DEFINER function). **EventBridge Scheduler** (infra,
not built): on create, reschedule and retry, `app.services.publications.dispatch_event` is where a
one-time schedule named `pub-<id>-v<schedule_version>` at `dispatch_at` would be created; its
target only nudges the worker (SQS). The database stays the authority: stale versions are
suppressed and `repair_schedules` covers any schedule EventBridge loses.

**Metrics** (one log line each, with `publication`, `attempt`, `tenant`, `account`,
`correlation_id` = the creating request's `X-Request-Id`): `publication.due_to_submit_lag_ms`
(also stored on the attempt), `publication.outcome_unknown` (ERROR), `publication.delivery_confirmed`
(ms from due to confirmed), `publication.blocked`, `publication.failed`. Target p95 due-to-submit
under 60 s; the floor is `WORKER_POLL_INTERVAL_SECONDS` plus the checks. Not load-tested yet.

**Emergency and restore-time pause.** Tenant: `POST /publishing-controls/pause`. All tenants:
`PUBLISHING_PAUSED=true` and restart the workers. After a database restore, set
`PUBLISHING_PAUSED=true` before any worker starts (the restored pause rows are from backup time),
check the queue, then lift it; anything past the missed window becomes `SCHEDULE_MISSED` for a
person to retry instead of posting late.

## Meta calls (Graph API, pinned `META_GRAPH_VERSION=v26.0`; v27.0 is current, endpoints unchanged)

| Content | Calls |
|---|---|
| text | `POST /{page}/feed` (`message`) |
| image | `POST /{page}/photos` (`url` = 15-minute signed S3 URL, `caption`); JPEG/PNG, 10 MB |
| short video | Page Reel: `POST /{page}/video_reels` start, `rupload.facebook.com` hosted `file_url`, finish `video_state=PUBLISHED`, then `GET /{video}?fields=status`; MP4, 3-90 s, 9:16; 30 API reels per Page per 24 h |
| confirm | `GET /{post}?fields=id,permalink_url,is_published` |

Docs checked 1 Dec 2026: developers.facebook.com/docs/pages-api/posts,
/docs/graph-api/reference/page/photos, /docs/graph-api/reference/page/videos,
/docs/video-api/guides/reels-publishing, /docs/graph-api/guides/error-handling. Token in the
`Authorization` header plus `appsecret_proof`; nothing Meta returns is logged except ids, codes and
`x-fb-trace-id`. Permissions are NRC-13's (`pages_manage_posts`, `pages_read_engagement`,
`pages_show_list`).

## Setup

- `PUBLISHING_MODE`: `off` (default; due posts BLOCKED `PUBLISHING_DISABLED`), `simulator`
  (local/demo only; posts live in worker memory, ids start with 9000, permalinks on
  `simulated-facebook.invalid`), `live` (the operational enablement; the worker refuses to start
  until the approval guard is wired, and without `META_APP_SECRET`, `TOKEN_ENCRYPTION_KEY` or
  `AWS_S3_BUCKET`).
- The worker now needs `TOKEN_ENCRYPTION_KEY` (to open Page tokens) and the bucket (to sign media
  URLs); on staging both come from Secrets Manager / the IAM role like the API's.
- Migration `2f8f82d7391c` (after NRC-31's `b7d1e4a9c352`): four tables with RLS. The worker's
  reads on `creatives`, `study_snapshots`, `validation_runs` (NRC-7) and `policy_bundles` (NRC-4)
  come from those revisions; this one leaves them alone. Rollback: `alembic downgrade
  b7d1e4a9c352` drops the publication history; live posts stay on Facebook.
- `tzdata` is a dependency so DST rules are the same everywhere (Windows has none built in).

## Approval guard (NRC-12) and how it gets wired

`app/services/publication_approval.py` defines `ApprovalGuard` with exactly the signature of
NRC-12's `app.services.approvals.assert_dispatch_allowed(db, tenant_id, approval_id, *, now=None)`
and a clearance with its fields (`approval_id`, `creative_id`, `creative_version`,
`manifest_sha256`, `asset_id`). Both the API and the worker call it first in their transaction,
because on refusal it commits its own invalidation evidence; a `NotFoundError` becomes
`APPROVAL_NOT_FOUND`, its 409 (`APPROVAL_NOT_FRESH`, `details.stale_reasons`) becomes a BLOCKED
publication with that code, and a clearance for another version, hash or asset is
`APPROVAL_MISMATCH`. Today `build_approval_guard()` returns `None`: new publications are recorded
BLOCKED (`APPROVAL_GUARD_UNAVAILABLE`), retry answers 409, and the worker blocks anything due. Real
dispatch stays disabled until then.

When NRC-12 and this branch meet in main:

1. `build_approval_guard()` returns `assert_dispatch_allowed` (one import, one line) and
   `APPROVAL_GUARD_WIRED = True`.
2. A migration grants `marketing_worker` what the guard touches: SELECT on `approvals`, INSERT on
   `approval_invalidations`, UPDATE on `creatives` (for its `FOR UPDATE` lock); and a foreign key
   from `publications.approval_id` to `approvals.id`.
3. Swap the test `FakeGuard` for NRC-12's real guard in one end-to-end test.

## Simulated, pending, out of scope

- **Simulated:** all tests use a fake Meta (`tests/publication_world.py`) and a fake NRC-12
  guard; no test touches the network. `PUBLISHING_MODE=simulator` is labelled the same way.
- **Pending, needs the team:** real test posts (text, image, reel) on a test Page with the Meta
  app in development mode (app id/secret and a Page admin added as app tester), redacted traces
  from them, and confirming the reel status field values and `post_id` on finish against the real
  API. Short video via hosted `file_url` needs Meta to reach the signed S3 URL. Uploads of video
  files are not accepted yet (NRC-3 takes images only), so short video works with assets added
  by other means.
- **Pending, other tickets:** NRC-12 wiring (above). Authenticated Meta webhooks with
  deduplication need App Review webhooks setup (the state machine already only moves forward).
  Removing a live post after an edit (`delete` capability) is not built: cancel answers with the
  residual risk instead. Load validation of the 60 s p95 target. Frontend screens (Praneeth).
- Instagram single image and Reels: NRC-15, [instagram-publishing.md](instagram-publishing.md). Instagram carousels and Stories, Facebook multi-photo posts and Page Stories: NRC-32, [meta-formats.md](meta-formats.md). Facebook long video: not built.
