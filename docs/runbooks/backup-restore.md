# Backup and restore: procedure and how RPO/RTO are measured (NRC-26)

Targets: RPO ≤ 1 h (data we may lose), RTO ≤ 4 h (time until the API serves again). This is the
procedure only. The drill needs RDS and S3 access on account 694702802041, so Prabhu runs it
with one of us; nothing here has been run yet, and no result is claimed until it has.

## What holds state

| Store | Backup | Restore unit |
|---|---|---|
| Aurora PostgreSQL cluster behind RDS Proxy `nrc-stg` (database `marketing`) | automated backups with point-in-time restore (to confirm: retention ≥ 7 days, deletion protection on) | a new cluster restored to a point in time |
| S3 `nrc-stg-media-694702802041` | object versioning (to confirm: on, with a noncurrent-version lifecycle) | object versions; `assets.s3_version_id` names the exact one |
| Secrets Manager (`nrc/stg/db-*`, `nrc/stg/higgsfield`, the RDS-managed admin secret) | managed by AWS; no copy in the repo | unchanged by a database restore |

Kubernetes holds nothing that can't be redeployed from git and Secrets Manager.

## Measuring RPO and RTO

- **RPO** = time of the last write we can't get back. In the drill: write a marker (create a
  draft creative through the API, note its id and time `T_marker`), then restore with
  `--use-latest-restorable-time`. RPO = `T_restore_requested - LatestRestorableTime`, and the
  marker must be in the restored database. Aurora's `LatestRestorableTime` normally trails by
  minutes, well inside 1 h; the `RestorePointTooOld` alert watches it.
- **RTO** = `T_ready - T_start`: from the decision to restore to `/readyz` answering 200 against
  the restored cluster and a read of the marker through the API.

Record in the ticket: `T_start`, the restore point, `T_ready`, both results, the new cluster id,
and the commands' request ids. Ids and times only.

## Procedure

1. `T_start`. Note the source cluster's `LatestRestorableTime`:
   `aws rds describe-db-clusters --db-cluster-identifier <cluster> --query 'DBClusters[0].LatestRestorableTime'`
2. Restore into a new cluster in the same subnet group, security groups and KMS key:
   ```bash
   aws rds restore-db-cluster-to-point-in-time \
     --source-db-cluster-identifier <cluster> \
     --db-cluster-identifier nrc-stg-restore-<yyyymmdd> \
     --use-latest-restorable-time \
     --db-subnet-group-name <same> --vpc-security-group-ids <same> --kms-key-id <same>
   aws rds create-db-instance --db-instance-identifier nrc-stg-restore-<yyyymmdd>-1 \
     --db-cluster-identifier nrc-stg-restore-<yyyymmdd> \
     --engine aurora-postgresql --db-instance-class <same as source>
   aws rds wait db-instance-available --db-instance-identifier nrc-stg-restore-<yyyymmdd>-1
   ```
   (`--restore-to-time <ISO time>` instead of the latest point when restoring to before an
   incident, for example a bad data change.)
3. Check the restored database as the owner, read-only: `alembic current` equals the deployed
   head; `marketing_app` and `marketing_worker` exist (roles live in the cluster); row counts of
   `tenants`, `creatives`, `jobs` and `assets` are close to the source's; the marker is there.
4. Drill: point a throwaway API pod at the restored endpoint (the operator pod in
   [stuck-jobs.md](stuck-jobs.md) with `DATABASE_URL` overridden) and read the marker.
   Real incident: move RDS Proxy's target to the restored cluster
   (`aws rds deregister-db-proxy-targets` / `register-db-proxy-targets`), so every URL and secret
   stays the same, then `kubectl -n nrc-marketing rollout restart deploy/marketing-api deploy/connector-worker`.
5. `T_ready` when `/readyz` is 200 and the read works.
6. Jobs: anything accepted after the restore point is gone from the database but may exist at
   Higgsfield. List the provider's requests after the restore point by `nrc-job-` key and settle
   them by hand; `python -m scripts.list_unknown_jobs` covers the ones the database still has.
7. Media: objects written after the restore point become orphans (no asset row), which is
   harmless. A deleted or overwritten object comes back by restoring the version named in
   `assets.s3_version_id`.
8. Drill only: delete the restored cluster and instance afterwards.

## Needs from infra before the drill

Backup retention and deletion protection confirmed on the cluster, versioning on the media bucket,
an IAM role allowed to restore and delete `nrc-stg-restore-*`, and the subnet group, security
groups and KMS key ids to restore into.
