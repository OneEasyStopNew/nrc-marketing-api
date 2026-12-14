# Provider outage: Higgsfield or Bedrock (NRC-26)

Alerts: `ProviderCircuitOpen`, `ProviderErrorsHigh`, `ProviderOutputHostRefused`,
`JobsMissingDeadline`.

## Higgsfield

What the worker does by itself (no action needed for a short outage):

- 429, 423, 5xx and connection failures before acceptance: the job waits in `RUNNING` /
  `retry_wait` and retries with backoff and `Retry-After`, with the same idempotency key, until
  its deadline (`GENERATION_DEADLINE_SECONDS`, 15 min). Past it, a job never sent fails
  `DEADLINE_EXCEEDED` with credits released.
- After `PROVIDER_CIRCUIT_FAILURE_THRESHOLD` (5) transient failures in a row, the worker stops
  new estimates and submits for `PROVIDER_CIRCUIT_OPEN_SECONDS` (60) and logs
  `provider circuit open`. Polls and downloads go on.
- Timeout or 5xx after the request was sent: `UNKNOWN`, credits HELD, resent with the same key
  (never billed twice).
- Accepted jobs keep polling; one still unfinished an hour past its deadline
  (`GENERATION_ACCEPTED_GRACE_SECONDS`) parks as `UNKNOWN` (`PROVIDER_STILL_RUNNING`).

What to do:

1. Confirm it is Higgsfield: `higgsfield error status_code=` lines in the worker logs, the
   Higgsfield status page and console. 401/403 on every call is our key, not an outage (step 4).
2. Long outage (more than the 15 min deadline): new jobs will fail `DEADLINE_EXCEEDED` with no
   charge, which is the intended behaviour; tell the frontend team that generation is down.
   To stop provider calls completely, use the generation pause in [cost-spike.md](cost-spike.md).
3. After it recovers: `python -m scripts.list_unknown_jobs`, then replay or settle each job through
   the API with the `operator` role ([durable-jobs.md](durable-jobs.md)).
4. Key rejected (401): rotate `nrc/stg/higgsfield` in Secrets Manager (`HIGGSFIELD_API_KEY`,
   `<key-id>:<key-secret>`), then `kubectl -n nrc-marketing rollout restart deploy/connector-worker`;
   the key is read at startup only.

### Output host refused

`provider output host not allowed ... host=<host>`: Higgsfield served a finished, billed image
from a host not in `HIGGSFIELD_OUTPUT_HOSTS`. The job keeps retrying until the output expires
(then `FAILED OUTPUT_EXPIRED`, billed). Check the host really belongs to Higgsfield (their
CDN), add it to `HIGGSFIELD_OUTPUT_HOSTS` in `values-staging.yaml`, and deploy. The deploy
restarts the worker. Do it the same day.

## Bedrock

Staging runs `EMBEDDING_MODE=off`: policy retrieval is lexical and no request calls Bedrock, so
a Bedrock outage changes nothing there. Where `EMBEDDING_MODE=live`, set it to `off` and deploy:
retrieval falls back to lexical-only and each context manifest records `lexical_only`, so the
weaker retrieval stays visible in the evidence.
