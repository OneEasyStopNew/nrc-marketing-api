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
4. `deploy/helm-deploy.sh deploy`, which runs `helm upgrade --install --rollback-on-failure
   --wait`: the migration job runs first; if it fails, nothing else changes. If the new pods
   don't become ready, Helm puts the previous release back.

The schema is never rolled back. Every migration must work with the previous release's code
too: add columns and tables first, remove them in a later release.

### First Helm deploy (cutover from the old manifests)

Staging first ran from plain manifests (nrc-platform-infra `k8s/app`): Deployments
`marketing-api` and `connector-worker`, Service `marketing-api` and the binding to target group
`nrc-stg-api`. The Deployments have the chart's names but their own selectors, which can't
change. Run the workflow with **first_helm_cutover** ticked. It rehearses the cutover on kind
first, then the Plan step lists what it found, and `deploy/helm-deploy.sh` does this:

| Step | What happens | If it fails |
|---|---|---|
| 1. migrate | The chart's migration job (roles, then `alembic upgrade head`) runs on its own. | Nothing else has changed. The old API and worker keep serving as before. |
| 2. hand over | The old objects are saved to Secret `nrc-marketing-api-cutover-backup`. The old API pods get the chart's selector labels. The Service is pointed at that selector, and the script checks that it keeps the same ready endpoints, so the target group doesn't change. The old Deployments are deleted with `--cascade=orphan`, so their pods keep running. The Service and binding are marked as Helm's. | If the Service would lose endpoints, its selector is put back and the run stops. |
| 3. install | `helm upgrade --install --rollback-on-failure --wait`. Helm adopts the Service and binding in place, never recreating them, and starts the new pods next to the old ones. | Helm removes only the new pods. The Service and binding have `helm.sh/resource-policy: keep`, so the old pods keep serving through them. |
| 4. retire | When the new pods are ready, the old API pods leave the Service and the target group. After 30 s the old ReplicaSets and the backup are deleted. | Run the deploy again. It carries on from here. |

Only this release's objects are touched, even if other apps share the namespace. The old
Deployments, Service and binding are found by their exact names, and the run stops if another
Helm release owns one. Their ReplicaSets and pods are found by owner reference, not by label
alone. The old ReplicaSets get the label `nrc-marketing/cutover-release=<release>` at the
handover, and only those are retired or, on restore, unmarked.

Without the tick, the run stops and lists the old objects. If an object of another name is in
the way, or a binding with another name already uses the target group, the Plan step stops before
anything changes. A different binding name goes into `api.targetGroupBinding.name`.

**Rollback while the cutover is unfinished** (steps 2 to 4 failed, so the old pods are still
serving): either fix the problem and run the workflow again with the tick, or put the old
objects back exactly as they were:

```bash
RELEASE=nrc-marketing-api NAMESPACE=nrc-marketing CHART=deploy/helm/nrc-marketing-api \
  deploy/helm-deploy.sh restore -f deploy/helm/nrc-marketing-api/values-staging.yaml \
  --set image.repository=<repo> --set image.tag=<sha>
```

`restore` uninstalls the release, which keeps the Service and binding. It recreates the old
Deployments from the backup, and they take their running pods back without a restart. It then
resets the Service selector, ports, labels and annotations and the binding's labels and
annotations from the backup, and deletes the backup.

**After the cutover** there is no way back to the plain manifests. Roll back with Helm
(`helm rollback`, below). Don't apply `k8s/app` again: those objects now belong to the release.

**Rehearsal.** `deploy/rehearsal/rehearse-first-cutover.sh` runs the same script on a throwaway
kind cluster. It uses stand-ins for the old manifests (`old-manifests.yaml`), for the image (a
busybox that answers the probes and fails its migration on demand) and for the binding CRD, with
no load balancer controller. Seven scenarios: no tick, a second binding, a failed migration, new
pods that never get ready followed by restore, a good cutover, then a failed and a good later
upgrade. Another app runs in the same namespace (`other-app.yaml`): its pods match the old API's
selector and its ReplicaSet is marked to retire by another release. The rehearsal checks that
deploy and restore leave it exactly as it was. A prober calls the Service every second
throughout, and one failed request fails the run. CI runs it on PRs that touch `deploy/` (workflow **Helm cutover rehearsal**). Locally it
needs docker, kind, kubectl, Helm 4, jq and yq.

What kind can't show: the AWS Load Balancer Controller registering and deregistering targets. The
rehearsal checks the binding is never deleted, recreated or changed, and that the Service's ready
endpoints never drop the serving pods. Those endpoints are what the controller registers.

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
Deleting a binding deregisters every target in the group, so the binding and the Service carry
`helm.sh/resource-policy: keep`. Helm never deletes them, and `helm uninstall` leaves them in
place. If the release is removed for good, delete them by hand.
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
PostgreSQL scaler runs `SELECT outbox_backlog(ARRAY['job.run', 'validation.run'])` (due,
unprocessed generation and validation events; a count only, see migration `292d90b00062`) as
`marketing_worker`, using `KEDA_DATABASE_URL` from `marketing-db-worker` (a libpq URL, which the
deploy workflow writes). `worker.keda.eventTypes` must list every key of the worker's
`EVENT_HANDLERS`, or work of a missing type never scales a worker up. One replica per 5 due
events, between `minReplicas` (1) and `maxReplicas` (3), never above `replicaCeiling` (6); one
replica removed a minute at most. The API keeps its CPU HPA; no HPA targets the worker. More
workers clear a backlog of polls and downloads faster but never send more to Higgsfield than
`GENERATION_MAX_IN_FLIGHT_PER_PROVIDER`.

Needs KEDA in the cluster and a security group rule from the KEDA operator to RDS Proxy.

## Upload cleanup job (off in staging)

`uploadCleanup.enabled` adds a CronJob that runs `python -m app.workers.cleanup` (NRC-3) once an
hour at :17 UTC, as `marketing_worker` with `marketing-db-worker`. One run at a time
(`concurrencyPolicy: Forbid`, and the job's own advisory lock); a failed run is not retried in
place, because the next run retries storage failures, settles deletion intents a killed run left
open and resumes the stray scan. A run is stopped after 30 minutes. It deletes nothing unless
`env.UPLOAD_CLEANUP_MODE` is `delete` (default `dry_run`, which only logs what it would delete);
production refuses `delete` until NRC confirms the retention policy. The README's "Upload cleanup
job" section explains the logs and the audit tables.

It runs under its own ServiceAccount (`nrc-marketing-upload-cleanup`, created by the chart), so
only its role can delete object versions. Before turning it on, infra needs: versioning on
`nrc-stg-media-694702802041`, and a Pod Identity association for that account with
`s3:GetBucketVersioning`, `s3:ListBucketVersions` on `uploads/` and `generated-images/`, and
`s3:DeleteObjectVersion` on those two prefixes only (delete mode). With network policies on, it
gets the worker's egress (DNS, Postgres, HTTPS, Pod Identity agent) and no ingress.

## Traces, alerts, runbooks, capacity

- Traces and logs: [observability.md](observability.md) (off until a collector exists).
- Alerts: `deploy/monitoring/alerts.yaml`, each with its signal, threshold, status and runbook.
- Runbooks: [stuck jobs](runbooks/stuck-jobs.md), [failing outbox events](runbooks/outbox-failures.md),
  [provider outage](runbooks/provider-outage.md), [cost spike and generation pause](runbooks/cost-spike.md),
  [publish pause (NRC-14)](runbooks/publish-pause.md), [backup and restore](runbooks/backup-restore.md),
  [rollback](runbooks/rollback.md), plus [durable jobs](runbooks/durable-jobs.md).
- Capacity, cost, the connection budget, prerequisites and the load test: [capacity.md](capacity.md).

## Not covered yet (rest of NRC-26)

Needs AWS access or infra work: the network policy CIDRs and agent, KEDA in the cluster, the
upload cleanup job's versioned bucket and AWS role, a trace collector, log shipping and the alarms themselves, the backup/restore drill, the rollback
rehearsal and a load test run on staging, API Gateway/WAF. Also open: separate images per
service, image signing and scanning gates, Argo CD promotion, and the media worker Deployment.
