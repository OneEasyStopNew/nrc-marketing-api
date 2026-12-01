# Deploying the backend (NRC-26)

One image, three workloads, one Helm chart: `deploy/helm/nrc-marketing-api`.

| Workload (staging name) | Runs | Notes |
|---|---|---|
| `marketing-api` | uvicorn (the image's CMD) on :8000 | 2 replicas spread over zones, PDB, probes on `/livez` and `/readyz` |
| `connector-worker` | `python -m app.workers.connector` | leases outbox events from the DB; no HTTP port |
| `nrc-marketing-api-migrations` | `scripts.ensure_db_roles --set-passwords`, then `alembic upgrade head` | Helm pre-install/pre-upgrade hook, before any new pod |

Names default to `<release>-api` / `<release>-worker`; staging fixes them in
`values-staging.yaml` (`api.name`, `worker.name`). Pods run as uid 10001, read-only root filesystem, no Linux capabilities, no Kubernetes API token.

## How a deploy runs

GitHub Actions > **Deploy staging** > Run workflow (from `main`):

1. the full CI (lint, types, migrations, tests, chart render) runs first;
2. OIDC into AWS (role `nrc-stg-gha-api-deploy`, trusted only from this repository's `staging`
   environment), build the image and push `nrc-stg/marketing-api:<commit sha>`. ECR tags are
   immutable, so a rerun of the same commit reuses the image;
3. the three database Secrets are rebuilt from Secrets Manager (below). RDS rotates the nrc_admin
   password, so it is read on every deploy;
4. `helm upgrade --install --rollback-on-failure --wait`: the migration job runs first; if it
   fails, nothing else changes. If the new pods don't become ready, Helm puts the previous
   release back.

The schema is never rolled back. Every migration must work with the previous release's code
too: add columns and tables first, remove them in a later release.

### First Helm deploy

Staging first ran from plain manifests (nrc-platform-infra `k8s/app`). Helm can't adopt those,
and the Deployments' selectors can't change, so the first run deletes them: tick
**remove_old_manifests**. It deletes only `deployment/marketing-api`, `deployment/connector-worker`,
`service/marketing-api` and a TargetGroupBinding on the staging target group, and only when Helm
doesn't manage them. Without the tick the run stops and lists them. The API is down for the few
minutes between that delete and the new pods being ready. Other Deployments are left alone and
listed as a warning.

## What staging provides (infra)

GitHub `staging` environment variables (set by infra): `AWS_REGION`, `AWS_ROLE_ARN`,
`ECR_REGISTRY`, `EKS_CLUSTER`.

Secrets the workflow builds in namespace `nrc-marketing` (each source is a Secrets Manager login
secret with `username` and `password`; every URL goes through RDS Proxy with `?ssl=require`):

| Secret | Keys | Read by | Built from |
|---|---|---|---|
| `marketing-db-app` | `DATABASE_URL` | API | `nrc/stg/db-app` |
| `marketing-db-worker` | `DATABASE_URL`, `WORKER_DATABASE_URL` | connector worker | `nrc/stg/db-worker` (it connects only with `WORKER_DATABASE_URL`) |
| `marketing-db-admin` | `MIGRATION_DATABASE_URL`, `APP_DB_PASSWORD`, `WORKER_DB_PASSWORD` | migration job | the RDS-managed nrc_admin secret, plus the two passwords above |

The migration job sets the two passwords on `marketing_app` and `marketing_worker` (as SCRAM
verifiers, so the clear password never reaches the database logs), because RDS Proxy logs in
with the same secrets.

Pod Identity, on existing ServiceAccounts (the chart doesn't create them):

- `marketing-api` (role `nrc-stg-pod-marketing-api`): S3 media, KMS. No Bedrock, so
  `EMBEDDING_MODE=off` in the API.
- `connector-worker` (role `nrc-stg-pod-connector-worker`): S3 media, KMS, the Higgsfield
  secret (`nrc/stg/higgsfield`, read at startup), queues, Bedrock.
- `nrc-marketing-migrations`: created by the chart, no AWS access.

Networking: the internal ALB's target group `nrc-stg-api` is bound to Service `marketing-api`
port 8000 (target type `ip`, health check `/readyz`) by the chart's TargetGroupBinding.
`api.forwardedAllowIps` is empty for now, so uvicorn ignores forwarded headers; set it to the ALB
subnet CIDRs when the real client IP is needed.

Lines in `values-staging.yaml` marked "to confirm" are still open. The run refuses to deploy
while the file still has a `replace-with` placeholder.

Test users (one per role, NRC Demo tenant) sign in only through the hosted login (code + PKCE);
`USER_PASSWORD_AUTH` is off for the web client. Passwords are shared directly, never in the repo.

## Checking a deploy

```powershell
kubectl -n nrc-marketing get deploy,pods,jobs,targetgroupbindings -l app.kubernetes.io/instance=nrc-marketing-api
kubectl -n nrc-marketing logs job/nrc-marketing-api-migrations -c db-roles
kubectl -n nrc-marketing logs job/nrc-marketing-api-migrations -c alembic
helm -n nrc-marketing history nrc-marketing-api
```

Rolling back the pods by hand: `helm -n nrc-marketing rollback nrc-marketing-api <revision>`.

Render the chart locally (Helm 4):

```powershell
helm lint deploy/helm/nrc-marketing-api -f deploy/helm/nrc-marketing-api/values-staging.yaml --set image.tag=local --strict
helm template nrc-marketing-api deploy/helm/nrc-marketing-api -f deploy/helm/nrc-marketing-api/values-staging.yaml --set image.tag=local
```

## Network policies (off in staging)

`networkPolicy.enabled` adds a default deny for every pod of the release, then: the API accepts
port 8000 only from `networkPolicy.apiIngressCIDRs` (the internal ALB's subnets); the API and the
worker may reach cluster DNS, Postgres (`networkPolicy.postgres.cidrs`, port 5432), HTTPS
anywhere (S3, Secrets Manager, Cognito, Bedrock, Higgsfield and its CDN have no fixed addresses)
and the node's Pod Identity agent (169.254.170.23:80); the migration job reaches DNS and Postgres
only. The two CIDR lists are required when it is on, so a half-configured policy can't render.

Staging keeps it off until infra turns on the VPC CNI network policy agent (without it the
objects are accepted and silently ignored) and gives the two CIDR lists. Then set them in
`values-staging.yaml`, deploy, and check the API through the ALB, a job end to end, and that a
pod in another namespace can't reach `marketing-api:8000`.

## Worker scaling with KEDA (off in staging)

`worker.keda.enabled` replaces the worker's fixed replica count with a KEDA ScaledObject. KEDA's
PostgreSQL scaler runs `SELECT outbox_backlog(ARRAY['job.run'])` (due, unprocessed events; a
count only, see migration `292d90b00062`) as `marketing_worker`, using `KEDA_DATABASE_URL` from
`marketing-db-worker` (a libpq URL, which the deploy workflow writes). One replica per 5 due
events, between `minReplicas` (1) and `maxReplicas` (3), never above `replicaCeiling` (6); one
replica removed a minute at most. The API keeps its CPU HPA; no HPA targets the worker. More
workers clear a backlog of polls and downloads faster but never send more to Higgsfield than
`GENERATION_MAX_IN_FLIGHT_PER_PROVIDER`.

Needs KEDA in the cluster and a security group rule from the KEDA operator to RDS Proxy.

## Traces, alerts, runbooks, capacity

- Traces and logs: [observability.md](observability.md) (off until a collector exists).
- Alerts: `deploy/monitoring/alerts.yaml`, each with its signal, threshold, status and runbook.
- Runbooks: [stuck jobs](runbooks/stuck-jobs.md), [failing outbox events](runbooks/outbox-failures.md),
  [provider outage](runbooks/provider-outage.md), [cost spike and generation pause](runbooks/cost-spike.md),
  [publish pause (NRC-14)](runbooks/publish-pause.md), [backup and restore](runbooks/backup-restore.md),
  [rollback](runbooks/rollback.md), plus [durable jobs](runbooks/durable-jobs.md).
- Capacity, cost, the connection budget, prerequisites and the load test: [capacity.md](capacity.md).

## Not covered yet (rest of NRC-26)

Needs AWS access or infra work: the network policy CIDRs and agent, KEDA in the cluster, a trace
collector, log shipping and the alarms themselves, the backup/restore drill, the rollback
rehearsal and a load test run on staging, API Gateway/WAF. Also open: separate images per
service, image signing and scanning gates, Argo CD promotion, and the media worker Deployment.
