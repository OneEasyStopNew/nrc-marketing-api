# Failing outbox events (NRC-26)

Alerts: `OutboxEventsGivenUp`, `JobEventsFailing`. There are no SQS queues or DLQs yet: the
worker leases rows of `outbox_events` in Postgres, and an event it gives up on is closed with
an error code. That closed row is our dead-letter entry.

## How an event fails

| Column | Meaning |
|---|---|
| `attempts` | every lease, polls included (drives the backoff) |
| `failed_attempts` | failures only: a lease that expired unfinished (crash, hang, exception) or no handler |
| `last_error_code` | `NO_HANDLER`, `ATTEMPTS_EXHAUSTED`, or empty |
| `processed_at` | set when the event is done, successfully or given up |

At `failed_attempts` = the job's `max_attempts` (`GENERATION_MAX_ATTEMPTS`, 3) the worker calls
the handler's give-up: a job the provider may have becomes `UNKNOWN` with credits HELD, one it
never reached becomes `FAILED` with credits released. Provider errors and polls never count as
failures; the job deadline bounds those.

## Triage

Recent give-ups (owner role, read-only; the operator pod in [stuck-jobs.md](stuck-jobs.md)):

```sql
SELECT tenant_id, job_id, event_type, last_error_code, failed_attempts, processed_at
FROM outbox_events
WHERE processed_at > now() - interval '24 hours'
  AND last_error_code IN ('ATTEMPTS_EXHAUSTED', 'NO_HANDLER')
ORDER BY processed_at DESC LIMIT 50;
```

Events failing right now (leased more than once, not done):

```sql
SELECT tenant_id, job_id, event_type, attempts, failed_attempts, available_at
FROM outbox_events
WHERE processed_at IS NULL AND failed_attempts > 0
ORDER BY failed_attempts DESC LIMIT 50;
```

Then the worker logs for those ids (`job event failed job=<id>` carries the traceback; with
tracing on, the same `trace_id` finds the spans).

| Cause | What to do |
|---|---|
| `NO_HANDLER` for `job.run` | a job kind deployed before its worker code: deploy the worker that handles it. Jobs already given up are `FAILED`/`UNKNOWN`; replay the `UNKNOWN` ones |
| `job event failed` with the same exception every time | a bug or bad data: fix forward and deploy; then replay the `UNKNOWN` jobs ([durable-jobs.md](durable-jobs.md)) |
| `lease lost, event abandoned` often | a step takes longer than `WORKER_LEASE_SECONDS` (60): slow DB, slow S3, or a download near its timeout. Check RDS and S3 latency before raising the lease |
| `asset.generated` events with no `processed_at` | expected until the NRC-7 validation handler subscribes; they are never leased, so they never fail |
| `study.changed` or `draft.changed` events with no `processed_at` | expected: nothing consumes them yet (NRC-2 writes them for later consumers); they are never leased, so they never fail |

Never edit `outbox_events` by hand to "retry": `POST /v1/marketing/jobs/{job_id}/replay` (the
`operator` role) adds a fresh run event with an audit row, and refuses when that would be unsafe.
