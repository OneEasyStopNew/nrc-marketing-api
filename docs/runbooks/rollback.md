# Rolling back a release (NRC-26)

Alerts: `ApiErrorRate`, `ApiLatencyHigh`, `ApiUnhealthyTargets` right after a deploy.

## The rule that makes rollback safe

Pods roll back; the schema never does. The migration job runs `alembic upgrade head` before any
new pod starts, and nothing runs `alembic downgrade` on a shared database (a downgrade drops
tables and the data in them). So every migration must work with the previous release's code:

- add tables, columns (nullable or with a default), indexes, functions and grants first;
- remove or rename only in a later release, after no running code reads the old shape;
- no data rewrite the old code can't read.

A reviewer checks each migration against this before merge. Example: `292d90b00062` only adds
the `outbox_backlog()` function and a grant, so the release before it runs unchanged on it.

## Automatic rollback

The deploy workflow runs `helm upgrade --rollback-on-failure --wait`: if the new pods don't get
ready within 15 minutes, Helm puts the previous revision back. A failed migration job stops the
release before any pod changes.

## Manual rollback

```bash
helm -n nrc-marketing history nrc-marketing-api
helm -n nrc-marketing rollback nrc-marketing-api <previous good revision> --wait --timeout 10m
kubectl -n nrc-marketing get deploy,pods -l app.kubernetes.io/instance=nrc-marketing-api
```

`helm rollback` restores the Deployments, ConfigMap, PDB, HPA/KEDA objects and network policies
of that revision. It does not run the migration job (that hook is for install and upgrade only),
and it does not touch the database Secrets (the workflow rebuilds them from Secrets Manager on
every deploy). If the bad release changed a Secret's shape, run the deploy workflow on the good
commit instead of `helm rollback`.

Then fix forward on `main`; the next deploy carries the fix.

## First Helm deploy

Until the first cutover from the old plain manifests is finished there is no Helm revision to
roll back to. A failed migration changes nothing. After a failed install the old pods are still
serving, and `deploy/helm-deploy.sh restore` puts the old Deployments back on them. Steps and
commands: [deploy.md, First Helm deploy](../deploy.md#first-helm-deploy-cutover-from-the-old-manifests).
Once the cutover is done, use the rollback above. Never re-apply the old manifests.

## Rehearsal on staging (to do once, then after any risky migration)

1. Deploy commit A (current `main`). Note the Helm revision and `alembic current`.
2. Deploy commit B, the next `main` commit with an additive migration (the workflow deploys
   `main` only). Check `/readyz`, the load-test smoke run (`deploy/loadtest/api-read.js` with
   `PROFILE=smoke`), and `alembic current` = B.
3. `helm rollback` to A's revision. Check: A's pods are ready against B's schema, `/readyz` is
   200, the smoke run passes, `alembic current` is still B.
4. Deploy B again (the migration job finds nothing to do).
5. Record the revisions, the times of each step and the checks in the ticket.

Needs: deploy rights on the `staging` environment and a time when nobody is testing on staging.
