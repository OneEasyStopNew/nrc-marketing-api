# Stuck generation jobs (NRC-26)

Alerts: `JobsWaitingForOperator`, `OutboxBacklogHigh`, `ConnectorWorkerDown`
(`deploy/monitoring/alerts.yaml`). States, cancel, replay and settle are explained in
[durable-jobs.md](durable-jobs.md); this page is the triage order on staging.

Ids only in tickets and chat. Namespace `nrc-marketing`, release `nrc-marketing-api`.

## 1. Is the worker running?

```bash
kubectl -n nrc-marketing get deploy connector-worker
kubectl -n nrc-marketing logs deploy/connector-worker --since=30m | grep -E '"level": "(ERROR|WARNING)"'
```

- `connector worker refused to start: ...` names the missing setting (live mode refuses without
  the Higgsfield key, `HIGGSFIELD_MODEL`, `HIGGSFIELD_OUTPUT_HOSTS` or a bucket). Fix the value in
  `values-staging.yaml` or the secret, then redeploy.
- CrashLoopBackOff with database errors: check `marketing-db-worker` and RDS Proxy (the API's
  `/readyz` failing at the same time points at the database, not the worker).
- With KEDA on, 0 replicas is normal while the backlog is 0 and `worker.keda.minReplicas` is 0.

## 2. Is the queue moving?

The backlog KEDA scales on (due, unprocessed events; as `marketing_worker`):

```sql
SELECT outbox_backlog(ARRAY['job.run', 'validation.run']);
```

A backlog that grows while workers run means every lease is failing: look for
`job event failed` and `lease lost` in the worker logs, then [outbox-failures.md](outbox-failures.md).
Adding replicas does not raise provider throughput: `GENERATION_MAX_IN_FLIGHT_PER_PROVIDER` is
checked in the database across all workers.

## 3. Jobs waiting for an operator

```bash
python -m scripts.list_unknown_jobs     # in an operator pod, see below
```

For each line: check the outcome with Higgsfield by `nrc-job-<job id>`, then call
`POST /v1/marketing/jobs/{job_id}/replay` or `/settle` as a user with the `operator` role, exactly
as in [durable-jobs.md](durable-jobs.md). Their
credits stay HELD and count against the tenant's daily ceiling until then.

Common codes: `ATTEMPTS_EXHAUSTED` (the worker crashed or hung on it 3 times),
`PROVIDER_STILL_RUNNING` (accepted, still unfinished an hour past the deadline),
`MODEL_CHANGED` (`HIGGSFIELD_MODEL` changed under an accepted job: never resend, settle it).

## Running the listing script on staging

The script is in the image and needs the owner URL (`marketing-db-admin`). Use the image that is
deployed:

```bash
image="$(kubectl -n nrc-marketing get deploy connector-worker -o jsonpath='{.spec.template.spec.containers[0].image}')"
secret=marketing-db-admin
kubectl -n nrc-marketing run "ops-$(whoami)" --rm -i --restart=Never --image="$image" \
  --overrides="{\"spec\":{\"automountServiceAccountToken\":false,\"securityContext\":{\"runAsNonRoot\":true,\"runAsUser\":10001},\"containers\":[{\"name\":\"ops\",\"image\":\"$image\",\"command\":[\"python\",\"-m\",\"scripts.list_unknown_jobs\"],\"envFrom\":[{\"configMapRef\":{\"name\":\"nrc-marketing-api-env\"}},{\"secretRef\":{\"name\":\"$secret\"}}]}]}}"
```

Kubernetes RBAC on Secrets in `nrc-marketing` is what limits who can run it. Replay and settle are
not scripts any more: they are API calls, and the audit row records the caller's Cognito user.
