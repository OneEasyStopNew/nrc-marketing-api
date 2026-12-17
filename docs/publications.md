# Publishing to Facebook Pages (NRC-14)

A publisher sends an approved creative version to a connected Facebook Page, now or at a local
time, and sees the confirmed outcome. Builds on NRC-13 (connected accounts, encrypted Page
tokens), NRC-31 (social sets, the publish gate, the capability registry) and NRC-6 (the durable
job/outbox worker). Instagram runs on the same records and worker:
[instagram-publishing.md](instagram-publishing.md) (NRC-15). Frontend samples:
`contracts/examples/publications.json` and `instagram_publications.json`. One post to several
accounts with one approval: [publication-batches.md](publication-batches.md) (NRC-68).

## API (role `publisher`, capability `publication:manage`)

| Call | What it does |
|---|---|
| `POST /publications` | `creative_id`, `creative_version`, `approval_id`, `approval_manifest_hash`, `channel_account_id`, `content_type` (`text`, `image`, `video`, `short_video`, `multi_image`, `story`; left out, the approved post format's: `image` for `feed_image`, `story` for `story_image`, `short_video` for `short_video`, `video` for `feed_video`), `asset_id` (single media) or `asset_ids` (`multi_image`, in order), and `publish_now: true` or `scheduled_local_time` + `timezone` (IANA). `Idempotency-Key` required. Answers `202` after the publication, attempt 1, its carrier job and the dispatch event are committed. |
| `GET /publications`, `GET /publications/{id}` | Newest first, filters `state`, `creative_id`, `channel_account_id`. Readers see only their studies and accounts their groups can see (others are 404). Reading never calls Meta. |
| `POST /publications/search` | The Publications page: filters, sort, page, tab counts and calendar days, in the UI's shape. Read only, no `Idempotency-Key`. See `docs/publications-search.md`. |
| `POST /publications/{id}/reschedule` | `If-Match` version. QUEUED or SCHEDULED only. |
| `POST /publications/{id}/cancel` | `If-Match`. Refused once the post may be live (`details.residual_risk`). |
| `POST /publications/{id}/retry` | `If-Match`. FAILED or BLOCKED only; a new attempt. Never for UNKNOWN. |
| `POST /publications/{id}/reconcile` | UNKNOWN: `lookup`, `confirmed_published` (+ post id, verified with Meta), `confirmed_not_published`. See the runbook. |
| `GET /publishing-controls`, `POST .../pause`, `POST .../resume` | Tenant emergency pause. |

At scheduling the API runs, in order: visibility of the account, that `content_type` fits the
version's post format (`CONTENT_TYPE_MISMATCH`, below), the approval guard (NRC-12) for
this account, visibility of the creative, the time (refused: unknown zone, a time skipped or repeated by a DST change, under
`PUBLICATION_MIN_LEAD_SECONDS` or over `PUBLICATION_MAX_SCHEDULE_DAYS`), the content checks
(current version, study recruiting, brief PASS against the active policy, caption for text, media
type and media authorization), and NRC-31's `evaluate`, whose `DispatchAuthorization` is stored.
One live publication per version and account (`PUBLICATION_EXISTS`).

Validation-only posts (NRC-40): send `creative_kind: client_creative` with the client creative
id and an approval of it. The content checks then use the version's passing report instead of
the brief and caption runs (`VALIDATION_NOT_CURRENT` otherwise). Lists, search and the worker
show `creative_kind`. Instagram refuses client uploads (`MEDIA_NOT_INSTAGRAM_READY`) until they
can be converted.

## States

```mermaid
stateDiagram-v2
    [*] --> QUEUED: publish now
    [*] --> SCHEDULED: local time + zone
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
| text | `POST /{page}/feed` (`message` = the version's caption; no photo call) |
| image | `POST /{page}/photos` (`url` = 15-minute signed S3 URL, `caption`); JPEG/PNG, 10 MB |
| short video | Page Reel: `POST /{page}/video_reels` start, `rupload.facebook.com` hosted `file_url`, finish `video_state=PUBLISHED`, then `GET /{video}?fields=status`; MP4, 3-90 s, 9:16; 30 API reels per Page per 24 h |
| video (feed video) | `POST /{page}/videos` with `file_url` (signed S3 URL), `description` (the caption), `published=true`; answers the video id only, kept as `provider_media_id` (no post id, so no permalink). Then `GET /{video}?fields=status`; `ready` is published. One call makes it visible, so a lost answer is UNKNOWN and waits for a person. MP4 only; Meta states no size, duration or codec limit for this endpoint (unverified, see the record's note) |
| confirm | `GET /{post}?fields=id,permalink_url,is_published` |

Docs checked 1 Dec 2026: developers.facebook.com/docs/pages-api/posts,
/docs/graph-api/reference/page/photos, /docs/graph-api/reference/page/videos,
/docs/video-api/guides/reels-publishing, /docs/graph-api/guides/error-handling. Token in the
`Authorization` header plus `appsecret_proof`; nothing Meta returns is logged except ids, codes and
`x-fb-trace-id`. Permissions are NRC-13's (`pages_manage_posts`, `pages_read_engagement`,
`pages_show_list`).

## Setup

- `PUBLISHING_MODE`: `off` (default; due posts BLOCKED `PUBLISHING_DISABLED`), `simulator`
  (`APP_ENV=local` or `demo` only; the demo fallback below), `live` (the operational enablement;
  the worker refuses to start without the approval guard, `META_APP_SECRET`,
  `TOKEN_ENCRYPTION_KEY` or `AWS_S3_BUCKET`). `GET /publishing-controls` returns the mode
  (`publishing_mode`) so the UI can show a simulator banner.
- The worker now needs `TOKEN_ENCRYPTION_KEY` (to open Page tokens) and the bucket (to sign media
  URLs); on staging both come from Secrets Manager / the IAM role like the API's.
- `PUBLICATION_SUBMIT_TIMEOUT_SECONDS` (default 45, below `WORKER_LEASE_SECONDS`): read timeout
  of the Graph calls that create or upload. Meta fetches the image from the signed URL before it
  answers `/photos`, so the worker's `HTTP_TIMEOUT_SECONDS` (5 s) is too short there; lookups
  keep it. First real post on staging: `docs/first-real-post.md`.
- Migration `2f8f82d7391c` (after NRC-31's `b7d1e4a9c352`): four tables with RLS. The worker's
  reads on `creatives`, `study_snapshots`, `validation_runs` (NRC-7) and `policy_bundles` (NRC-4)
  come from those revisions; this one leaves them alone. Rollback: `alembic downgrade
  b7d1e4a9c352` drops the publication history; live posts stay on Facebook.
- Migration `d8a41f6c2b37` (NRC-49, after `2f8f82d7391c`): the worker grants for the approval
  guard, the `publications.approval_id` foreign key (added `NOT VALID`, see the migration) and the
  `simulated` flags. Migration order of the combined branch: `docs/merge-order.md`.
- `tzdata` is a dependency so DST rules are the same everywhere (Windows has none built in).

## Approval guard (NRC-12), wired in NRC-49

`build_approval_guard()` returns NRC-12's `app.services.approvals.assert_dispatch_allowed` and
`APPROVAL_GUARD_WIRED` is true, so `PUBLISHING_MODE=live` may start. The API (create, retry) and
the worker call it first in their transaction with the publication's placement
(`publication_placement`): channel and account from the publication, audience and site from the
version (NRC-2), and the link the post carries (none: posting a link is not built).

| Guard answer | Publication |
|---|---|
| unknown approval | `APPROVAL_NOT_FOUND` |
| stale (it committed its invalidations first) | `APPROVAL_NOT_FRESH`, `details.stale_reasons` |
| approved for another account, audience, site or link | `APPROVAL_PLACEMENT_MISMATCH`, `details.fields` |
| approval or publication names no account | `APPROVAL_PLACEMENT_MISSING` |
| `content_type` is not the approved post format's placement | `CONTENT_TYPE_NOT_APPROVED`, `details.post_format`, `details.approved_content_types` |
| cleared, but for another version, manifest hash or media | `APPROVAL_MISMATCH` |

At scheduling these are a 409 `PUBLICATION_NOT_ALLOWED` with `details.reason`; in the worker the
publication is BLOCKED with that `state_code` and nothing is sent. A clearance covers exactly the
approved media in order (`asset_ids`): a `feed_image` approval covers the image post, not a
caption-only text post of the same version.

`content_type` must fit the version's `post_format`: `text` goes with the `text` post format
only (Facebook), and a `text` version goes out only as `text`. Anything else is
`CONTENT_TYPE_MISMATCH` (`details.content_type`, `details.post_format`), checked before the
guard at scheduling (when `content_type` is sent) and again in the worker. A `text` approval
publishes as `text` only, and `content_type` left out is `text` for it.

**Feed or Story (NRC-32).** The approved manifest's `placement.post_format` decides it, never
the live version: a `story_image` approval publishes as `story` only, a `feed_image` approval as
a feed post (`image`; `multi_image` and `short_video` also need the approved media to match,
so in practice `image`) and never as `story`. A `feed_video` approval (a 1:1, 4:5 or 16:9 video, NRC-9) publishes as `video` only, and a
`short_video` approval (9:16) as `short_video` only. Checked at create and retry, and by the
worker right before the call that can make the post visible, so a mismatched publication
scheduled before this check existed is BLOCKED there with nothing sent. Retrying it is refused
too: cancel it and schedule it again in the approved format. To find any still waiting:

```sql
SELECT p.id, p.state, p.content_type, a.manifest -> 'placement' ->> 'post_format' AS approved
FROM publications p JOIN approvals a ON a.id = p.approval_id
WHERE p.state IN ('QUEUED', 'SCHEDULED', 'BLOCKED')
  AND (p.content_type = 'story') <> (a.manifest -> 'placement' ->> 'post_format' = 'story_image');
```

Consequences to know for the demo:
- An image creative (`feed_image`, `story_image`) is approved with its image and published as an
  `image` (or `story`) post of that image. A Facebook `text` creative is approved without an image
  (brief and caption runs only; no caption is `CAPTION_MISSING`) and published as a `text` post
  with no `asset_id`. The approval is for one
  account on the version's channel: a Facebook approval never covers Instagram and the other way
  round (`APPROVAL_PLACEMENT_MISMATCH`, `fields: ["channel", "channel_account_id"]`).
- A version with a `destination_url` is refused (`APPROVAL_PLACEMENT_MISMATCH`, `fields:
  ["destination_url"]`) because the post would go out without the approved link. This holds for
  text posts too: the feed call sends `message` only, no `link`. Leave the link
  empty for demo creatives, or build link posting.
- Approving an image needs its stored image validation (NRC-8, `IMAGE_NOT_VALIDATED` otherwise).

NRC-14 also compares the placement the guard cleared with the publication's (same rules), so a
guard that stopped checking still could not send elsewhere.

Tests: `tests/test_publication_approval_e2e.py` runs the real guard in the API and the worker
(as `marketing_worker`), including two Pages the publisher may use where only the reviewed one is
eligible. `tests/test_publication_guard_races.py` lets the approval expire while the dispatch
waits for the creative's row lock (committed data, the guard's clock injected through
`Publishing.guard`): BLOCKED, nothing sent. The other publication tests keep `FakeGuard`.

## Demo fallback: PUBLISHING_MODE=simulator

If the Meta app and test Page are not ready, the demo publishes to the simulator. Everything up to
the send is real (approval, guard, publish gate, content checks, token decrypt); only the Meta call
is simulated, and it is labelled everywhere:

- API: the publication and its attempt have `simulated: true`; a published one has `state_code`
  `SIMULATED` and a `state_message` starting `SIMULATED: PUBLISHING_MODE=simulator (demo
  fallback)`; permalinks are on `https://simulated-facebook.invalid/`, post ids contain `9000`.
  `GET /publishing-controls` says `"publishing_mode": "simulator"`.
- Logs: a WARNING at worker start and one per send (`publication SIMULATED ... nothing is sent to
  Facebook`).
- Only with `APP_ENV=local` or `demo` (settings refuse it elsewhere). Simulated posts live in the
  worker's memory: run one worker replica and don't restart it during the demo.
- Without Meta no real Page can be connected, so add a labelled one:
  `uv run python -m scripts.seed_simulated_page --tenant-id <tenant> --by <operator>` (database
  owner, worker's `TOKEN_ENCRYPTION_KEY`). It is named `<name> (SIMULATED)` and must be added to a
  social set with a PUBLISH group before anyone can publish to it. Add `--instagram` to also add a
  labelled Instagram account linked to that Page, so Instagram posts can be tried the same way.

## Threads, LinkedIn and X (NRC-34, NRC-36, NRC-71)

An approval of a Facebook or Instagram text or feed image draft may also cover Threads, LinkedIn
and X accounts (`CROSS_NETWORK_FORMATS` in `app/services/approval_placement.py`):

| Draft | Threads | LinkedIn | X |
| --- | --- | --- | --- |
| text | yes | yes | yes |
| text with a link | yes, sent as `link_attachment` | `ACCOUNT_FORMAT_NOT_SUPPORTED` | same as LinkedIn |
| feed image | if the image type and size fit | same | same |
| feed image list (NRC-32) | carousel, 2-20 images | multi-image post, 2-20 images | `ACCOUNT_FORMAT_NOT_SUPPORTED` |
| story, video, image with a link | `ACCOUNT_FORMAT_NOT_SUPPORTED` | same | same |

An image list (`PUT /creatives/{id}/media-items`) goes out as one post with `content_type`
`multi_image` and the approved `asset_ids` in the approved order; another order or another set
is `APPROVAL_MISMATCH`. Each network's own rule judges the list for its account: its
`multi_image` count (`MEDIA_ITEMS_NOT_SUPPORTED` with `channel_account_id`), and each image's
type and size (the same code with `asset_id` and `position`; Threads' carousel rule lists no
types, so its image rule's JPEG/PNG and 8 MB apply). Each image still needs its own image run
(`IMAGE_NOT_VALIDATED` with `position`). X's multi-image rule is not enabled, so X takes no list.
The worker sends Threads a carousel (one item container per image, then the carousel container)
and LinkedIn a multi-image post (one upload per image), in the approved order.

A Threads text post carries the version's link (`destination_url`) as `link_attachment` while
Threads' `link` rule is enabled (`sends_link`): the dispatch placement then names the link, so
the guard compares it with the approved one. Elsewhere a version with a link is still not
covered (`APPROVAL_PLACEMENT_MISMATCH`), as before.

The caption is counted as each network counts it (X weighted, 280; Threads emoji as bytes, 500);
over the limit gives `CAPTION_TOO_LONG` at approval and `CAPTION_TOO_LONG` again before sending.
One cross-network account makes an `approval-manifest-v2` manifest; one account on the draft's
network keeps v1 and its hash.

The worker runs each send as steps (`app/workers/publication_steps.py`), keeping the network's
progress in `publication_attempts.provider_progress`. Before the visible call (X post, Threads
publish, LinkedIn post) it re-checks the approval and commits the progress, so a lost answer
ends in `UNKNOWN` and is reconciled from the stored ids, never posted twice. A lost connection
ends in `BLOCKED` with `ACCOUNT_TOKEN_INVALID`. X stays refused (`ACCOUNT_NOT_PUBLISHABLE`,
`connection_state` `waiting_for_platform_approval`) until it leaves `WAITING_FOR_PLATFORM_APPROVAL`.
Live sends need `PUBLISHING_MODE=live` and each network's app settings (`docs/threads-accounts.md`,
`docs/linkedin-accounts.md`, `docs/x-accounts.md`); without them the post is `BLOCKED` with
`PUBLISHING_DISABLED`.

## Simulated, pending, out of scope

- **Simulated:** all tests use a fake Meta (`tests/publication_world.py`); most use a fake NRC-12
  guard, the end-to-end tests the real one. No test touches the network.
- **Pending, needs the team:** real test posts (text, image, reel) on a test Page with the Meta
  app in development mode (app id/secret and a Page admin added as app tester), redacted traces
  from them, and confirming the reel status field values and `post_id` on finish against the real
  API. Short video via hosted `file_url` needs Meta to reach the signed S3 URL. Uploads of video
  files are not accepted yet (NRC-3 takes images only), so short video works with assets added
  by other means.
- **Pending, other tickets:** NRC-8 stored image validation (approving any image). Posting the
  version's link on Facebook, LinkedIn and X (Threads text posts carry it). Authenticated Meta webhooks with
  deduplication need App Review webhooks setup (the state machine already only moves forward).
  Removing a live post after an edit (`delete` capability) is not built: cancel answers with the
  residual risk instead. Load validation of the 60 s p95 target. Frontend screens (Praneeth).
- Instagram single image and Reels: NRC-15, [instagram-publishing.md](instagram-publishing.md). Instagram carousels and Stories, Facebook multi-photo posts and Page Stories: NRC-32, [meta-formats.md](meta-formats.md). Facebook and Instagram feed video: NRC-9, [feed-video.md](feed-video.md). Facebook long video beyond that: not built.
