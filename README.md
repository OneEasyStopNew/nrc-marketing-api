# NRC Marketing backend

FastAPI service for the NRC Marketing journey (Jira epic NRC-29). This is the D1 foundation for the
13 Nov demo: login, tenant context, study snapshots, versioned creative drafts, the active policy and
the generation-eligibility check. The rest of the agreed contract is published, and its endpoints
return `501 NOT_IMPLEMENTED` until they ship.

Stack: Python 3.14, FastAPI, SQLAlchemy 2.1 (async, asyncpg), Alembic, PostgreSQL 17 with
row-level security, Cognito access tokens.

## Run locally

Needs Docker and [uv](https://docs.astral.sh/uv/).

```powershell
Copy-Item .env.example .env        # then set the two passwords and the URLs that use them
docker compose up -d --wait        # Postgres + pgvector on 127.0.0.1:5432
uv sync
uv run alembic upgrade head
uv run python -m scripts.seed_demo --tenant-name "NRC Staging" --member <cognito-sub>=creator
uv run uvicorn app.main:create_app --factory --port 8000
```

API docs are at http://127.0.0.1:8000/docs when `ENABLE_DOCS=true`. Calls need a real Cognito access
token, so set the `COGNITO_*` values for the staging pool first (from Prabhu) and leave
`DEV_JWKS_FILE` empty.

## Test users and roles

Roles come from memberships in the database, which the API reads on every request. They are not
taken from the token's `cognito:groups` claim: groups apply to the whole user pool, not to one
tenant, and the API's database role can only read memberships. The web app reads roles from `/me`
and `/context`.

To give a Cognito user a role in an existing tenant (and every study in it):

```powershell
# The sub is in /me (signed in, before any membership) or in the Cognito console.
uv run python -m scripts.grant_access --tenant-id <tenant-uuid> `
    --member <sub>=creator --member <sub>=reviewer --member <sub>=publisher `
    --member <sub>=policy_admin --member <sub>=admin
```

The Cognito group `policy-admin` corresponds to the role `policy_admin`. Re-running replaces the user's roles and
reactivates the membership. Admin is not a super-role; it only manages memberships.

Add `--display-name "<sub>=Priya Shah"` (once per member) to show a name instead of the sub in
version history and the media library. Re-running without it keeps the name already set.

## Importing approved study facts

Until Study Management exists, approved study facts come in as one reviewed JSON file per
snapshot. Marketing stores exactly what the file says. It never fills in a fact, and the file holds
no patient data (unknown fields are refused).

```powershell
uv run python -m scripts.import_study_snapshot --tenant-id <tenant-uuid> --file snapshot.json
```

```json
{
  "external_ref": "SM-2026-0142",
  "source_ref": "study-management:SM-2026-0142:v7",
  "title": "[SYNTHETIC] Blood pressure study",
  "recruitment_status": "recruiting",
  "recruitment_starts_at": "2026-11-24T00:00:00+00:00",
  "language": "en",
  "facts": {
    "condition": "high blood pressure",
    "eligibility_summary": "Adults aged 18 to 75 who have been told they have high blood pressure.",
    "min_age": 18,
    "max_age": 75,
    "sites": ["Synthetic Site North"],
    "approved_claims": [
      {"key": "treatment", "text": "The study is testing an investigational treatment."}
    ],
    "required_disclosures": [
      {"key": "voluntary", "text": "This is a research study. Taking part is voluntary."}
    ],
    "compensation_statement": null,
    "contact_url": "https://example.org/synthetic-bp-study"
  },
  "approved_by": "reviewer.synthetic@example.org",
  "approved_at": "2026-11-20T09:30:00+00:00",
  "is_synthetic": true
}
```

- `external_ref` is the study's id at the source, one study per id in a tenant. `source_ref` is
  the source version of these facts.
- A new `source_ref` adds the next snapshot version. A new version with `"recruitment_status":
  "closed"` closes the study: no new drafts, and existing ones stay readable.
- Each claim and disclosure has a `key` that stays the same in every source version. The import
  stores an approval record per wording (text, language, version, SHA-256 of the text, approved
  by and when). Unchanged text in the same language keeps its record; changed text or a new
  language gets the next version and this file's approval. The API returns the records as
  `approved_claim_records` and
  `required_disclosure_records` next to the plain text lists.
- Three optional facts drive the "Needs IRB" flag on validation runs: `sponsor` (the sponsor's
  name), `irb_terms` (up to 50 names of the study's own product or laboratory) and
  `irb_review_every_post` (true flags every post of the study, with no word). Left out, they are
  null, empty and false. A post naming the sponsor or a term gets the flag with the words found;
  it never blocks a post. Changing one needs a new `source_ref`, like any fact, and a new snapshot
  version re-validates and makes earlier approvals stale.
- Each snapshot keeps the `title` it was approved with. A new version with another title renames
  the study, but older versions in the history (and drafts pinned to them) keep their own title.
  Imported snapshots show `study_title_source: "source"`. Snapshots stored before titles were
  kept per snapshot got the study's title at migration time and show `"inferred"`: that title
  may not be the one approved with that version, so the UI should label it.
- `recruitment_starts_at` and `recruitment_ends_at` are the approved recruitment dates from the
  source, as timestamps with a time zone. Both are optional: a date left out stays unknown (null
  in the API), and no end means an open-ended study. An end that is not after the start is
  refused. The window is half-open: recruiting from the start instant, ended at the end instant.
- Study `availability` reads the latest snapshot now: `closed` when the source closed it
  (whatever the dates say), `not_yet_recruiting` before the start, `recruitment_ended` from the
  end, otherwise `recruiting`. New drafts and image generation stop for `closed` and
  `recruitment_ended` (`409 STUDY_CLOSED`, `details.recruitment` = `closed` or `past`); a study
  that has not started yet can still be prepared. History and existing drafts stay readable.
- Importing the same file again changes nothing. A `source_ref` that was already imported with
  different content, an older `source_ref`, or mixing synthetic and real snapshots is refused
  (exit code 2) and nothing is written.
- Synthetic studies need `"is_synthetic": true` and a title starting with `[SYNTHETIC]`. Real
  studies have neither.
- Drafts, validation runs and jobs keep the snapshot they were created with.
- A new study is visible to nobody until `scripts.grant_access` runs again for its members.

### Local object storage (SeaweedFS)

`docker compose up -d --wait` also starts SeaweedFS, an S3-compatible server on
`http://127.0.0.1:8333`. It replaces MinIO. Generated images are stored there locally and in a private
S3 bucket on servers.

1. Add a profile to `~/.aws/config`:

   ```ini
   [profile nrc-local]
   region = us-east-1
   ```

2. Add its credentials to `~/.aws/credentials`. These values only open the local container (see
   `docker/seaweedfs-s3.json`); they are not AWS keys.

   ```ini
   [nrc-local]
   aws_access_key_id = localdev
   aws_secret_access_key = localdev-password
   ```

3. In `.env` set `AWS_PROFILE=nrc-local`, `AWS_S3_BUCKET=nrc-local-media`,
   `AWS_ENDPOINT_URL_S3=http://127.0.0.1:8333` and `S3_FORCE_PATH_STYLE=true`.
4. Create the bucket (versioning on). The script refuses to run unless `AWS_ENDPOINT_URL_S3` is set,
   so it can never touch real AWS:

   ```powershell
   uv run python -m scripts.create_local_bucket
   ```

The storage tests use the bucket `nrc-test-media` and skip themselves when SeaweedFS is not running.

### Run the generation worker locally

Image generation runs in a separate worker process, never inside a request. With Postgres and
SeaweedFS up (see above), in a second terminal:

```powershell
uv run python -m app.workers.connector
```

`GENERATION_MODE` defaults to `simulator`: no provider account is needed and every image is stamped
SIMULATED. End to end you will see:

1. `POST /creative-jobs` returns `202` with a `job_id` (state `QUEUED`).
2. The worker leases the job, "submits" it to the simulated provider and polls it.
3. It checks the 1080x1080 PNG, stores it in the bucket and adds an `assets` row; the job becomes
   `SUCCEEDED` with a `result_asset_id`.
4. `GET /jobs/{id}` shows that state; `GET /assets/{asset_id}` returns the metadata and a 15-minute
   download URL.

Without `AWS_S3_BUCKET` the simulator worker still runs, but finished jobs stop at stage
`output_ready`. `GENERATION_MODE=live` refuses to start without storage.

The worker connects as `marketing_worker` through `WORKER_DATABASE_URL` and refuses to start
without it. A job it gives up on while the provider may still have it stays `UNKNOWN` with its
credits held; `uv run python -m scripts.list_unknown_jobs` lists those (ids and codes only,
read-only), and a user with the `operator` role replays or settles one through
`POST /v1/marketing/jobs/{id}/replay` or `/settle`, which record an audit row naming that user.
Job states, cancel, replay, settle and the provider limits:
[docs/runbooks/durable-jobs.md](docs/runbooks/durable-jobs.md).

The same worker sends scheduled Facebook posts (NRC-14) and Instagram images and Reels
(NRC-15, [docs/instagram-publishing.md](docs/instagram-publishing.md)). `PUBLISHING_MODE`
defaults to `off`; `simulator` publishes to an in-memory, clearly simulated Page and
Instagram account. Every post passes NRC-12's approval guard and NRC-31's publish gate when it
is scheduled and again when it is sent. Flow, states and settings:
[docs/publications.md](docs/publications.md); UNKNOWN outcomes:
[docs/runbooks/publication-unknown.md](docs/runbooks/publication-unknown.md).

### Higgsfield (live)

Live mode (`GENERATION_MODE=live`) stays off: the worker refuses to start until the validation-PASS
gate (NRC-7) exists, as well as without a key, `HIGGSFIELD_MODEL`, `HIGGSFIELD_OUTPUT_HOSTS` or
storage.

- **Key.** Locally, put it in `.env.local` (git-ignored) as `HIGGSFIELD_API_KEY=<key-id>:<key-secret>`,
  never in `.env`. On staging the worker reads it at startup from Secrets Manager
  (`HIGGSFIELD_SECRET_ID=nrc/stg/higgsfield`, JSON entry `HIGGSFIELD_API_KEY`)
  through its IAM role and keeps it in memory only.
- **Connectivity check.** `scripts/higgsfield_smoke.py` runs outside the API. `--help` lists the
  candidate model ids and their smallest documented settings, with the doc source.

  ```powershell
  # Free: calls only /estimate and prints model + USD.
  uv run python -m scripts.higgsfield_smoke estimate --models higgsfield-ai/soul/standard,higgsfield-ai/soul/v2/standard
  # Real money, one image: refuses without --confirm-spend, above GENERATION_MAX_COST_USD_PER_IMAGE,
  # or unless AWS_ENDPOINT_URL_S3 points at local SeaweedFS. Prints ids, checksum, size and S3 key.
  uv run python -m scripts.higgsfield_smoke generate --model higgsfield-ai/soul/v2/standard --confirm-spend
  ```

- **Cost guard.** Before the first submit the worker prices the image with `/estimate`. Above
  `GENERATION_MAX_COST_USD_PER_IMAGE` the job fails `COST_ABOVE_LIMIT`. It then reserves the estimate
  against `GENERATION_GLOBAL_BUDGET_USD` (default 40, across all tenants, table `provider_spend`) in
  the same transaction that marks it submitting; past the budget it fails `BUDGET_EXHAUSTED` and
  nothing is sent. Past the tenant's monthly allocation (`docs/usage.md`) it fails
  `ALLOCATION_EXHAUSTED` the same way. Failed, rejected and canceled requests give the amount back, completed ones commit
  it (the actual cost if Higgsfield ever reports one, else the estimate), and `UNKNOWN` jobs keep it
  until reconciled.
- **Output host not allowed.** Images are downloaded only from `HIGGSFIELD_OUTPUT_HOSTS`. If
  Higgsfield answers with another host, the worker logs `provider output host not allowed ...
  host=<host>` at ERROR (host only, never the URL) and keeps the job waiting, retrying with
  backoff. To recover, add that host to `HIGGSFIELD_OUTPUT_HOSTS` and restart the worker before
  the output expires; after expiry the job fails `OUTPUT_EXPIRED` (billed). Without an
  `expires_at` from Higgsfield, expiry is `PROVIDER_OUTPUT_RETENTION_FALLBACK_SECONDS` (7 days)
  after the worker first saw the output completed.

### Video generation

A `video_generation` job runs through the same worker steps as an image job (estimate once,
reserve under the global budget, commit before the call, same-key reconcile, fetch until the output
expires). Its settings are separate: `VIDEO_MODELS` and `VIDEO_MODEL` (which pinned models a job may
choose), `VIDEO_MAX_COST_USD_PER_CLIP` (default 2.50), `VIDEO_CREDITS_PER_CLIP` and
`VIDEO_DAILY_CREDIT_CEILING_PER_TENANT`, `VIDEO_MAX_ACTIVE_JOBS_PER_TENANT`,
`VIDEO_MAX_IN_FLIGHT_PER_PROVIDER` (clips and images never take each other's slot),
`VIDEO_ACCEPTED_GRACE_SECONDS`, `VIDEO_MAX_OUTPUT_BYTES` and `VIDEO_PROMPT_TEMPLATES_ENABLED`.

- **Price.** Higgsfield answers `/estimate` for most video models with a rate description, not a
  dollar price. The worker checks that the description still states the model's pinned per-second
  rates (`PINNED_VIDEO_MODELS`) and prices the clip as rate times seconds; a changed quote fails
  the job `ESTIMATE_RATE_CHANGED` (unbilled), a quote with no price `ESTIMATE_NOT_PRICED`. Billed
  amounts matched these prices on 9 Dec (`GET /models/usage`: Wan 2.6 5 s 0.376, Kling 3.0 Std with
  sound 5 s 0.5355).
- **Output.** The clip is downloaded from `HIGGSFIELD_OUTPUT_HOSTS` by the same SSRF-safe fetcher
  (MP4 only, `VIDEO_MAX_OUTPUT_BYTES`), streamed to a temp file while it is hashed (never held in
  memory; the worker needs that much free temp disk per clip in flight, and removes the file when
  the job is done; the folders are named `nrc-clip-*` in the system temp folder, and one left by a
  killed worker goes with the container's temp storage on restart: nothing sweeps them) and inspected like an upload (`inspect_video`: ffprobe in a child process, H.264 with AAC or MP3, the `UPLOAD_VIDEO_*`
  limits). The connector worker needs `ffprobe` (`VIDEO_PROBE_BINARY`) in its image, as the media
  worker does; the worker refuses to start with video enabled (`VIDEO_MODELS`) and storage
  configured but no probe. An accepted clip that fails inspection ends `OUTPUT_UNAVAILABLE` (billed, credits kept); a probe
  that cannot run is retried until the output expires.
- **Cancel.** A cancelled clip or image is polled until it settles. While Higgsfield still has it
  queued, the worker also calls Higgsfield's cancel (`POST /requests/<id>/cancel`, 202), so it is never billed.
  Higgsfield refuses once the clip runs (400): it then completes and bills, up to the per-clip cap
  (`VIDEO_MAX_COST_USD_PER_CLIP`), and the job ends `CANCELLED_AFTER_COMPLETION` without keeping it.
- **Storage.** `generated-videos/<yyyy>/<mm>/<uuid>.mp4`, tagged `doc-type=generated-video` and
  `retention=operational`, with an `assets` row carrying the video fields (length, codecs,
  audio). The same `asset.generated` event as an image follows in the commit that marks the job
  SUCCEEDED. The bucket lifecycle rules for images need a matching rule for `generated-videos/`.
- **Simulator.** `GENERATION_MODE=simulator` serves clips from a bundled 2 second MP4 stamped
  SIMULATED (`app/services/providers/simulated_clip.mp4`), under the model `simulated-video-v1`.

## Checks

CI (`.github/workflows/ci.yml`) runs the same checks on every push and pull request, plus a
`pip-audit` scan of the locked dependencies and a compile of the generated TypeScript types.

```powershell
uv run ruff format --check . ; uv run ruff check . ; uv run mypy app tests migrations scripts
uv run alembic check
uv run pytest            # uses the marketing_test database; each test is rolled back
```

## Design records

- `docs/adr/0001-marketing-service-foundation.md`: service ownership, contract versions, tenancy
  rules and how to add a module.
- `docs/migrations.md`: how to write a migration, roll back a release and repair forward, and what
  each downgrade would destroy.

## Contract for the frontend

- `contracts/openapi.json` is the spec. Regenerate it with `uv run python -m scripts.export_openapi`.
  A test fails if it is stale. Operation IDs are the handler names (for example `create_creative`).
- `contracts/examples/` (`d1.json`, `d3.json`, `nrc8.json` and others) holds sample responses for mocks. They are
  validated against the schemas. Image validation (boxes, `region_source`, outcomes) is explained in
  `contracts/examples/nrc8.md`.
- Generate the TypeScript types with `npx openapi-typescript@7.4.4 contracts/openapi.json -o schema.d.ts`.
  CI checks that they compile.

Conventions:

| Header / rule | Meaning |
|---|---|
| `Authorization: Bearer <access token>` | Cognito access token. ID tokens are rejected. |
| `X-Tenant-Id` | Tenant to act in. It is checked against your current membership on every request. |
| `Idempotency-Key` | Required on POST commands. Resend the same key only when retrying the same body. A different body gets `409`. |
| `If-Match: "<version>"` | Required on PATCH. A missing value gets `428`; a stale one gets `412` with `details.current_version`. |
| Errors | Always `{code, message, request_id, details, retryable}`. |
| Text offsets (D2) | Zero-based Unicode code points, end exclusive. JS strings are UTF-16, so convert before slicing. |
| Image regions (D4) | Fractions 0–1 of the stored image's original width and height. |

Policy and generation:

- `GET /policies/active` returns the active policy (the highest version) and its rules, read-only.
  `/context` carries a summary in `active_policy`. The seeded policy is synthetic demo rules
  paraphrased from public FDA recruitment-advertising guidance, not the approved client policy.
- `GET /creatives/{id}/generation-eligibility[?version=N]` says whether generation may start and why
  not (`reason`). `POST /creative-jobs` runs the same check and answers with the errors listed under
  "Demo stubs" below. Only the latest stored brief run of that exact version counts, and only if it
  was checked against the current policy version.

Validation (NRC-7):

- `POST /validations` with `input_kind` `brief` (the prompt) or `text` (the caption) queues a job
  and answers `202` with `state` `QUEUED`; `job_id` equals `validation_run_id`. The connector worker
  (`uv run python -m app.workers.connector`, which leases `validation.run` events) builds the
  policy context, runs the checks and stores the run; poll `GET /validations/{id}` until
  `SUCCEEDED`. An identical finished PASS or FAIL from the same day is reused and answers
  `SUCCEEDED` at once. Without a running worker, runs stay `QUEUED`.
- Code checks (`app/services/rules.py`) run on the rules the policy context selected: prohibited
  phrases and exact wording from the policy graph, REC-07 the research and voluntary disclosure
  (captions), REC-08 ages and payment amounts against the approved study facts. Rules about
  meaning go to the model check when `VALIDATION_MODEL_MODE` is `simulator` (local and demo only,
  answers labelled SIMULATED) or `live` (Amazon Bedrock); with `off` (the default) they are
  `UNABLE_TO_ASSESS`, listed in `coverage_gaps`, and a mandatory one makes the outcome
  `NEEDS_REVIEW`.
- Runs are immutable: the API role can insert them but not change them. `is_current` turns false
  when the creative gets a new version or the policy a new version.
- A tenant without a policy gets 409 `NO_ACTIVE_POLICY`. Image input answers 501 unless
  `DEMO_STUBS=true` or `IMAGE_VALIDATION_MODE` is on.
- `input_kind` `video` (NRC-9, with the `asset_id` of an uploaded video) answers 501 while
  `VIDEO_VALIDATION_MODE` is `off` (the default), with or without `DEMO_STUBS`: there is no stub
  video result. With `simulator` (local and demo only) or `live` the request is admitted and a job
  is queued under its own limits; the connector worker runs it. With `simulator` the run is
  labelled SIMULATED (a simulated judge, transcript and OCR: never evidence, and it can't PASS).
  A video that no longer meets the current upload limits answers 422 `UNSUPPORTED_MEDIA`.

Creative detail and version history (NRC-2):

- `GET /creatives/{id}` returns `validation_runs`: the newest stored run of each check (`brief`,
  `text`, `image`, `image_text`) of the current version, in that order. A check that has not run,
  or is still queued, is not listed (poll `GET /validations/{id}` for those). `is_current` is the
  same as on `GET /validations/{id}`; image runs carry the `asset_id` they checked. An edit starts
  a new version with no runs.
- `asset_id` on the creative is the newest image generated for the current version. Each item of
  `GET /creatives/{id}/versions` has its own `asset_id` by the same rule, so an older version's
  image can be shown (`GET /assets/{asset_id}` signs a URL). An edit does not carry the image
  forward: approval needs an image generated, and validated, for that exact version.
  There is no restore of an older version yet.
- `created_by_name` is the author's display name in this tenant, the same source as approvals and
  the media library. It is null when the membership has none: show `created_by`, or set names with
  `grant_access --display-name`.

## Demo stubs (frontend integration before D3-D5)

Set `DEMO_STUBS=true` (and `DEMO_PUBLIC_BASE_URL` to the address the frontend uses) and run one
worker. Image validation, generation jobs, assets, the media list and export then answer with
simulated data in the real contract shapes. Brief and caption validation is always real.

With `DEMO_STUBS=false`, generation jobs are the real durable jobs (NRC-6, run by the connector
worker). Asset reads and `GET /media` use stored images and require configured object storage
(503 if unavailable); image validation still answers `501`. `GET /creatives/{id}/export` is
real: it bundles the stored text, image (generated, or an attached upload) and each check's
outcome and coverage gaps, reads stored data only and is never an approval
(`contracts/examples/nrc11-export.json`). The real media list returns
only successful generated images in the caller's tenant and permitted studies, with fresh,
short-lived links. Pass its `next_cursor` unchanged for older images; timestamp ties stay on the
same page, which may exceed the requested `limit`. Both generation paths use the same gate
(`app.services.generation_checks`):

- 412 `VERSION_CONFLICT`: not the current version.
- 409 `GENERATION_NOT_ELIGIBLE`, `details.reason` = `STUDY_CLOSED`, `LANGUAGE_NOT_ALLOWED` or
  `FORMAT_NOT_ALLOWED`.
- 409 `VALIDATION_NOT_PASSED` (not retryable): the latest brief run of this version did not pass
  against the active policy. `details.status` = `NOT_VALIDATED`, `VALIDATION_FAILED`,
  `NEEDS_REVIEW` or `NO_ACTIVE_POLICY`; `details.validation_run_id` is that run (null if none).

- A generation job takes 6 s (QUEUED, RUNNING, WAITING_PROVIDER, SUCCEEDED) and an image check 2 s,
  so polling UIs can be exercised. Generation needs a stored, current, passing brief run.
- The image is a placeholder SVG served from `/demo-files/{asset_id}`. Its check uses the brief,
  since the placeholder has no content: a brief that says "get paid" gets a REC-06 region.
- `GET /media` lists the finished images in the caller's studies, newest first. It is read-only;
  uploads are not supported.
- Export bundles the image with the latest stored validation run of the current version.
- Stub jobs, images and image checks live in memory; restarting the API forgets them.

Never enable it in staging or production.

## Dev tokens (offline, without Cognito)

For offline work without Cognito, sign tokens locally. The API still checks issuer, client,
scope, expiry and tenant membership; only the signing key changes.

```powershell
uv run python -m scripts.dev_token init                      # once; writes .dev-keys/ (git-ignored)
# add DEV_JWKS_FILE=<printed path> to .env, then restart the API
uv run python -m scripts.seed_demo --tenant-name "NRC Staging" --member dev-praneeth=creator
uv run python -m scripts.dev_token issue --sub dev-praneeth  # prints a token valid for 12 hours
```

Send it as `Authorization: Bearer <token>`. `DEMO_STUBS` and `DEV_JWKS_FILE` work only with
`APP_ENV=local` or `demo`; any other value refuses to start. The private key never leaves the
machine that ran `init`.

### Client uploads and the media worker (NRC-3)

Uploads go straight from the browser to the bucket through a short-lived presigned PUT; the API
never proxies file bytes. `POST /assets/{id}/complete` puts an upload in quarantine, and the media
worker inspects it (size and SHA-256, the decoded image type and pixel cap or, for a video, its
container, codecs, duration, resolution and frame rate) before it becomes `READY` and an asset.
The malware verdict comes first: no parser reads a file that has no clean verdict. In a third
terminal:

```powershell
uv run python -m app.workers.media
```

Locally set `MALWARE_SCAN_MODE=simulator` (as in the example environment file): every verdict is
then labelled SIMULATED, in the API (`scan.simulated: true`) and in the logs. The default, `live`,
uses GuardDuty Malware Protection for S3, and `simulator` is refused outside local and demo. The
flow for the frontend and the examples are in `contracts/examples/uploads.md`.

In live mode GuardDuty scans every new object version under `uploads/` (media bucket and policy
source bucket) on its own. The media worker reads its verdict from the `GuardDutyMalwareScanStatus`
tag of the exact version the upload was pinned to, in the upload's own bucket. Only
`NO_THREATS_FOUND` makes an upload `READY`.

| GuardDuty result | Upload |
|---|---|
| `NO_THREATS_FOUND` | clean; the file checks run, then `READY` |
| `THREATS_FOUND` | `REJECTED` `MALWARE_DETECTED` (the cleanup job deletes the bytes) |
| `UNSUPPORTED` | `REJECTED` `INSPECTION_FAILED` at once (logged at ERROR) |
| `ACCESS_DENIED`, `FAILED` | waits as `QUARANTINED` `SCAN_UNAVAILABLE` (logged at ERROR); `INSPECTION_FAILED` when `MEDIA_INSPECTION_RETRY_WINDOW_SECONDS` ends |
| no tag yet, an unknown value, a tag on another version | waits like the line above; WARNING after `MALWARE_SCAN_STALE_AFTER_SECONDS` |

Videos (MP4) are read by `ffprobe`, which the media worker runs as a child process that is killed
at `VIDEO_INSPECT_TIMEOUT_SECONDS`; install ffmpeg locally (`winget install --id Gyan.FFmpeg -e`
on Windows) or set `VIDEO_PROBE_BINARY`. The worker refuses to start without the tool, and
records its version with every video. The file is streamed to a private temp directory (never held
in memory) and removed afterwards, so the pod needs ephemeral storage of at least twice
`UPLOAD_VIDEO_MAX_BYTES`. Limits are `UPLOAD_VIDEO_*`; the defaults are proposals until the product
owner confirms them: today they are pilot limits agreed on 2 Dec 2026 for the first NRC-9 demo
and staging candidate (MP4, H.264, optional AAC or MP3, 100 MiB, 90 s, 60 fps, long edge 1920 and
short edge 1080 as displayed), configurable and pending NRC's confirmation for production.
A clip inside every limit is then decoded once, to nowhere, by `ffmpeg` (another killed-at-timeout
child, `VIDEO_DECODE_TIMEOUT_SECONDS`, default 120), so damaged picture or sound data is refused as
`VIDEO_CORRUPT` and does not reach the frame-extraction step. Both children get an address-space
limit on a Linux worker (`VIDEO_TOOL_MEMORY_BYTES`, default 2 GiB; not applied on Windows), and
the download of each object must finish within `MEDIA_DOWNLOAD_TIMEOUT_SECONDS` (default 300), else
the upload waits and is retried like any storage outage. The worker image is the `worker` target
of the Dockerfile (`docker build --target worker`), the one with ffmpeg; the default target is the
API image.

### Upload cleanup job (NRC-3)

One run per schedule (a cron job), as `marketing_worker`:

```powershell
uv run python -m app.workers.cleanup --dry-run
```

It expires uploads whose file never arrived (24 hours after their last upload URL expired), deletes
the bytes of rejected uploads (malware at once, others after 7 days) and deletes objects under
`uploads/` and `generated-images/` that no upload or asset uses (after 7 days). Rows, reasons and
timestamps stay. READY files, files in inspection, archived library files and anything outside
those two folders are never deleted; an operator can keep a rejected upload's bytes by setting
`retention_hold` on its row. The defaults are the development and staging retention agreed on
25 Nov 2026 (`UPLOAD_*_RETENTION_SECONDS`, `STRAY_OBJECT_MIN_AGE_SECONDS`).

- `--dry-run`, or `UPLOAD_CLEANUP_MODE=dry_run` (the default), deletes nothing: each version it
  would delete is logged as `would delete object version ...`, then one
  `upload cleanup finished ...` summary with counts and bytes per reason.
- `UPLOAD_CLEANUP_MODE=delete` deletes every version and delete marker by version id. Each one is
  first committed to `storage_cleanup_intents`, then deleted, then settled together with its row
  in `storage_cleanup_audit` (read both as the table owner). A run that dies in between leaves the
  intent open (`settled_at` NULL); the next run checks storage and settles it (`reconciled=` in
  the summary). Production refuses `delete` until NRC confirms the retention policy.
- It refuses an unversioned bucket, runs one at a time (a second run logs that it skipped) and
  retries storage failures on the next run (`upload cleanup keeps failing` at
  `UPLOAD_CLEANUP_MAX_ATTEMPTS`). Each run reads at most `UPLOAD_CLEANUP_MAX_PAGES` pages per
  folder and saves where it stopped (`storage_cleanup_cursors`, dry runs apart), so the next run
  continues there and starts over after a full pass. A version storage refuses is logged
  (`object version not deleted`, with key and version id) and counted in `failed=`; it never holds
  the scan, which moves on to later pages. The version is still in storage, so the next full pass
  tries it again (once per pass when a page limit applies). `stray_scan_truncated=True` in the summary
  means this run paused a folder; raise the limit or run more often to finish passes sooner.

### Ad spend sync (NRC-54)

Reads spend, impressions, clicks, results and status per campaign and ad of each bound Meta ad
account (NRC-51), and raises a pacing alert when spend runs ahead of budget. Off unless
`AD_SPEND_SYNC_ENABLED=true`. One run syncs the due ad accounts and exits; schedule it (every
15 minutes is enough). It connects as `marketing_worker` (`WORKER_DATABASE_URL`) and needs
`META_APP_ID`, `META_APP_SECRET` and `TOKEN_ENCRYPTION_KEY`:

```powershell
uv run python -m app.workers.ad_spend
```

Endpoints, freshness, the pacing formula, throttling and what is still pending:
`docs/meta-ads-spend.md`.

### Usage reconciliation (NRC-42)

Reads Higgsfield's hourly usage report for this environment's key, confirms the cost of billed
generations whose hour matches (only when `USAGE_RECONCILE_DEDICATED_KEY=true`: on a shared key
the figures are kept and jobs stay estimated), stores each organisation's computed balance and
opens or clears its billing alerts. Off unless `USAGE_RECONCILE_ENABLED=true`, and only in live generation mode.
One run exits when done; the Helm CronJob (`usageReconcile`, off by default) runs it hourly. It
connects as `marketing_worker` (`WORKER_DATABASE_URL`) and reads the Higgsfield key like the
connector worker (`HIGGSFIELD_SECRET_ID` on servers, `HIGGSFIELD_API_KEY` locally):

```powershell
uv run python -m app.workers.usage_reconcile
```

How it matches, the alerts, the monthly allocation and forecasts: `docs/usage.md`.
Meta policy alerts (an ad Meta disapproves, opened by the same sync), the weekly review reminder
for policy admins and admins, and the emails about rejected ads and overspending campaigns
(`ALERT_EMAIL_MODE`, off by default): `docs/policy-alerts.md`.

### Post insights (NRC-45)

Reads the lifetime engagement of confirmed Facebook Page posts and Instagram media from Meta's
insights API for `GET /analytics/social`. Off unless `POST_INSIGHTS_ENABLED=true`. One run reads
the due posts and exits; schedule it hourly, no overlapping runs. It connects as
`marketing_worker` and needs `META_APP_SECRET` and `TOKEN_ENCRYPTION_KEY`:

```powershell
uv run python -m app.workers.post_insights
```

Permissions, metrics and limits: `docs/analytics.md`.

### Policy source extraction (NRC-4)

A policy source is registered from a `READY` policy upload. The policy worker then reads the file
from `POLICY_SOURCE_BUCKET` (it refuses to start without it, and never reads the media bucket) and
stores its clauses with page, section and checksum, or marks the source `FAILED` with a code
(`SOURCE_UNREADABLE`, `SOURCE_EMPTY`, `SOURCE_TOO_MANY_PAGES`, `SOURCE_TOO_MANY_CLAUSES`, ...).
It connects as `marketing_worker` (`WORKER_DATABASE_URL`) and needs `s3:GetObject` and
`s3:GetObjectVersion` on the policy bucket:

```powershell
uv run python -m app.workers.policy
```

### Policy bundles: review and activation (NRC-4)

A bundle moves `DRAFT` → `REVIEW` → `APPROVED` → `BUILDING` → `READY` → `ACTIVE` → `RETIRED`.
Approval and activation are separate roles (policy bundle decision D-16).
`policy_approver` (the policy owner) approves or rejects the bundle and reviews exception,
disclosure and interpretation items, `except_when` edges and study-wording pointers; it cannot edit, build or
activate. `policy_admin` registers sources, creates and edits drafts, reviews every other item,
submits, and builds, activates, retires and rolls back an approved bundle; it cannot approve.
One person may hold both roles (`grant_access --member <sub>=policy_admin --member
<sub>=policy_approver`; repeated `--member` options for one sub add up). D-01 was settled for NRC on
7 Dec (NRC-65): roles stay separate, and a tenant may run in one-person mode
(`scripts/set_one_person_mode.py --tenant-id <id> --on --by <operator> --reference <sign-off>`, off
by default), where a login holding every role approves and activates its own bundle, approves its
own posts and runs its own ads; the audit records `one_person_mode: true`. Every turn on and off is
kept in `one_person_mode_events` with who did it and the sign-off it rests on. The same policy worker builds the
search index after approval; with `EMBEDDING_MODE=off` the bundle is searchable by full text only,
and the audit trail says so. The API calls, If-Match rules and errors are in
`contracts/examples/nrc4.md`.

To walk a reviewed sample bundle (synthetic, English only) through to `ACTIVE`:

```powershell
# 1. As policy_admin: POST /v1/marketing/policy-bundles {"name": "Sample", "source_ref": "synthetic", "is_synthetic": true}
# 2. Import the sample graph into that DRAFT bundle (runs as the database owner):
uv run python -m scripts.import_policy_graph --tenant-id <tenant> --bundle-id <bundle> `
    --file scripts/data/synthetic_sample_bundle.json
# 3. GET .../policy-bundles/<bundle>/checks must return {"issues": []}
# 4. POST .../transitions {"command": "submit"}, then as policy_approver {"command": "approve"}
# 5. Run the policy worker until GET .../policy-bundles/<bundle> shows READY
# 6. As policy_admin: POST .../transitions {"command": "activate", "reason": "..."}
```

The policy bundle document is imported the same way, into an empty DRAFT, and checked against its
checksums first. The go-live version is v1.2.0 (`scripts/data/nrc-ipb-bundle-v1.2.0.json`): v1.1.0
(v1.0 plus IRB-01) with the `video` input on the rules a video is checked against, so the video
check selects them. Without `--file` the importer reads v1.0, which has no rule for video.

v1.2.1 (`scripts/data/nrc-ipb-bundle-v1.2.1.json`) is v1.2.0 with `check.check_name` on the rules the
engine otherwise binds by rule id (FACT-01, FACT-02, FACT-03, CTRL-01, CTX-01, FED-11), and FACT-02
reading the caption only (no `video` input). It is imported the same way; v1.2.0 stays as published.

```powershell
uv run python -m scripts.import_policy_bundle --tenant-id <tenant> --bundle-id <bundle> --file scripts/data/nrc-ipb-bundle-v1.2.0.json
```

The whole document is stored on the bundle, so nothing is lost. Only the rules that run inside
validation become graph rules, all PROPOSED until reviewed: quotations are clauses, a rule's
interpretation text is an interpretation node (reviewed by the policy owner), and term lists become
wordings per language. A runtime rule with neither a quotation nor an interpretation, an unknown
input word or channel, or a lexical rule without a term list for an enabled language is refused.
Spanish wordings are imported too: approving the bundle needs `POLICY_SUPPORTED_LANGUAGES=en,es`
on the API and the policy worker, or approve refuses them (`UNSUPPORTED_LANGUAGE`). The importer
runs as the database owner and records no actor. The reference contract it is checked
against runs with the tests (`tests/nrc_policy_ref`).

Sign-off before activating a real (non-synthetic) bundle:

- [ ] `GET .../checks` is empty, and every rule in `GET .../rule-records` cites a clause or an
      approved interpretation that says what the rule says.
- [ ] Each exact wording appears word for word in its clause (`GET /policy-sources/<id>/clauses`).
- [ ] Prohibited phrases and exceptions match the source; nothing is `LLM_SIMULATED`.
- [ ] `is_synthetic` is `false` on the bundle and its sources.
- [ ] The approver is not the person who edited or activates the bundle, unless the tenant is in
      one-person mode (NRC-65); check by hand in `GET .../audit` (`one_person_mode: true` there).
- [ ] The activation reason names the source document and its version.
- [ ] After activation, `GET .../audit` shows the actor, reason and time, and the previous bundle
      is `RETIRED`.

## Staging prerequisites

- A Postgres login role `marketing_app` that does not own the tables and has no `BYPASSRLS`. The API's
  `DATABASE_URL` uses it. Migrations run as the owner through `MIGRATION_DATABASE_URL`.
- A second login role `marketing_worker`, created the same way (not an owner, no `BYPASSRLS`, not a
  member of the owner role), before `alembic upgrade head`, which grants it the worker's tables. The
  connector worker's `WORKER_DATABASE_URL` uses it and the worker refuses to start without it.
- Deploy order for migration `3fb9adf5dfbe`: create `marketing_worker` and switch every worker to
  `WORKER_DATABASE_URL` BEFORE it runs. It revokes the lease function and `provider_spend` from
  `marketing_app`, so a worker still on `DATABASE_URL` stops leasing.
- Cognito: `COGNITO_REGION`, `COGNITO_USER_POOL_ID`, `COGNITO_CLIENT_IDS` and a resource-server
  scope matching `REQUIRED_SCOPE`.
- `APP_ENV=staging` (or `production`), `ENABLE_DOCS=false`, `CORS_ORIGINS` set to the frontend origin, and `FORWARDED_ALLOW_IPS` set to the
  load balancer's subnet range.
- Image: `docker build -t nrc-marketing .`. Run `alembic upgrade head` as a separate release step.
- Uploads (NRC-3): bucket CORS allowing `PUT` from the frontend origin with the headers that
  `POST /assets/uploads` returns; the API's role signs the uploads, so it needs `s3:PutObject`,
  `s3:PutObjectTagging` and `s3:GetObject` (for the completion check) on `uploads/`, plus
  `s3:ListBucket` limited to that prefix (without it S3 answers a not-yet-uploaded file with 403,
  and complete returns 503 instead of the retryable 409); the media
  worker's role needs `s3:GetObject` and `s3:GetObjectVersion` there; for videos the worker pod
  also needs the image with ffprobe and ephemeral storage of at least twice
  `UPLOAD_VIDEO_MAX_BYTES`.
- Malware scan (NRC-3): GuardDuty Malware Protection for S3 on `uploads/` in the media bucket and
  the policy source bucket, with object tagging on. The media worker's role needs
  `s3:GetObjectVersionTagging` on `uploads/*` in both buckets (the tag of the pinned version).
  The API role can write tags on `uploads/`, so a bucket policy on each bucket should deny
  `s3:PutObjectTagging` and `s3:PutObjectVersionTagging` of the `GuardDutyMalwareScanStatus` tag
  to everyone but GuardDuty's service role; otherwise an upload could set its own clean verdict.
- Upload cleanup (NRC-3): a versioned bucket; a schedule for `python -m app.workers.cleanup` with
  `WORKER_DATABASE_URL`; its role needs `s3:GetBucketVersioning`, `s3:ListBucketVersions` limited
  to `uploads/` and `generated-images/`, and `s3:DeleteObjectVersion` on those two folders only.
  Without the delete permission a `delete` run logs failures and retries; `dry_run` needs only the
  first two.
- Ad spend sync (NRC-54): a schedule for `python -m app.workers.ad_spend` with
  `WORKER_DATABASE_URL`, the Meta app settings and `TOKEN_ENCRYPTION_KEY`, and
  `AD_SPEND_SYNC_ENABLED=true`; NRC's ad account bound through NRC-51.
- Usage reconciliation (NRC-42): Helm `usageReconcile.enabled=true` with
  `USAGE_RECONCILE_ENABLED=true`, live generation mode and the worker's Higgsfield secret
  (`HIGGSFIELD_SECRET_ID`, read with `secretsmanager:GetSecretValue`, the same as the connector).
- Post insights (NRC-45): a schedule for `python -m app.workers.post_insights` like the ad spend
  sync, with `POST_INSIGHTS_ENABLED=true`; accounts connected with `read_insights` (Pages) and
  `instagram_manage_insights` (Instagram), which need Meta App Review.

## Not done yet

A review of meaning (AI checks and GraphRAG over the policy sources) for briefs and captions,
image checks (D4), export (D5), and the staging deployment (D6). Live Higgsfield generation
through the app (D3) is wired to the validation gate and needs the live settings. Cleanup of
old idempotency keys, the study import from the approved demo study and the approved policy
rules are still to do. The seeded study and policy are synthetic.
