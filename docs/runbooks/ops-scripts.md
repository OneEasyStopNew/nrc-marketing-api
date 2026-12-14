# Ops scripts from the deployed image (NRC-59)

One-off database and operations jobs run from the same image as the API, as the database owner,
with `deploy/ops-job.sh`. It copies the release's migration Job (image, service account,
security context, `MIGRATION_DATABASE_URL` from the migrations secret, network policy), drops
the role setup and runs `python -m scripts.<name> <args>` once. The output is printed; the Job
is removed by Kubernetes after a day.

```bash
export RELEASE=nrc-marketing-api NAMESPACE=nrc-marketing
deploy/ops-job.sh <script> [args...]
```

Needs `kubectl`, `helm`, `jq` and `yq` (mikefarah v4), and a kube context with access to the
namespace (the same access a deploy uses). `OPS_TIMEOUT` (seconds, default 600) bounds the wait.

## Scripts in the image

`.dockerignore` keeps these and what they import (`tests/test_first_social_set.py` checks it);
dev tokens, the paid Higgsfield smoke test, local-storage helpers and the evaluation tools are
left out.

| Script | What |
|---|---|
| `ensure_db_roles` | The two login roles (the migration job runs it first). |
| `grant_access` | Members, roles and studies of a tenant (README "Access"). |
| `set_display_names` | The names members are shown by, roles untouched. |
| `first_social_set` | A tenant's first social set, access group and grant, below. |
| `set_social_limits` | A tenant's connected-account and set limits. |
| `import_study_snapshot` | Approved study snapshots (NRC-2), e.g. NRC's studies (NRC-64). |
| `import_policy_graph`, `import_policy_bundle`, `build_policy_index` | A rule bundle and its index (NRC-4, NRC-5). |
| `seed_demo` | Synthetic demo tenant (never on production). |
| `reconcile_approvals`, `list_unknown_jobs` | Recovery runbooks (`stuck-jobs.md`, `durable-jobs.md`). Replay and settle are API calls (`operator` role). |

The pod has the database-owner settings only (no API ConfigMap). A script that needs the API's
settings (Cognito, providers) is not for this command.

## A tenant's first social set

There is no web screen yet for a tenant's first social set and access group. This does it with
the API's own service code, so limits, checks and the social access audit are the API's; the
audit names the operator as `ops:<by>`.

```bash
deploy/ops-job.sh first_social_set --tenant-id <tenant-uuid> --by <your-name> \
  --set-name "NRC Pages" --group-name "NRC Marketing" \
  --all-accounts --member <cognito-sub> --member <cognito-sub>
```

- `--all-accounts`: every account of the tenant in no set yet and not disconnected. Or pick
  them with `--account <channel-account-uuid>` (repeat).
- `--member`: Cognito subs of active members of the tenant (`grant_access` first).
- `--permission view` instead of the default `publish`.
- Running it again changes nothing; names are matched like the API does (case and spacing).

## Helm field owners on adopted objects

The first cutover adopts the old Service and target group binding. Their old field managers
(`before-first-apply`, `kubectl-client-side-apply`) kept co-owning fields Helm renders, so an
upgrade that changed one (the version or chart label) failed and rolled back. `deploy/helm-deploy.sh`
now drops those two managers from both objects before every upgrade and right after the first
cutover's upgrade; other managers (controllers, status writers) stay. To check on a cluster:

```bash
kubectl -n "$NAMESPACE" get service/marketing-api targetgroupbinding.elbv2.k8s.aws/marketing-api \
  -o json | jq -r '.items[] | "\(.kind): \([.metadata.managedFields[].manager] | unique | join(", "))"'
```

Neither may list `before-first-apply` or `kubectl-client-side-apply` after a deploy.
