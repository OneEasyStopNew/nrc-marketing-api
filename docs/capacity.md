# Capacity, cost and environment prerequisites (NRC-26)

Assumptions for staging and the demo, written down so they can be checked. Nothing here is
measured yet: the load test below is ready but has not been run against staging. Nothing scales
without a fixed upper bound, and adding pods never raises provider throughput.

## Workloads (from `deploy/helm/nrc-marketing-api/values*.yaml`)

| Workload | Replicas | CPU request | Memory request / limit | Scaling |
|---|---|---|---|---|
| API (`marketing-api`) | 2 | 250m | 384Mi / 768Mi | HPA on CPU 70%, 2-4, off in staging |
| Connector worker (`connector-worker`) | 1 | 250m | 512Mi / 1Gi | KEDA on the outbox backlog, 1-3 (hard ceiling 6), off in staging |
| Migration job | 1 per deploy | 100m | 256Mi / 512Mi | none |
| Upload cleanup CronJob (NRC-3) | 1 run an hour, never two at once | 100m | 256Mi / 512Mi | none, off in staging |

No CPU limits (no throttling); memory limits are set. Staging requests in total: 750m CPU and
about 1.3 GiB; with the HPA and KEDA at their maximums, 1.75 CPU and about 3 GiB (plus 100m and
256Mi while a cleanup run is going, once it is on). One uvicorn
process per API pod; the worker runs one event at a time per pod. The worker's memory covers one
image in flight: up to 10 MiB downloaded (`MAX_GENERATED_IMAGE_BYTES`) and about 100 MB to decode
it (25 megapixels at 4 bytes).

Not in the chart yet: the NRC-3 media worker (`app.workers.media`). It needs a live malware
scanner, which isn't chosen, and refuses to start without one. When it is added it takes its own
row here and in the connection budget.

## Database connection budget

Each process has one SQLAlchemy pool of `DB_POOL_SIZE` + `DB_MAX_OVERFLOW` = 5 + 5 = 10
connections (`app/db/session.py`). Through RDS Proxy, assume one database connection per client
connection: asyncpg's prepared statements and the worker's session-level advisory locks pin
proxy sessions, so the proxy can't multiplex them.

| Client | Staging now | At every maximum |
|---|---|---|
| API | 2 x 10 = 20 | 4 x 10 = 40 |
| Connector worker | 1 x 10 = 10 | 3 x 10 = 30 (ceiling 6: 60) |
| Migration job (during a deploy) | 2 | 2 |
| KEDA scaler (when on) | 0 | 1 |
| Upload cleanup CronJob (when on, one run at a time) | 0 | 1 x 10 = 10 |
| Operator pods, `psql` | 2 | 2 |
| **Total** | **34** | **85 (115 at the KEDA ceiling)** |

Rule: the total stays under 80% of the proxy's limit (its `MaxConnectionsPercent` of the
cluster's `max_connections`). Aurora PostgreSQL's default `max_connections` follows instance
memory (roughly 400 for a 4 GiB class). The staging instance class and proxy settings are to
confirm with Prabhu; until then the maximums above are the most the chart can open. Raise
`worker.keda.replicaCeiling` or `api.hpa.maxReplicas` only with this table.

## Provider quotas and spend

| What | Value | Source |
|---|---|---|
| Higgsfield generations in flight, all tenants and workers | 4 (`GENERATION_MAX_IN_FLIGHT_PER_PROVIDER`) | default until Higgsfield confirms the account's concurrency |
| Higgsfield request rate limits | not known | their docs describe 429 + `Retry-After` but no numbers; the account console should show them |
| Approved model | `higgsfield-ai/soul/v2/standard` (Soul 2) | the only model with probed aspect ratios in `app/services/providers/higgsfield.py` |
| Soul 2 price | $0.006 per image at 1080p | estimate checked 18 Nov 2026 (NRC-10 pinning work, not merged yet) |
| Cap per image | $0.10 (`GENERATION_MAX_COST_USD_PER_IMAGE`) | |
| Credits per tenant per day | 100 in staging, 1 per image | `GENERATION_DAILY_CREDIT_CEILING_PER_TENANT` |
| Global provider budget | $40 (`GENERATION_GLOBAL_BUDGET_USD`) | running total in `provider_spend`, not per day; raise it on purpose |
| Bedrock | not used in staging | `EMBEDDING_MODE=off`; when on, model access and TPS quotas come from the account's Service Quotas |

Worst case in staging: 100 images per tenant per day, about $0.60 per tenant per day at the
Soul 2 price, and never more than $40 in total before someone raises the budget. Generation
throughput is bounded by the in-flight cap, not by pods: if one generation takes about a minute,
that is roughly 4 images a minute however many workers run.

The API stays out of the media path: clients upload straight to S3 with presigned URLs (the API's
request bodies are capped at 1 MiB), listing media only signs URLs locally, and downloads from
Higgsfield happen in the worker. Media volume therefore loads S3 and the workers, not the API.

## Environment prerequisites (infra, Prabhu)

- EKS: VPC CNI network policy agent on (`enableNetworkPolicy`), before `networkPolicy.enabled`;
  KEDA installed, before `worker.keda.enabled`; metrics-server, before `api.hpa.enabled`.
- Network: the internal ALB's subnet CIDRs and the RDS Proxy subnets (for the network policies
  and `api.forwardedAllowIps`); the KEDA operator allowed to reach RDS Proxy on 5432.
- RDS: instance class, `max_connections` and the proxy's `MaxConnectionsPercent`; backup
  retention and deletion protection ([backup-restore.md](runbooks/backup-restore.md)).
- S3: versioning on `nrc-stg-media-694702802041`.
- Observability: log shipping to CloudWatch Logs (the log-based alerts need it), Container
  Insights or kube-state-metrics, an OpenTelemetry collector for traces
  ([observability.md](observability.md)).
- Higgsfield: account concurrency and rate limits; the output host behind
  `HIGGSFIELD_OUTPUT_HOSTS`.

## Load test

`deploy/loadtest/api-read.js` (k6). Read endpoints, request validation (422) and access
boundaries (401, 403 for a tenant the user isn't in, 404 for another tenant's creative). It
creates nothing, so it uses no provider quota. Usage and the variables it needs are at the top of
the file; it refuses to run without them, over plain HTTP to a remote host, or above 50 requests
a second.

1. Smoke first: `PROFILE=smoke` (1 request a second for a minute). Every check must pass.
2. Load: `PROFILE=load RATE=10`, then 20. Watch, during the run: API CPU and memory
   (`kubectl top pods`), RDS Proxy client connections, ALB 5xx and latency.
3. Record in the ticket: rate, p95/p99 per endpoint (k6's summary), error rate, the highest API
   CPU and connection count, and whether the HPA would have scaled.

Pass: p95 under 500 ms for reads, under 1% errors, every boundary check as expected. Generation
under load (provider calls) is deliberately not part of it; that is bounded by the provider caps
above and tested with the simulator in CI.
