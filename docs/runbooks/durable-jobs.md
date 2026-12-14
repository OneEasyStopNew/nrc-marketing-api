# Durable generation jobs: states, cancel, replay and settle (NRC-6)

Operator runbook for image generation jobs. The API accepts a job and the connector worker
(`app.workers.connector`) runs it. Each job holds credits (`credit_reservations`) and a share of the
global provider budget (`provider_spend`). This page covers what each state means, how a cancel
ends, and how an operator replays or settles a job the worker stopped on.

Ids only in tickets and chat: tenant, job and provider request ids. Never paste prompts, provider
responses, keys or presigned URLs.

## States

```mermaid
stateDiagram-v2
    [*] --> QUEUED: POST /creative-jobs (job, reservation, outbox row in one commit)
    QUEUED --> RUNNING: worker prices it, provider slot free, budget reserved (stage submitting)
    RUNNING --> RUNNING: retryable refusal before acceptance (stage retry_wait)
    RUNNING --> WAITING_PROVIDER: provider accepted (request id stored)
    RUNNING --> UNKNOWN: timeout or 5xx after sending (credits HELD)
    UNKNOWN --> WAITING_PROVIDER: reconcile, same idempotency key
    WAITING_PROVIDER --> SUCCEEDED: image stored (credits and spend COMMITTED)
    WAITING_PROVIDER --> FAILED: provider failed (released) or output lost (committed)
    WAITING_PROVIDER --> UNKNOWN: still running past deadline + grace (credits HELD)
    QUEUED --> FAILED: deadline, price above cap, budget used up (released)
    UNKNOWN --> FAILED: operator settle
    QUEUED --> CANCEL_REQUESTED: POST /jobs/{id}/cancel
    RUNNING --> CANCEL_REQUESTED
    WAITING_PROVIDER --> CANCEL_REQUESTED
    UNKNOWN --> CANCEL_REQUESTED
    CANCEL_REQUESTED --> CANCELLED: worker finishes the cancel
    SUCCEEDED --> [*]
    FAILED --> [*]
    CANCELLED --> [*]
```

- `SUCCEEDED`, `FAILED` and `CANCELLED` are final. Every state change is a guarded update, so a
  late or repeated event never moves a final job.
- `stage` says where a job is within its state: `submitting`, `retry_wait`, `waiting_provider`,
  `fetching_output`, `output_ready`, `stored`, `reconcile`.
- Credits (`credit_reservations.state`): `RESERVED` while the job runs. `HELD` when the provider may
  have billed it and nobody knows yet. `COMMITTED` when billed. `RELEASED` when nothing was billed.
  Provider spend follows the same rule.

## Cancel

`POST /v1/marketing/jobs/{job_id}/cancel` (capability `generation:run`):

- Moves any unfinished job to `CANCEL_REQUESTED` and makes its run event due now. If the worker had
  given up on the job, it adds a new run event.
- Repeating it returns the current state. A `SUCCEEDED` or `FAILED` job gets 409
  `JOB_NOT_CANCELLABLE`.

The worker then ends the job as `CANCELLED`. `failure_code` says what the cancel cost. It is not an
error:

| Where the job was | failure_code | Credits and spend |
|---|---|---|
| Never sent to the provider | `CANCELLED` | released |
| Accepted, the provider later failed it | `CANCELLED` | released |
| Accepted, the provider completed it | `CANCELLED_AFTER_COMPLETION` | committed; the image is never fetched, stored or published |
| Maybe sent with no request id, still running past deadline + grace, or the status can't be read | `CANCELLED_OUTCOME_UNKNOWN` | HELD for an operator (see Settle) |

A job that may have reached the provider is never resent to find out, because a resend would bill a
generation the user cancelled.

Known edge case: if the provider's final answer arrives at the same moment as the cancel, the job
can end `FAILED` instead of `CANCELLED`. Credits and spend are correct either way.

## Jobs that wait for an operator

```bash
uv run python -m scripts.list_unknown_jobs
```

This runs as the database owner (`MIGRATION_DATABASE_URL`) in a read-only transaction. It prints one
line per job: `tenant=<id> job=<id> state=<state> code=<failure_code>`. It lists:

- `UNKNOWN` jobs the worker stopped on (no run event pending), for example code
  `ATTEMPTS_EXHAUSTED`, `PROVIDER_STILL_RUNNING` or `MODEL_CHANGED`;
- `CANCELLED` jobs with code `CANCELLED_OUTCOME_UNKNOWN`.

Their credits stay HELD and count against the tenant's daily ceiling until settled.

### 1. Check the outcome with the provider

The provider idempotency key is `nrc-job-<job id>`. Look the job up in the provider's console or
billing records by that key, or by the request id shown in `GET /v1/marketing/jobs/{id}`. Note
whether it was billed and, if the provider states it, the actual cost.

### 2a. Replay: let the worker try again

Use this only for `UNKNOWN` jobs, when the cause has gone away (for example a provider outage, or a
key that has now been rotated back):

Both actions are API calls made with your own Cognito access token, in the job's tenant
(`X-Tenant-Id`). They need the `operator` role in that tenant (capability `job:operate`). No
other role, admin included, can replay or settle. Until membership management exists (NRC-1),
the role is granted with `scripts/grant_access.py`
(`--member <cognito-sub>=operator`), which needs owner database access.

```http
POST /v1/marketing/jobs/{job_id}/replay
{"reason": "<why, for the audit trail>"}
```

This adds a new run event and restarts the deadline (202). The worker then resends the identical
request with the job's own idempotency key, so the provider returns the original request and never
bills twice. Replay is refused (409 `JOB_OPERATION_NOT_ALLOWED`, `details.reason`) when the job is
finished (`JOB_FINISHED`), is not `UNKNOWN` (`NOT_UNKNOWN`), or still has a run event pending
(`RUN_EVENT_PENDING`). A `FAILED` job is never reopened: start a new job instead. Only generation
jobs can be replayed or settled; a validation job's id gets 404 (it holds no credits, and a stuck
validation clears when its lease expires).

### 2b. Settle: record what the provider did

```http
POST /v1/marketing/jobs/{job_id}/settle
{"billed": true, "actual_usd_micros": 81000, "reason": "<evidence reference>"}
{"billed": false, "reason": "<evidence reference>"}
```

- `billed: true` commits the credits and the provider spend: `actual_usd_micros` if you give it
  (at most USD 1,000), otherwise the stored estimate. `billed: false` releases both and takes no
  cost (422 otherwise).
- An `UNKNOWN` job becomes `FAILED` with code `OPERATOR_SETTLED_BILLED` or
  `OPERATOR_SETTLED_NOT_BILLED`. A `CANCELLED` job stays `CANCELLED`.
- Once a job is settled nothing is HELD, so a second settle is refused (`NOTHING_HELD` or
  `JOB_FINISHED`).

Each action writes one row to `job_operator_actions` in the same transaction as the change: your
Cognito subject (`operator_sub`) and username, `operator_source = api`, the reason, the state and
credits before and after, and for a replay the event it added. The response is that row, without
the reason. The table is insert-only: no role may update or delete a row, and the worker role can
no longer read or write it. The reason is never logged.

If another transaction (a worker step) holds the job's row for longer than
`JOB_OPERATION_LOCK_TIMEOUT_SECONDS`, either call answers 503 `DEPENDENCY_UNAVAILABLE`
(retryable) and changes nothing: try again shortly.

Rows written before the endpoints existed have `operator_source = script`: their operator was
self-declared to the old operator script (access to `WORKER_DATABASE_URL` was the authorization)
and they have no `operator_sub`.

## Admission and provider limits

| Limit | Setting | What happens at the limit |
|---|---|---|
| Active jobs per tenant | `GENERATION_MAX_ACTIVE_JOBS_PER_TENANT` | 429 `GENERATION_LIMIT_REACHED`, `details.reason=ACTIVE_JOB_LIMIT` |
| Credits per tenant per 24 h | `GENERATION_DAILY_CREDIT_CEILING_PER_TENANT` | 429, `details.reason=CREDIT_CEILING` |
| Spend per provider, all tenants | `GENERATION_GLOBAL_BUDGET_USD` | job fails `BUDGET_EXHAUSTED` before submit |
| Generations per provider at once, all tenants and workers | `GENERATION_MAX_IN_FLIGHT_PER_PROVIDER` | a first submit or an `UNKNOWN` job's same-key resend waits in its current state (`QUEUED`, `RUNNING` in `retry_wait`, or `UNKNOWN`; no failure counted, estimate kept); past `GENERATION_DEADLINE_SECONDS` a job not yet sent fails `DEADLINE_EXCEEDED` with credits released, and an `UNKNOWN` one stays for an operator |
| Transient provider failures in a row, per worker | `PROVIDER_CIRCUIT_FAILURE_THRESHOLD`, `PROVIDER_CIRCUIT_OPEN_SECONDS` | new estimates and submits pause for the open period; polls and fetches go on |

A job being cancelled keeps its active slot until the worker finishes the cancel, unless it was
parked (`output_ready`) or `UNKNOWN`. Workers are a fixed pool polling the outbox, so no request
starts a worker. Adding worker replicas never raises the provider cap, because the cap is checked
under a database lock shared by all workers.

`GENERATION_MAX_IN_FLIGHT_PER_PROVIDER` defaults low (4) until the provider confirms its concurrency
quota. Set it to that quota or lower. Many `DEADLINE_EXCEEDED` failures on jobs that never reached
the provider mean the cap (or the deadline) is too low for the load, not a provider fault.
`UNKNOWN` jobs are not counted as in flight while they wait (their outcome is unknown); a replay
only resends once a slot is free.

### Job classes in the connector worker

Every connector worker leases four classes of event, each with its own cap across all replicas:

| Class | Event | Setting (default) |
|---|---|---|
| generation | `job.run` | `GENERATION_MAX_CONCURRENT_EVENTS` (4) |
| validation (text and image) | `validation.run` | `VALIDATION_MAX_CONCURRENT_EVENTS` (8) |
| publication | `publication.dispatch` | `PUBLICATION_MAX_CONCURRENT_EVENTS` (4) |
| analytics export | `analytics_export.run` | `ANALYTICS_EXPORT_MAX_CONCURRENT_EVENTS` (2) |

A class at its cap is skipped until one of its leases ends; its events wait as they are, with
nothing failed or counted. The classes take turns, so a validation backlog never holds up
generation or publishing. The defaults are placeholders until the provider quotas are known.

- A worker that crashes keeps its slot until its lease expires (`WORKER_LEASE_SECONDS`, 60 s):
  the class runs one below its cap for up to a minute, then the event is leased again.
- Adding replicas does not raise a cap: it is counted in the database under a lock per class.
- A new event type needs a job class in `app/workers/job_classes.py`; the worker refuses to start
  without one.

## Crash recovery (what to expect, nothing to do)

- The API answers 202 only after the job, its reservation and its outbox row commit together. A
  failed request leaves nothing behind, and a retry with the same Idempotency-Key creates the job
  once.
- If a worker dies, its lease expires and another worker takes the event. Before calling the
  provider, the worker commits the move to `submitting`. After a crash it therefore reconciles with
  the same key and never submits a new request.
- A crash after storing an image but before the commit leaves no asset row and no charge. The S3
  object may stay behind as an orphan.
- Tests for each crash window: `tests/test_crash_windows.py` (credits, spend, assets and events
  are checked by `tests/ledger.py`).

## Not built yet

SQS queues and DLQs per stage, Step Functions and EventBridge (follow-ups F41, owners Dinesh and
Prabhu). Today the worker leases outbox rows from Postgres directly, and this runbook covers that
path.
