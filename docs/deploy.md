# Deploying the backend (NRC-26)

Two images, six workloads, one Helm chart: `deploy/helm/nrc-marketing-api`.

| Workload (staging name) | Image | Runs | Notes |
|---|---|---|---|
| `marketing-api` | API | uvicorn (the image's CMD) on :8000 | 2 replicas spread over zones, PDB, probes on `/livez` and `/readyz` |
| `connector-worker` | API | `python -m app.workers.connector` | leases outbox events from the DB; no HTTP port |
| `media-worker` | worker | `python -m app.workers.media` | inspects uploads (NRC-3, NRC-4); 1 replica in staging, reading the GuardDuty scan tag (NRC-69, below) |
| `policy-worker` | API | `python -m app.workers.policy` | extracts policy sources and builds bundles (NRC-4); 1 replica, no HTTP port (below) |
| `ad-spend-sync` | API | `python -m app.workers.ad_spend` | CronJob every 15 minutes: reads ad spend from Meta (NRC-54); one run at a time (below) |
| `post-insights` | API | `python -m app.workers.post_insights` | CronJob hourly: reads engagement of published Facebook and Instagram posts (NRC-45); one run at a time (below) |
| `nrc-marketing-api-migrations` | API | `scripts.ensure_db_roles --set-passwords`, then `alembic upgrade head` | Helm pre-install/pre-upgrade hook, before any new pod |

The API image is a plain `docker build .` (the Dockerfile's last stage). The worker image is
`docker build --target worker`: the same layers plus ffmpeg/ffprobe, which the media worker
needs and the API doesn't. In staging each has its own ECR repository, both tagged with the
commit: `nrc-stg/marketing-api` and `nrc-stg/media-worker` (pinned in `values-staging.yaml`; the
deploy stops if the workflow's `WORKER_REPOSITORY` differs). The chart refuses to render the media
worker without `mediaWorker.image.tag`, or with the API image.

Names default to `<release>-api` / `<release>-worker` / `<release>-media-worker` /
`<release>-policy-worker`; staging fixes them in `values-staging.yaml` (`api.name`, `worker.name`,
`mediaWorker.name`, `policyWorker.name`). Pods run as uid
10001, read-only root filesystem, no Linux capabilities, no Kubernetes API token.

## How a deploy runs

GitHub Actions > **Deploy staging** > Run workflow (from `main`):

1. the full CI (lint, types, migrations, tests, chart render) runs first;
2. OIDC into AWS (role `nrc-stg-gha-api-deploy`, trusted only from this repository's `staging`
   environment), build both images and push `nrc-stg/marketing-api:<commit sha>` and
   `nrc-stg/media-worker:<commit sha>`. ECR tags are immutable, so a rerun of the same commit
   reuses them. The run summary records the commit and both image digests ("Deployed build"), and
   "Show what is running" lists the digest each pod pulled;
3. the three database Secrets and the Meta Secret are rebuilt from Secrets Manager (below). RDS
   rotates the nrc_admin password, so it is read on every deploy;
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

On every deploy, not just the first, the Plan step also checks that each ServiceAccount a
Deployment (with replicas above 0) or CronJob runs under either exists in the namespace or is
made by the chart. Otherwise the pods would never be created and `--wait` would time out after
the migration has already run. It names the missing accounts; infra makes the Pod Identity ones.

**Rollback while the cutover is unfinished** (steps 2 to 4 failed, so the old pods are still
serving): either fix the problem and run the workflow again with the tick, or put the old
objects back exactly as they were:

```bash
RELEASE=nrc-marketing-api NAMESPACE=nrc-marketing CHART=deploy/helm/nrc-marketing-api \
  deploy/helm-deploy.sh restore -f deploy/helm/nrc-marketing-api/values-staging.yaml \
  --set image.tag=<sha> --set mediaWorker.image.tag=<sha>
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
no load balancer controller. Eight scenarios: no tick, a second binding, a missing ServiceAccount, a failed migration, new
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

Secrets the workflow builds in namespace `nrc-marketing` (the database sources are Secrets
Manager login secrets with `username` and `password`; every URL goes through RDS Proxy with
`?ssl=require`):

| Secret | Keys | Read by | Built from |
|---|---|---|---|
| `marketing-db-app` | `DATABASE_URL` | API | `nrc/stg/db-app` |
| `marketing-db-worker` | `DATABASE_URL`, `WORKER_DATABASE_URL`, `KEDA_DATABASE_URL` | connector, media and policy workers, ad spend sync job | `nrc/stg/db-worker` (the workers connect only with `WORKER_DATABASE_URL`) |
| `marketing-db-admin` | `MIGRATION_DATABASE_URL`, `APP_DB_PASSWORD`, `WORKER_DB_PASSWORD` | migration job | the RDS-managed nrc_admin secret, plus the two passwords above |
| `marketing-meta` | `META_APP_ID`, `META_APP_SECRET`, `TOKEN_ENCRYPTION_KEY` | API (connect flow, sealing tokens), connector worker (publishing with them), ad spend sync job (reading spend with them) | `nrc/stg/meta` keys `app_id`, `app_secret`, `token_encryption_key` |
| `marketing-threads` (optional) | `THREADS_APP_ID`, `THREADS_APP_SECRET` | API (connect flow), connector worker (publishing) | `nrc/stg/threads` keys `app_id`, `app_secret` |
| `marketing-linkedin` (optional) | `LINKEDIN_CLIENT_ID`, `LINKEDIN_CLIENT_SECRET` | API (connect flow), connector worker (publishing) | `nrc/stg/linkedin` keys `client_id`, `client_secret` |
| `marketing-x` (optional) | `X_CLIENT_ID`, `X_CLIENT_SECRET` | API (connect flow), connector worker (publishing) | `nrc/stg/x` keys `client_id`, `client_secret` |

Every value must be non-empty and on one line, or the step stops and names the secret and key
(never the value). The deploy role needs `secretsmanager:GetSecretValue` on `nrc/stg/meta` as
well as on the database secrets.

The three optional ones may be missing: when Secrets Manager has no `nrc/stg/threads` (or
`linkedin`, `x`) the step builds no Secret and deletes one of that name left from an earlier
deploy, so old credentials can't come back; its notice says which. The pods reference it with
`optional: true` (`secrets.optional`), so they start anyway. That channel then stays off:
connecting answers 501 and its posts are BLOCKED with `PUBLISHING_DISABLED`. Any other error
reading the entry (access denied, throttling) stops the deploy. The step is
`deploy/build-secrets.sh`, tested with stub `aws`, `kubectl` and `jq`
(`tests/test_build_secrets.py`). Pods read a Secret only when they start, so the step also
hashes each channel's Secrets Manager version id (or "absent") into `CHANNEL_SECRETS_HASH`. One
`get-secret-value` call per channel returns the version id and both fields, so the Secret and the
hash always describe the same version, even if the entry is rotated during the deploy. The
workflow passes it to the chart as `channelSecretsHash`, which becomes the
`checksum/channel-secrets` annotation on the API and connector worker pod templates. A changed,
removed or restored entry therefore rolls both Deployments, even when the same commit is
deployed again, and the next step checks both rolled out onto this deploy's hash. The callback URIs and modes are plain values
(`THREADS_OAUTH_REDIRECT_URI`, `LINKEDIN_OAUTH_REDIRECT_URI`, `X_OAUTH_REDIRECT_URI`,
`THREADS_APP_MODE`, `LINKEDIN_APP_MODE`, `X_ACCESS_MODE`) and each callback URI must be
registered in that network's app.

Meta (NRC-13): the staging Meta app belongs to OctavoLab and is in development mode
(`META_APP_MODE=development`): only people with a role on the app can connect. The registered
redirect URI is `https://els0kigjmb.execute-api.us-east-1.amazonaws.com/stg/webhooks/meta/oauth/callback`
(`META_OAUTH_REDIRECT_URI`). The API serves it at `/webhooks/meta/oauth/callback`, outside `/v1`,
and API Gateway sends it to a second target group, `nrc-stg-webhooks`, bound to the same Service
(`api.webhookTargetGroupBinding`). The Graph API version is the one pinned in the code.

The migration job sets the two passwords on `marketing_app` and `marketing_worker` (as SCRAM
verifiers, so the clear password never reaches the database logs), because RDS Proxy logs in
with the same secrets.

Pod Identity, on existing ServiceAccounts (the chart doesn't create them):

- `marketing-api` (role `nrc-stg-pod-marketing-api`): S3 media, KMS. No Bedrock, so
  `EMBEDDING_MODE=off` in the API.
- `connector-worker` (role `nrc-stg-pod-connector-worker`): S3 media, KMS, the Higgsfield
  secret (`nrc/stg/higgsfield`, read at startup), queues, Bedrock.
- `media-worker` (role `nrc-stg-pod-media-worker`): S3 on `nrc-stg-media-694702802041`, the
  evidence bucket and `nrc-stg-policy-694702802041` (Get, GetVersion, tagging), `kms:Decrypt`.
- `policy-worker` (role `nrc-stg-pod-policy-worker`): S3 on the three buckets, Bedrock, Textract.
- `nrc-marketing-migrations`: created by the chart, no AWS access.

Since 4 Dec every app role has the same broad staging access (any Bedrock model the account has,
Textract, Rekognition, Transcribe, Comprehend, Translate, read/write on the three buckets, any
`nrc/stg/*` secret; deletes only under `uploads/`, `generated-images/` and evidence). The deploy
role reads `nrc/stg/*`, so `nrc/stg/meta` is covered.

Networking: the internal ALB's target group `nrc-stg-api` is bound to Service `marketing-api`
port 8000 (target type `ip`, health check `/readyz`) by the chart's TargetGroupBinding.
Deleting a binding deregisters every target in the group, so the binding and the Service carry
`helm.sh/resource-policy: keep`. Helm never deletes them, and `helm uninstall` leaves them in
place. If the release is removed for good, delete them by hand.

The webhooks target group `nrc-stg-webhooks` gets a second binding on the same Service
(`marketing-api-webhooks`, label `nrc-marketing/target-group: webhooks`, also kept by Helm). It
is on in staging (ARN from Prabhu, 4 Dec); the render fails if it is on without an ARN, or with
the API's own target group. The first cutover hands over only the API's binding, and Helm
creates the webhooks one; a binding someone else already made on that target group stops the
Plan step.

`api.forwardedAllowIps` is the internal ALB's three subnets (`10.40.64.0/19`, `10.40.96.0/19`,
`10.40.128.0/19`), so uvicorn takes the client IP and scheme from `X-Forwarded-*` only when the
request comes from the ALB.

The run refuses to deploy while `values-staging.yaml` still has a `replace-with` placeholder.

Test users (one per role, NRC Demo tenant) sign in only through the hosted login (code + PKCE);
`USER_PASSWORD_AUTH` is off for the web client. Passwords are shared directly, never in the repo.

## Production

Same AWS account and Terraform module as staging with `env="prod"` (Prabhu, 10 Dec): every
staging name with `nrc-stg` becomes `nrc-prod` and `nrc/stg/` becomes `nrc/prod/`. Values are in
`deploy/helm/nrc-marketing-api/values-production.yaml`; the deploy is
`.github/workflows/deploy-production.yml`.

How it runs: Actions > **Deploy production** > Run workflow, from `main`. Manual only, never on
push. The deploy job runs in the GitHub environment `production`, so its required reviewers
approve every run before it gets AWS credentials (set them in the repository's environment
settings). Order: placeholder check, full CI (including a render of the production values), then
the same build, Secrets and `deploy/helm-deploy.sh deploy` steps as staging, with no cutover
(production has no old manifests; the script stops if it finds any).

| What | Production name |
|---|---|
| Account, region | `694702802041`, `us-east-1` |
| EKS cluster, namespace | `nrc-prod`, `nrc-marketing` |
| Images | `694702802041.dkr.ecr.us-east-1.amazonaws.com/nrc-prod/marketing-api`, `.../nrc-prod/media-worker` |
| Buckets | `nrc-prod-media-694702802041`, `nrc-prod-policy-694702802041`, `nrc-prod-evidence-694702802041` |
| Secrets Manager | `nrc/prod/db-app`, `nrc/prod/db-worker`, `nrc/prod/meta`, `nrc/prod/higgsfield` (`HIGGSFIELD_SECRET_ID`); `nrc/prod/threads` and `nrc/prod/x` exist but nothing on `main` reads them yet |
| ServiceAccounts (existing) | `marketing-api`, `connector-worker`, `media-worker`, `policy-worker`, Pod Identity roles `nrc-prod-pod-<service>` |
| Target groups | `nrc-prod-api`, `nrc-prod-webhooks` |
| Deploy roles | `nrc-prod-gha-api-deploy` (this repo, hard-coded in the workflow), `nrc-prod-gha-web-deploy` (web repo) |
| ALB subnets (`forwardedAllowIps`, `networkPolicy.apiIngressCIDRs`) | `10.41.64.0/19`, `10.41.96.0/19`, `10.41.128.0/19` |
| DB subnets (`networkPolicy.postgres.cidrs`) | `10.41.224.0/22`, `10.41.228.0/22`, `10.41.232.0/22` |

### Placeholders (Prabhu fills them after the Terraform apply on Sat 12 Dec)

Each is a `REPLACE_AFTER_TF_APPLY_<name>` value. `scripts/check_placeholders.py` stops the
deploy, before CI and again in the deploy job, while any is left, and names the file and line.

| Placeholder | Where | Terraform output |
|---|---|---|
| `COGNITO_USER_POOL_ID` | `env.COGNITO_USER_POOL_ID` | the prod user pool id (`us-east-1_...`) |
| `COGNITO_WEB_CLIENT_ID` | `env.COGNITO_CLIENT_IDS` | the web app's public client id |
| `CLOUDFRONT_DOMAIN` | `env.CORS_ORIGINS`, `env.WEB_APP_URL` | the web app's CloudFront domain (`xxxx.cloudfront.net`) |
| `API_GATEWAY_ID` | `env.META_OAUTH_REDIRECT_URI` | the API Gateway id; stage `prod`, so the URI is `https://<id>.execute-api.us-east-1.amazonaws.com/prod/webhooks/meta/oauth/callback`. Register the same URI in the production Meta app |
| `API_TARGET_GROUP_ID`, `WEBHOOKS_TARGET_GROUP_ID` | `api.targetGroupBinding`, `api.webhookTargetGroupBinding` | the last part of the `nrc-prod-api` and `nrc-prod-webhooks` ARNs |
| `RDS_PROXY_ID` | workflow `DB_HOST` | the RDS Proxy endpoint (`nrc-prod.proxy-....us-east-1.rds.amazonaws.com`) |
| `RDS_ADMIN_SECRET_NAME` | workflow `ADMIN_SECRET` | the RDS-managed admin secret (`rds!cluster-...`), used for `marketing-db-admin` |

### Production choices (reviewed by Prabhu in the PR)

- `APP_ENV=production`: the app refuses every simulator, `DEMO_STUBS` and `DEV_JWKS_FILE`.
  Generation runs live; malware scanning is `live` (the default). Text and image validation
  stay `off` (the run needs review, images 501) until the per-call spend reservation passes the
  near-limit staging run (Vishnu, 11 Dec; [validation-only.md](validation-only.md#near-limit-staging-run)),
  then turn `live` on the staging models, which stay set.
- Publishing live to Facebook and Instagram (`PUBLISHING_MODE=live`, `META_APP_MODE=development`
  until the production Meta app passes App Review: only people with a role on the app can connect).
  `off` stops all publishing; a tenant's pause needs no deploy.
- Threads and X are left out: their Secret wiring is on `feature/NRC-26-channel-secrets-alerts`,
  not `main`, and X isn't on `main`. LinkedIn and TikTok have no credentials (connecting answers
  501) and stay in test mode (`LINKEDIN_APP_MODE=development`, `TIKTOK_APP_AUDIT=unaudited`).
- Ads off (`ADS_MODE=off`, no site presets) and the ad spend sync off until NRC's real ad account
  (NRC-56). `RECRUITMENT_IMPORT_ENABLED` isn't a setting on `main` yet, so it isn't set.
- Validation spend caps from Prabhu's cost check (10 Dec), same in staging:
  `VALIDATION_MAX_COST_USD_PER_CHECK=0.05`, `VALIDATION_DAILY_BUDGET_USD_PER_TENANT=15` and
  `VIDEO_VALIDATION_MAX_COST_USD_PER_MINUTE=0.50` (set, not enforced until video validation is
  merged). See [validation-only.md](validation-only.md#spend-caps).
- `GENERATION_DAILY_CREDIT_CEILING_PER_TENANT=20` (the app's default, staging has 100) and
  `APPROVAL_VALIDITY_DAYS` at the default 30 (staging's 1 was for demos).
- Replicas: API 2 with its PDB; connector worker 1 and policy worker 1, as in staging (leases
  make a second connector worker safe if the backlog needs it); media worker 1, since the
  12 Dec apply creates the GuardDuty scan plans on the prod media and policy buckets (Prabhu,
  10 Dec). Resources are the chart defaults, as in staging.
- Network policies on: the same apply turns on the VPC CNI network policy agent in `nrc-prod`.
- Deploy role `nrc-prod-gha-api-deploy` trusts only the `production` GitHub environment, which
  has required reviewers. The prod Meta app (NRC's own) goes Live once its callbacks are in,
  aiming for Mon 14 Dec; `META_APP_MODE` moves to live with it.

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
helm lint deploy/helm/nrc-marketing-api -f deploy/helm/nrc-marketing-api/values-staging.yaml --set image.tag=local --set mediaWorker.image.tag=local-worker --strict
helm template nrc-marketing-api deploy/helm/nrc-marketing-api -f deploy/helm/nrc-marketing-api/values-staging.yaml --set image.tag=local --set mediaWorker.image.tag=local-worker
```

## Media worker

`media-worker` runs `python -m app.workers.media` from the worker image as `marketing_worker`
(`marketing-db-worker`), under the existing `media-worker` ServiceAccount. Like the connector
worker it has no port and no probes: it leases uploads from the database, and a crash restarts
the container while the expired lease goes to the next lease. `mediaWorker.enabled: false`
leaves it out of an environment.

**Running in staging (NRC-69).** `MALWARE_SCAN_MODE` is `live` (the default; the simulator is
refused outside local and demo). The scanner is GuardDuty Malware Protection for S3: Terraform
puts a protection plan on `uploads/` in the media and policy buckets, GuardDuty tags each scanned
object version with `GuardDutyMalwareScanStatus`, and the worker reads that tag on the exact
version it inspects (`app.services.scanning.GuardDutyScanner`). Only `NO_THREATS_FOUND` makes an
upload `READY`. A missing or unreadable tag keeps it `QUARANTINED` with a retryable reason
(`SCAN_UNAVAILABLE`). After `MALWARE_SCAN_STALE_AFTER_SECONDS` (15 minutes) the worker logs a
warning and keeps waiting; once `MEDIA_INSPECTION_RETRY_WINDOW_SECONDS` (24 hours) has passed since
the upload completed, it is rejected as `INSPECTION_FAILED` and the user can upload again.
`THREATS_FOUND` rejects it. After a deploy, check the log line
`media worker started scan_engine=... simulated=False`, then upload a clean image, a clean video
and an EICAR test file (the last must be rejected) and attach the three scan tags to NRC-69.
Production gets the same plans from the same Terraform module and `mediaWorker.replicas: 1` in
`values-production.yaml`.

Sizing (`values.yaml`, `mediaWorker`), from how the worker runs:

| | Value | Why |
|---|---|---|
| `/tmp` emptyDir | 512Mi | One upload at a time per pod, streamed to a temp directory under `/tmp` (`TMPDIR` unset) and removed when its inspection ends: at most 100 MiB (`UPLOAD_VIDEO_MAX_BYTES`; images 20 MiB, policy sources 50 MiB). An OOM kill or restart skips that cleanup, and an emptyDir survives container restarts, so a leftover can sit next to the next upload: 2 x 100 MiB, plus room for one more leftover. ffprobe and ffmpeg write nothing (`-f null`). Past the limit the kubelet evicts the pod; its replacement starts with an empty `/tmp`. Raise it with `UPLOAD_VIDEO_MAX_BYTES`. |
| ephemeral storage | request 512Mi, limit 1Gi | The emptyDir plus logs (the root filesystem is read-only). |
| memory | request 1Gi, limit 2560Mi | Each ffprobe/ffmpeg child has an address-space limit of `VIDEO_TOOL_MEMORY_BYTES` (2 GiB). The worker itself holds at most one decoded image (25 MP, about 100 MB) or one policy source (50 MiB) on top of about 300 MB. With the limit above both, a greedy clip fails inside its own 2 GiB (a clean rejection) instead of the kernel OOM-killing the container (a lost attempt and a leftover file). Most uploads need far less, so the request is 1Gi. |
| CPU | request 500m, no limit | Decoding a clip is CPU-bound and must finish within `VIDEO_DECODE_TIMEOUT_SECONDS` (120 s). |
| grace period | 180 s | On SIGTERM the worker stops leasing once its current batch ends. A pod killed mid-inspection costs that upload one of its `MEDIA_INSPECTION_MAX_ATTEMPTS` (3). |

Policy source files go to their own bucket, `POLICY_SOURCE_BUCKET=nrc-stg-policy-694702802041`.
The media worker reads it; the API signs the upload URLs and reads the object's head when an
upload completes.

## Policy worker

`policy-worker` runs `python -m app.workers.policy` (NRC-4) from the API image (pure Python, no
ffmpeg) as `marketing_worker` (`marketing-db-worker`), under the existing `policy-worker`
ServiceAccount. It leases policy sources and bundle builds from the database: it extracts the
clauses of a source, then builds the bundle's index. No port and no probes, like the other
workers; a crash restarts the container and the expired lease goes to the next lease.
`policyWorker.enabled: false` leaves it out of an environment.

It only extracts sources whose upload the media worker has made `READY`. In staging the media
worker is at 0 replicas, so the policy worker starts and waits; the first policy file is
extracted once the live scanner ships. It refuses to start without `POLICY_SOURCE_BUCKET`.

Sizing (`values.yaml`, `policyWorker`):

| | Value | Why |
|---|---|---|
| memory | request 512Mi, limit 1536Mi | One source at a time (at most 50 MiB, `POLICY_SOURCE_MAX_BYTES`), parsed with pypdf in a child process (500 pages, 5M characters at most). Parent about 300 MB, child about 800 MB at the worst case. Past the limit the kernel kills the child and that source ends `UNREADABLE`, not a lost lease. |
| CPU | request 250m, no limit | Parsing is CPU-bound and must finish within `POLICY_EXTRACTION_TIMEOUT_SECONDS` (30 s). |
| `/tmp` emptyDir | 256Mi | The worker writes no files (the source is held in memory); `/tmp` is there for libraries that expect one. |
| ephemeral storage | request 128Mi, limit 512Mi | The emptyDir plus logs (read-only root filesystem). |
| grace period | 90 s | On SIGTERM it takes no new lease; the current extraction ends within its 30 s timeout and an index build writes in one transaction. A pod killed mid-item costs it one of `POLICY_WORKER_MAX_ATTEMPTS`. |

## Ad spend sync job (on in staging)

`adSpendSync.enabled` adds a CronJob that runs `python -m app.workers.ad_spend` (NRC-54) at :07,
:22, :37 and :52 UTC from the API image, as `marketing_worker`. Each run reads the ad accounts
that are due (each one hourly) from Meta's Graph API and exits; `docs/meta-ads-spend.md`
("Scheduling") explains the schedule and the job settings. One run at a time
(`concurrencyPolicy: Forbid`), no retry in place (`backoffLimit: 0`), stopped after 30 minutes,
60 s grace on SIGTERM. Off by default; the app also needs `env.AD_SPEND_SYNC_ENABLED: "true"`, or
each run exits at once without calling Meta.

It runs under the connector worker's ServiceAccount (`connector-worker` in staging) with
`secrets.adSpend`: `marketing-db-worker` and `marketing-meta`, both already built by the deploy.
It calls no AWS service, so the Pod Identity role needs nothing new. With network policies on it
gets DNS, Postgres and HTTPS out, and no ingress.

Staging has it on. `helm upgrade --wait` doesn't wait for CronJobs, and until an ad account is
bound to a social set each run finds nothing due and exits 0. Check runs with
`kubectl -n nrc-marketing get jobs -l app.kubernetes.io/component=ad-spend-sync`.

Alert emails (NRC-100) are sent by the connector worker, not this job, through Amazon SES. Their
settings are `ALERT_EMAIL_MODE` (staging: `"off"` in `values-staging.yaml` until SES is ready),
`ALERT_EMAIL_FROM_ADDRESS`, `ALERT_EMAIL_TIMEOUT_SECONDS` and `ALERT_EMAIL_MAX_CONCURRENT_EVENTS`;
`docs/policy-alerts.md` ("Alert emails (NRC-100)") lists them and what AWS must allow.

## Post insights job (on in staging)

`postInsights.enabled` adds a CronJob that runs `python -m app.workers.post_insights` (NRC-45) at
:29 every hour (UTC) from the API image, as `marketing_worker`. Each run reads the posts that are
due (each one every 6 h) and exits; `docs/analytics.md` ("Post insights job") has the settings.
`templates/post-insights-cronjob.yaml` is the ad spend sync's template with its own names
(`tests/test_chart_values.py` compares them): one run at a time (`concurrencyPolicy: Forbid`), no
retry in place (`backoffLimit: 0`), stopped after 30 minutes, 60 s grace on SIGTERM (it finishes
the post it is reading). Off by default; the app also needs `env.POST_INSIGHTS_ENABLED: "true"`,
or each run exits at once without calling Meta.

Same ServiceAccount (`connector-worker`) and Secrets as the ad spend sync: `secrets.postInsights`
is `marketing-db-worker` and `marketing-meta`. No AWS service; with network policies on it gets
DNS, Postgres and HTTPS out, and no ingress.

Staging has it on with `META_INSIGHTS_SCOPES_ENABLED: "false"`: the Meta app doesn't have
`read_insights` (Facebook Page/post insights) or `instagram_manage_insights` (Instagram media
insights) yet, so the login doesn't ask for them and every post shows `PERMISSION_MISSING`
without a Graph call. Once Prabhu has both on the app, set it `"true"`; accounts then grant them on
their next connect or reconnect. Check runs with
`kubectl -n nrc-marketing get jobs -l app.kubernetes.io/component=post-insights`.

## Infra answers (Prabhu, 4 Dec)

All staging values are in `values-staging.yaml`; nothing is waiting on infra for the deploy:
the webhooks target group ARN, the ALB subnets, the Postgres (RDS Proxy) subnets, the
`policy-worker` ServiceAccount, Mistral Large 3 and Textract for the connector worker, and the
deploy role on `nrc/stg/*`. Outside Helm, `nrc-marketing` has only the old `marketing-api` and
`connector-worker` (image `0e0bdb3`), which the first cutover takes over. GuardDuty Malware
Protection scans the buckets and writes its result as an object tag, which the live scanner
will read.

`tests/test_chart_values.py` loads the staging env into the app's own settings and checks what
the app does with it: live text and image validation on the chosen model (Textract for OCR),
approvals that expire after one day with a separate reviewer, the Meta callback on the path the
API serves, and live publishing through the approval guard. It runs in CI on every commit, so it
covers the deploy commit. `PUBLISHING_MODE` is `live` for the 7 Dec demo; to stop all publishing
from staging, set it to `off` and deploy (a tenant's emergency pause,
`POST /publishing-controls/pause`, needs no deploy).

Waiting on code: the live malware scanner (Firoz, #58) before `mediaWorker.replicas` goes to 1.

## Network policies (off in staging)

`networkPolicy.enabled` adds a default deny for every pod of the release, then: the API accepts
port 8000 only from `networkPolicy.apiIngressCIDRs` (the internal ALB's subnets); the API and the
workers may reach cluster DNS, Postgres (`networkPolicy.postgres.cidrs`, port 5432), HTTPS
anywhere (S3, Secrets Manager, Cognito, Bedrock, Higgsfield and its CDN have no fixed addresses)
and the node's Pod Identity agent (169.254.170.23:80); the migration job reaches DNS and Postgres
only. The two CIDR lists are required when it is on, so a half-configured policy can't render.

Staging keeps it off: the VPC CNI network policy agent is off in nrc-stg (Prabhu, 3 Dec), and
without it the objects are accepted and silently ignored. The two CIDR lists are already in
`values-staging.yaml` (the ALB's three /19 subnets, and the three /22 database subnets). Once
infra turns the agent on, set `networkPolicy.enabled: true`, deploy, and check the API through
the ALB, a job end to end, and that a pod in another namespace can't reach `marketing-api:8000`.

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

Needs AWS access or infra work: the network policy agent, KEDA in the cluster, the upload
cleanup job's versioned bucket and AWS role, a trace collector, log shipping and the alarms
themselves, the backup/restore drill, the rollback rehearsal and a load test run on staging, and
API Gateway/WAF. Also open: image signing and scanning gates, and Argo CD promotion.
