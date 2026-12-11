#!/usr/bin/env bash
# Runs one ops script from the deployed image as a one-off Kubernetes Job (NRC-59), with exactly
# the migration job's image, service account, security context and database-owner settings.
#
# Usage: deploy/ops-job.sh <script> [script args...]
#   e.g. deploy/ops-job.sh grant_access --tenant-id <uuid> --member <sub>=admin
#        deploy/ops-job.sh first_social_set --tenant-id <uuid> --by prabhu \
#          --set-name "NRC Pages" --group-name "NRC Marketing" --all-accounts --member <sub>
#
# Env: RELEASE, NAMESPACE (required), OPS_TIMEOUT (default 600s). Needs kubectl, helm, jq, yq
# (mikefarah v4). The script's output is printed; the Job is kept for a day
# (ttlSecondsAfterFinished) and then removed by Kubernetes. Only scripts the image keeps run
# (.dockerignore, docs/runbooks/ops-scripts.md); others fail with "No module named".
set -Eeuo pipefail

: "${RELEASE:?RELEASE is required}" "${NAMESPACE:?NAMESPACE is required}"
OPS_TIMEOUT="${OPS_TIMEOUT:-600}"
die() { echo "error: $*" >&2; exit 1; }

[ "$#" -ge 1 ] || die "usage: deploy/ops-job.sh <script> [args...]"
script="$1"
shift
[[ "$script" =~ ^[a-z][a-z0-9_]{0,63}$ ]] || die "not a script name: $script"
for tool in kubectl helm jq yq; do
  command -v "$tool" >/dev/null || die "$tool is not installed"
done

# The migration Job as the release last rendered it (Helm keeps hooks with the release).
migrations="$(helm -n "$NAMESPACE" get hooks "$RELEASE" \
  | yq 'select(.kind == "Job" and .metadata.labels."app.kubernetes.io/component" == "migrations")')"
[ -n "$migrations" ] || die "release $RELEASE in $NAMESPACE has no migrations Job to copy"

name="$RELEASE-ops-$(tr '_' '-' <<<"$script" | cut -c1-30)-$(date -u +%Y%m%d%H%M%S)"
args_json="$(jq -cn --arg s "scripts.$script" '["python", "-m", $s] + $ARGS.positional' --args -- "$@")"

# Same pod as the migration container, without the role setup and without the hook annotations
# (this is not part of a release); the command is the script. The pod keeps the migrations
# component label so the release's migrations NetworkPolicy lets it reach the database; the Job
# itself is labelled ops.
manifest="$(yq -o=json <<<"$migrations" | jq --arg name "$name" --argjson cmd "$args_json" '
  .metadata.name = $name
  | .metadata.labels["app.kubernetes.io/component"] = "ops"
  | .metadata.labels["nrc-marketing/ops-script"] = ($cmd[2] | ltrimstr("scripts.") | gsub("_"; "-"))
  | del(.metadata.annotations)
  | .spec.backoffLimit = 0
  | .spec.ttlSecondsAfterFinished = 86400
  | .spec.template.metadata.labels["nrc-marketing/ops-script"] = .metadata.labels["nrc-marketing/ops-script"]
  | del(.spec.template.spec.initContainers)
  | .spec.template.spec.containers |= [.[0] | .name = "ops" | .command = $cmd]')"

kubectl -n "$NAMESPACE" create -f - <<<"$manifest" >/dev/null
echo "job/$name started: python -m scripts.$script"
# Done when the Job succeeded or failed; give up after OPS_TIMEOUT seconds.
deadline=$((SECONDS + OPS_TIMEOUT))
state=running
while [ "$SECONDS" -lt "$deadline" ]; do
  state="$(kubectl -n "$NAMESPACE" get "job/$name" -o json \
    | jq -r 'if (.status.succeeded // 0) > 0 then "succeeded" elif (.status.failed // 0) > 0 then "failed" else "running" end')"
  [ "$state" = running ] || break
  sleep 3
done
kubectl -n "$NAMESPACE" logs "job/$name" --all-containers || true
case "$state" in
  succeeded) echo "job/$name completed" ;;
  failed) die "job/$name failed (output above; kubectl -n $NAMESPACE describe job/$name)" ;;
  *) die "job/$name still running after ${OPS_TIMEOUT}s (kubectl -n $NAMESPACE logs -f job/$name)" ;;
esac
