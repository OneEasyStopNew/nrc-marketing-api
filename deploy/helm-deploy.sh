#!/usr/bin/env bash
# Deploys the chart with Helm. The staging workflow and the cutover rehearsal both run this file,
# so the rehearsal tests exactly what a deploy does.
#
# Usage: deploy/helm-deploy.sh plan|deploy|restore [helm value args, e.g. -f values.yaml --set k=v]
#   plan     read-only: what is in the way of the release, and whether a first cutover is needed
#   deploy   helm upgrade --install, with the first cutover below when the old objects are there
#   restore  undo an unfinished first cutover: old Deployments, Service selector and ownership back
#
# Env: RELEASE, NAMESPACE, CHART (required). CUTOVER=allow lets deploy hand over the objects of
# the old plain manifests (nrc-platform-infra k8s/app); without it the run lists them and stops.
# HELM_TIMEOUT (default 15m), MIGRATION_TIMEOUT seconds (default 660), DRAIN_SECONDS (default
# 30). Needs kubectl, helm 4, jq and yq (mikefarah v4).
#
# First cutover: the old manifests created Deployments with the chart's names (marketing-api,
# connector-worker) but other selectors, which can't change, and the Service and target group
# binding the ALB sends traffic through. The old pods keep serving until the new ones are ready:
#   1. migrate:  the chart's migration job runs on its own first. If it fails, nothing else has
#                changed: the old API and worker run exactly as before.
#   2. handover: the old objects are saved to the Secret <release>-cutover-backup; the old API
#                pods get the chart's selector labels and the Service is pointed at that selector
#                (checked: its ready endpoints stay the same, or the selector goes back); the old
#                Deployments are deleted with --cascade=orphan, so their ReplicaSets and pods keep
#                running; the Service and binding get Helm's ownership labels, so the release
#                adopts them in place.
#   3. helm upgrade --install --rollback-on-failure --wait. The Service and binding carry
#      helm.sh/resource-policy: keep, so a failed first install removes only the new pods.
#   4. retire:   once the release is ready, the old API pods lose the chart's labels, so they
#                leave the Service (and the target group) while the new pods serve; after
#                DRAIN_SECONDS the old ReplicaSets (marked during the handover) are deleted, and
#                the backup with them.
# A failed run leaves the old pods serving; run deploy again to carry on, or restore to go back.
#
# Only this release's objects are touched, even when other apps or releases share the namespace:
# the old Deployments, Service and binding by their exact names (refused when another Helm release
# owns one), their ReplicaSets and pods by owner reference, found with the old selector, and the
# ReplicaSets to retire by the label nrc-marketing/cutover-release=<release> put on them during
# the handover.
set -Eeuo pipefail
trap 'echo "::error::helm-deploy.sh line $LINENO: \"$BASH_COMMAND\" failed" >&2' ERR

: "${RELEASE:?RELEASE is required}" "${NAMESPACE:?NAMESPACE is required}" "${CHART:?CHART is required}"
HELM_TIMEOUT="${HELM_TIMEOUT:-15m}"
# The job's activeDeadlineSeconds is 600; a little more for scheduling and the image pull.
MIGRATION_TIMEOUT="${MIGRATION_TIMEOUT:-660}"
# Time for the load balancer controller to deregister the old pods before they stop.
DRAIN_SECONDS="${DRAIN_SECONDS:-30}"
BACKUP="$RELEASE-cutover-backup"
RETIRE_KEY="nrc-marketing/cutover"
# Label naming the release whose handover marked an old ReplicaSet, so only it retires or
# restores that ReplicaSet.
RELEASE_KEY="nrc-marketing/cutover-release"

die() { echo "::error::$*" >&2; exit 1; }
k() { kubectl -n "$NAMESPACE" "$@"; }

for tool in kubectl helm jq yq; do
  command -v "$tool" >/dev/null || die "$tool is not installed"
done

phase="${1:-}"
[ "$#" -gt 0 ] && shift
HELM_ARGS=("$@")

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
RENDERED="$WORK/rendered.yaml"

render_chart() {
  helm template "$RELEASE" "$CHART" --namespace "$NAMESPACE" "${HELM_ARGS[@]}" > "$RENDERED"
}

# Object JSON, or nothing when it doesn't exist.
get_json() { k get "$1" -o json --ignore-not-found; }
# kubectl leaves metadata.managedFields out of -o json unless asked for them.
get_json_with_owners() { k get "$1" -o json --ignore-not-found --show-managed-fields; }

owned_by_release() {  # object JSON on stdin
  jq -e --arg r "$RELEASE" --arg ns "$NAMESPACE" '
    (.metadata.labels["app.kubernetes.io/managed-by"] // "") == "Helm"
    and (.metadata.annotations["meta.helm.sh/release-name"] // "") == $r
    and (.metadata.annotations["meta.helm.sh/release-namespace"] // "") == $ns' >/dev/null
}

other_release() {  # object JSON on stdin: the other Helm release that owns it, or nothing
  jq -r --arg r "$RELEASE" '.metadata.annotations["meta.helm.sh/release-name"] // ""
    | select(. != "" and . != $r)'
}

# <object JSON>: its matchLabels as a kubectl label selector.
selector_of() { jq -c '.spec.selector.matchLabels' <<<"$1" | to_selector; }

# <Deployment JSON>: names of the ReplicaSets it controls, found with its own selector and kept
# only when their owner reference is this Deployment (another app's selector may overlap).
replicasets_of() {
  k get replicasets -l "$(selector_of "$1")" -o json | jq -r --arg uid "$(jq -r '.metadata.uid' <<<"$1")" \
    '.items[] | select(any(.metadata.ownerReferences[]?; .uid == $uid and .controller == true)) | .metadata.name'
}

# <ReplicaSet JSON>: names of the pods it controls, the same way.
pods_of_replicaset() {
  k get pods -l "$(selector_of "$1")" -o json | jq -r --arg uid "$(jq -r '.metadata.uid' <<<"$1")" \
    '.items[] | select(any(.metadata.ownerReferences[]?; .uid == $uid and .controller == true)) | .metadata.name'
}

# <Deployment JSON>: names of the pods of its ReplicaSets.
pods_of_deployment() {
  local rs
  for rs in $(replicasets_of "$1"); do
    pods_of_replicaset "$(get_json "replicaset.apps/$rs")"
  done
}

# Names of the ReplicaSets this release's handover marked to retire.
marked_replicasets() {
  k get replicasets -l "$RELEASE_KEY=$RELEASE" -o json | jq -r --arg key "$RETIRE_KEY" \
    '.items[] | select(.metadata.annotations[$key] == "retire") | .metadata.name'
}

# Sorted IPs of the Service's ready endpoints, one per line.
ready_endpoints() {
  k get endpointslices -l "kubernetes.io/service-name=$1" -o json \
    | jq -r '[.items[].endpoints[]? | select(.conditions.ready == true) | .addresses[]] | unique | .[]'
}

to_selector() { jq -r 'to_entries | map("\(.key)=\(.value)") | join(",")'; }

resource_of() {  # <apiVersion> <kind> <name>: the kubectl name, e.g. deployment.apps/marketing-api
  local resource
  resource="$(tr '[:upper:]' '[:lower:]' <<<"$2")"
  case "$1" in */*) resource="$resource.${1%/*}" ;; esac
  echo "$resource/$3"
}

# Names, selectors and the target group as the chart renders them for these values.
read_chart() {
  render_chart
  api_name="$(yq 'select(.kind == "Deployment" and .metadata.labels."app.kubernetes.io/component" == "api") | .metadata.name' "$RENDERED")"
  worker_name="$(yq 'select(.kind == "Deployment" and .metadata.labels."app.kubernetes.io/component" == "worker") | .metadata.name' "$RENDERED")"
  svc_name="$(yq 'select(.kind == "Service") | .metadata.name' "$RENDERED")"
  svc_port="$(yq 'select(.kind == "Service") | .spec.ports[0].port' "$RENDERED")"
  api_selector="$(yq -o=json -I=0 'select(.kind == "Deployment" and .metadata.labels."app.kubernetes.io/component" == "api") | .spec.selector.matchLabels' "$RENDERED")"
  # The API's own binding, the one the old manifests had; the webhooks binding is new.
  tgb_name="$(yq 'select(.kind == "TargetGroupBinding" and .metadata.labels."nrc-marketing/target-group" == "api") | .metadata.name' "$RENDERED")"
  tgb_arn="$(yq 'select(.kind == "TargetGroupBinding" and .metadata.labels."nrc-marketing/target-group" == "api") | .spec.targetGroupARN' "$RENDERED")"
  if [ -z "$api_name" ] || [ -z "$worker_name" ] || [ -z "$svc_name" ]; then
    die "the chart did not render the API, worker and Service"
  fi
}

# Sets OLD_API, OLD_WORKER, OLD_SVC, OLD_TGB (resource/name, empty when absent or already the
# release's), OLD_OBJECTS (those of the four that are set), RETIRING (ReplicaSets marked by an
# earlier handover) and CUTOVER_NEEDED.
plan() {
  read_chart
  OLD_API="" OLD_WORKER="" OLD_SVC="" OLD_TGB=""
  local in_the_way=() api_version kind name resource json owner
  # Every object the release will own, hooks aside (Helm replaces those itself).
  while read -r api_version kind name; do
    [ -n "$kind" ] || continue
    resource="$(resource_of "$api_version" "$kind" "$name")"
    json="$(get_json "$resource")"
    [ -n "$json" ] || continue
    if owned_by_release <<<"$json"; then
      continue
    fi
    owner="$(other_release <<<"$json")"
    if [ -n "$owner" ]; then
      die "$resource belongs to Helm release $owner, not $RELEASE; the cutover only hands over the old plain manifests' objects"
    fi
    case "$kind/$name" in
      "Deployment/$api_name") OLD_API="$resource" ;;
      "Deployment/$worker_name") OLD_WORKER="$resource" ;;
      "Service/$svc_name") OLD_SVC="$resource" ;;
      "TargetGroupBinding/$tgb_name") OLD_TGB="$resource" ;;
      *) in_the_way+=("$resource") ;;
    esac
  done < <(yq 'select(.kind != null and .metadata.annotations."helm.sh/hook" == null) | [.apiVersion, .kind, .metadata.name] | join(" ")' "$RENDERED")

  if [ "${#in_the_way[@]}" -gt 0 ]; then
    die "these exist and are not managed by release $RELEASE, and the cutover does not hand them over: ${in_the_way[*]}"
  fi

  # A pod can't start under a ServiceAccount that doesn't exist, and helm --wait would only time
  # out. Each account a running workload uses (a Deployment with replicas above 0 or left to KEDA,
  # a CronJob) is rendered by the chart or must exist already (infra makes the Pod Identity ones).
  local account missing=()
  while read -r account; do
    [ -n "$account" ] || continue
    if [ -z "$(yq ea "[select(.kind == \"ServiceAccount\" and .metadata.name == \"$account\")] | length | select(. > 0)" "$RENDERED")" ] \
      && [ -z "$(get_json "serviceaccount/$account")" ]; then
      missing+=("$account")
    fi
  done < <(yq ea '[select(.kind == "Deployment" and (.spec.replicas == null or .spec.replicas > 0)) | .spec.template.spec.serviceAccountName] + [select(.kind == "CronJob") | .spec.jobTemplate.spec.template.spec.serviceAccountName] | unique | .[]' "$RENDERED")
  if [ "${#missing[@]}" -gt 0 ]; then
    die "these ServiceAccounts don't exist in $NAMESPACE and the chart doesn't create them: ${missing[*]} - infra makes the Pod Identity ones (ask for them), or set that workload's serviceAccount.create"
  fi

  # Only one binding may serve a target group: deleting a binding deregisters every target. Checked
  # for each binding the chart renders (the API's and, when enabled, the webhooks one).
  local group arn others
  while read -r group name arn; do
    [ -n "$arn" ] || continue
    others="$(k get targetgroupbindings.elbv2.k8s.aws -o json | jq -r --arg arn "$arn" --arg name "$name" \
      '.items[] | select(.spec.targetGroupARN == $arn and .metadata.name != $name) | .metadata.name')"
    if [ -n "$others" ]; then
      if [ "$group" = api ]; then
        die "target group $arn is already bound by: $(echo "$others" | tr '\n' ' ')- set api.targetGroupBinding.name to that binding's name so the release adopts it instead of adding a second one"
      fi
      # Only the API's binding is handed over by the first cutover.
      die "target group $arn ($group) is already bound by: $(echo "$others" | tr '\n' ' ')- the release adds its own binding $name; remove that one first or hand it over by hand"
    fi
  done < <(yq 'select(.kind == "TargetGroupBinding") | [.metadata.labels."nrc-marketing/target-group", .metadata.name, .spec.targetGroupARN] | join(" ")' "$RENDERED")

  if [ -n "$tgb_arn" ]; then
    if [ -n "$OLD_TGB" ]; then
      local ref
      ref="$(get_json "$OLD_TGB" | jq -r '"\(.spec.serviceRef.name):\(.spec.serviceRef.port) \(.spec.targetType)"')"
      [ "$ref" = "$svc_name:$svc_port ip" ] \
        || die "$OLD_TGB points at $ref, not $svc_name:$svc_port ip; hand it over by hand"
    fi
  fi

  local key
  if [ -n "$OLD_API" ]; then
    json="$(get_json "$OLD_API")"
    jq -e '.spec.selector.matchExpressions == null' >/dev/null <<<"$json" \
      || die "$OLD_API selects pods with matchExpressions; the cutover handles matchLabels only"
    # The old pods get the chart's selector labels; they must not already carry other values.
    for key in $(jq -r 'keys[]' <<<"$api_selector"); do
      jq -e --arg k "$key" --argjson want "$api_selector" \
        '(.spec.template.metadata.labels[$k] // $want[$k]) == $want[$k]' >/dev/null <<<"$json" \
        || die "$OLD_API pods already have label $key with another value; hand it over by hand"
    done
  fi

  OLD_OBJECTS=()
  for resource in "$OLD_API" "$OLD_WORKER" "$OLD_SVC" "$OLD_TGB"; do
    if [ -n "$resource" ]; then
      OLD_OBJECTS+=("$resource")
    fi
  done
  RETIRING="$(marked_replicasets)"

  CUTOVER_NEEDED=false
  if [ "${#OLD_OBJECTS[@]}" -gt 0 ] || [ -n "$RETIRING" ]; then
    CUTOVER_NEEDED=true
  fi
  echo "Release $RELEASE in $NAMESPACE"
  echo "  old objects to hand over: ${OLD_OBJECTS[*]}"
  echo "  old ReplicaSets still to retire: $(echo "$RETIRING" | tr '\n' ' ')"
  echo "  first cutover needed: $CUTOVER_NEEDED"
}

wait_for_job() {  # <job>; 0 when it completes, 1 when it fails or times out
  local deadline=$((SECONDS + MIGRATION_TIMEOUT)) state
  while [ "$SECONDS" -lt "$deadline" ]; do
    state="$(k get job "$1" -o json \
      | jq -r '[.status.conditions[]? | select(.status == "True") | .type] | join(",")')"
    case ",$state," in
      *,Complete,*) return 0 ;;
      *,Failed,*) return 1 ;;
    esac
    sleep 3
  done
  echo "migration job $1 did not finish in ${MIGRATION_TIMEOUT}s" >&2
  return 1
}

# The chart's migration job, run on its own before anything else changes.
migrate() {
  echo "::group::Migrate before touching the old objects"
  local job="$RELEASE-cutover-migrations" manifest="$WORK/migrate.yaml" sa sa_created=false
  JOB="$job" yq 'select(.metadata.labels."app.kubernetes.io/component" == "migrations" and (.kind == "Job" or .kind == "ServiceAccount"))
    | del(.metadata.annotations."helm.sh/hook", .metadata.annotations."helm.sh/hook-weight", .metadata.annotations."helm.sh/hook-delete-policy")
    | (select(.kind == "Job") | .metadata.name) = strenv(JOB)' "$RENDERED" > "$manifest"
  sa="$(yq 'select(.kind == "ServiceAccount") | .metadata.name' "$manifest")"
  if [ -n "$sa" ] && [ -z "$(get_json "serviceaccount/$sa")" ]; then
    sa_created=true
  fi
  k delete job "$job" --ignore-not-found --wait=true
  k apply -f "$manifest"
  local ok=true
  wait_for_job "$job" || ok=false
  k logs "job/$job" --all-containers --prefix || true
  k delete job "$job" --wait=true
  # Helm creates the account itself as a pre-install hook; leave nothing of ours behind.
  if [ "$sa_created" = true ]; then
    k delete serviceaccount "$sa" --ignore-not-found
  fi
  echo "::endgroup::"
  [ "$ok" = true ] || die "the migration failed before the cutover; nothing else was changed and the old API and worker are still serving"
}

save_backup() {
  if [ -n "$(get_json "secret/$BACKUP")" ]; then
    echo "Backup $BACKUP already exists (an earlier run); keeping it"
    return
  fi
  local obj
  for obj in "${OLD_OBJECTS[@]}"; do
    get_json "$obj"
  done | jq -s 'map(del(.metadata.uid, .metadata.resourceVersion, .metadata.generation,
      .metadata.creationTimestamp, .metadata.managedFields, .status))' > "$WORK/objects.json"
  k create secret generic "$BACKUP" --from-file=objects.json="$WORK/objects.json"
  k label secret "$BACKUP" app.kubernetes.io/part-of=nrc-marketing app.kubernetes.io/instance="$RELEASE"
  echo "Saved the old objects to secret $BACKUP"
}

backup_object() {  # <kind> <name>: one object from the backup, or nothing
  k get secret "$BACKUP" -o jsonpath='{.data.objects\.json}' | base64 -d \
    | jq -c --arg kind "$1" --arg name "$2" '.[] | select(.kind == $kind and .metadata.name == $name)'
}

mark_replicasets() {  # <deployment resource/name>: mark its ReplicaSets to retire later
  local rs
  for rs in $(replicasets_of "$(get_json "$1")"); do
    k annotate replicaset "$rs" "$RETIRE_KEY=retire" --overwrite >/dev/null
    k label replicaset "$rs" "$RELEASE_KEY=$RELEASE" --overwrite >/dev/null
    echo "ReplicaSet $rs will be retired once the release is ready"
  done
}

# Field managers the old plain manifests leave on an adopted object. kubectl's client-side apply
# records kubectl-client-side-apply; Helm 4's first server-side apply moves the last-applied
# fields to before-first-apply. Either keeps co-owning fields Helm renders, and Helm applies
# without forcing conflicts, so a later upgrade that changes one of them (the version label, the
# chart label) fails and rolls back (NRC-59).
LEFTOVER_MANAGERS='["before-first-apply","kubectl-client-side-apply"]'

# <resource/name>: drop those managers from an object this release owns, so Helm is the only
# owner of what it renders. Other managers (controllers, status writers) are kept.
#
# The patch replaces the whole managedFields list, so it only applies to the object as it was
# read: a JSON patch "test" on metadata.resourceVersion makes the API server refuse it if anyone
# (a controller, a status writer) changed the object in between. Then the object is read again
# and the list worked out afresh, up to FIELD_OWNER_ATTEMPTS times, so a concurrent writer's
# fresh ownership entry is never dropped or reverted. FIELD_OWNER_RACE_HOOK is for the cutover
# rehearsal only: a command run once, between the first read and its patch, with the resource as
# its argument, to make that concurrent update happen.
FIELD_OWNER_ATTEMPTS="${FIELD_OWNER_ATTEMPTS:-5}"
drop_leftover_field_owners() {
  local json all kept rv attempt dropped err
  for ((attempt = 1; attempt <= FIELD_OWNER_ATTEMPTS; attempt++)); do
    json="$(get_json_with_owners "$1")"
    [ -n "$json" ] || return 0
    owned_by_release <<<"$json" || return 0
    all="$(jq -c '[.metadata.managedFields[]?]' <<<"$json")"
    kept="$(jq -c --argjson drop "$LEFTOVER_MANAGERS" \
      '[.metadata.managedFields[]? | select(.manager as $m | $drop | index($m) | not)]' <<<"$json")"
    [ "$kept" != "$all" ] || return 0
    dropped="$(jq -r --argjson drop "$LEFTOVER_MANAGERS" \
      '[.metadata.managedFields[]?.manager | select(. as $m | $drop | index($m))] | unique | join(", ")' <<<"$json")"
    # An empty list would be ignored; [{}] is the documented way to clear every owner.
    [ "$kept" != "[]" ] || kept='[{}]'
    rv="$(jq -r '.metadata.resourceVersion' <<<"$json")"
    if [ "$attempt" -eq 1 ] && [ -n "${FIELD_OWNER_RACE_HOOK:-}" ]; then
      bash -c "$FIELD_OWNER_RACE_HOOK" field-owner-race-hook "$1"
    fi
    if err="$(k patch "$1" --type=json -p "$(jq -cn --arg rv "$rv" --argjson kept "$kept" \
      '[{op: "test", path: "/metadata/resourceVersion", value: $rv},
        {op: "replace", path: "/metadata/managedFields", value: $kept}]')" 2>&1 >/dev/null)"; then
      echo "$1: dropped field owners left by the old manifests ($dropped)"
      return 0
    fi
    # Only a changed object is worth another try: anything else (no rights, a bad patch) is a
    # real error.
    if [ "$(get_json "$1" | jq -r '.metadata.resourceVersion // ""')" = "$rv" ]; then
      die "$1: could not drop the old field owners: $err"
    fi
    echo "$1: changed while dropping the old field owners, reading it again (attempt $attempt)"
  done
  die "$1: kept changing, gave up dropping the old field owners after $FIELD_OWNER_ATTEMPTS tries"
}

# The adopted Service and the API's binding, when they exist and are this release's.
drop_adopted_field_owners() {
  drop_leftover_field_owners "service/$svc_name"
  if [ -n "$tgb_name" ]; then
    drop_leftover_field_owners "targetgroupbinding.elbv2.k8s.aws/$tgb_name"
  fi
}

adopt() {  # <resource/name>: Helm ownership, so the release takes the object over in place
  k label "$1" app.kubernetes.io/managed-by=Helm --overwrite >/dev/null
  k annotate "$1" meta.helm.sh/release-name="$RELEASE" meta.helm.sh/release-namespace="$NAMESPACE" --overwrite >/dev/null
  echo "$1 marked for adoption by release $RELEASE"
}

# <old API Deployment JSON, live>: take the chart's selector labels off its own pods again, except
# labels its pod template has.
unlabel_old_api_pods() {
  local key pods
  mapfile -t pods < <(pods_of_deployment "$1")
  [ "${#pods[@]}" -gt 0 ] || return 0
  for key in $(jq -r 'keys[]' <<<"$api_selector"); do
    if ! jq -e --arg k "$key" '.spec.template.metadata.labels // {} | has($k)' >/dev/null <<<"$1"; then
      k label pods "${pods[@]}" "$key-" >/dev/null
    fi
  done
}

handover() {
  echo "::group::Hand the old objects over (old pods keep serving)"
  local backup_created=false old_api_json="" label_args old_api_pods before after kept
  if [ -z "$(get_json "secret/$BACKUP")" ]; then
    backup_created=true
  fi
  save_backup
  if [ -n "$OLD_API" ]; then
    old_api_json="$(get_json "$OLD_API")"
    mapfile -t label_args < <(jq -r 'to_entries[] | "\(.key)=\(.value)"' <<<"$api_selector")
    # Only the old API's own pods: another app's pods may match its selector too.
    mapfile -t old_api_pods < <(pods_of_deployment "$old_api_json")
    if [ "${#old_api_pods[@]}" -gt 0 ]; then
      k label pods "${old_api_pods[@]}" "${label_args[@]}" --overwrite
    fi
  fi
  if [ -n "$OLD_SVC" ]; then
    before="$(ready_endpoints "$svc_name")"
    k patch "$OLD_SVC" --type=json \
      -p "[{\"op\": \"replace\", \"path\": \"/spec/selector\", \"value\": $api_selector}]"
    # The endpoint controller catches up within a second or two; no ready endpoint may drop out.
    kept=false
    for _ in $(seq 1 15); do
      after="$(ready_endpoints "$svc_name")"
      if [ -z "$(LC_ALL=C comm -23 <(echo "$before") <(echo "$after"))" ]; then
        kept=true
        break
      fi
      sleep 2
    done
    if [ "$kept" != true ]; then
      k patch "$OLD_SVC" --type=json -p "[{\"op\": \"replace\", \"path\": \"/spec/selector\", \"value\": $(backup_object Service "$svc_name" | jq -c '.spec.selector')}]"
      if [ -n "$old_api_json" ]; then
        unlabel_old_api_pods "$old_api_json"
      fi
      if [ "$backup_created" = true ]; then
        k delete secret "$BACKUP"
      fi
      die "the Service lost ready endpoints on the chart's selector, so its selector and the pod labels were put back and nothing else changed (before: $(echo "$before" | tr '\n' ' '), after: $(echo "$after" | tr '\n' ' '))"
    fi
    echo "Service $svc_name now selects with the chart's labels; ready endpoints kept: $(echo "$after" | tr '\n' ' ')"
  fi
  local obj
  for obj in "$OLD_API" "$OLD_WORKER"; do
    if [ -n "$obj" ]; then
      mark_replicasets "$obj"
    fi
  done
  for obj in "$OLD_API" "$OLD_WORKER"; do
    if [ -n "$obj" ]; then
      k delete "$obj" --cascade=orphan --wait=true
      echo "$obj deleted; its ReplicaSets and pods keep running"
    fi
  done
  for obj in "$OLD_SVC" "$OLD_TGB"; do
    if [ -n "$obj" ]; then
      adopt "$obj"
    fi
  done
  echo "::endgroup::"
}

retire() {
  echo "::group::Retire the old pods"
  local rs json pod key drained=false
  # RETIRING holds only ReplicaSets labelled for this release (marked_replicasets).
  for rs in $RETIRING; do
    json="$(get_json "replicaset.apps/$rs")"
    [ -n "$json" ] || continue
    # Take the old pods out of the Service first, unless the label is their own (then the old
    # ReplicaSet would also lose them and start new ones).
    for key in $(jq -r 'keys[]' <<<"$api_selector"); do
      if jq -e --arg k "$key" '.spec.template.metadata.labels | has($k)' >/dev/null <<<"$json"; then
        continue
      fi
      for pod in $(pods_of_replicaset "$json"); do
        if k label pod "$pod" "$key-" 2>/dev/null | grep -q labeled; then
          drained=true
        fi
      done
    done
  done
  if [ "$drained" = true ]; then
    echo "Old API pods left the Service; ready endpoints now: $(ready_endpoints "$svc_name" | tr '\n' ' ')"
    echo "Waiting ${DRAIN_SECONDS}s for the target group to deregister them"
    sleep "$DRAIN_SECONDS"
  fi
  for rs in $RETIRING; do
    k delete replicaset "$rs" --cascade=foreground --wait=true --timeout=5m --ignore-not-found
    echo "ReplicaSet $rs and its pods deleted"
  done
  k delete secret "$BACKUP" --ignore-not-found
  echo "::endgroup::"
}

serving_report() {
  echo "Serving now: Service $svc_name ready endpoints: $(ready_endpoints "$svc_name" | tr '\n' ' ')"
  k get deploy,replicasets,pods -o wide || true
}

upgrade() {
  helm upgrade --install "$RELEASE" "$CHART" --namespace "$NAMESPACE" "${HELM_ARGS[@]}" \
    --rollback-on-failure --wait --timeout "$HELM_TIMEOUT"
}

deploy() {
  plan
  if [ "${#OLD_OBJECTS[@]}" -gt 0 ] && [ "${CUTOVER:-}" != allow ]; then
    die "objects from the old plain manifests are in the way (listed above); run with the first cutover allowed (CUTOVER=allow) to hand them over"
  fi
  if [ "${#OLD_OBJECTS[@]}" -gt 0 ]; then
    migrate
    handover
    plan >/dev/null
  fi
  # An object adopted by an earlier cutover may still carry the old owners: clear them before
  # Helm applies, so this upgrade can't conflict on them.
  drop_adopted_field_owners
  if ! upgrade; then
    if [ "$CUTOVER_NEEDED" = true ]; then
      serving_report
      die "the release did not become ready; the old pods are still serving. Fix and run the deploy again to finish the cutover, or run 'deploy/helm-deploy.sh restore' to put the old Deployments back"
    fi
    die "helm upgrade failed; Helm rolled the release back"
  fi
  # The first server-side apply on an adopted object just created before-first-apply.
  drop_adopted_field_owners
  if [ -n "$RETIRING" ]; then
    retire
  fi
  serving_report
}

restore() {
  read_chart
  [ -n "$(get_json "secret/$BACKUP")" ] \
    || die "no backup $BACKUP: there is no unfinished first cutover to undo"
  echo "::group::Put the old manifests' objects back"
  if helm status "$RELEASE" --namespace "$NAMESPACE" >/dev/null 2>&1; then
    # The Service and binding are kept (helm.sh/resource-policy: keep); the new pods go.
    helm uninstall "$RELEASE" --namespace "$NAMESPACE" --wait --timeout "$HELM_TIMEOUT"
  fi
  local api_version kind name json obj
  while read -r api_version kind name <&3; do
    json="$(backup_object "$kind" "$name")"
    obj="$(resource_of "$api_version" "$kind" "$name")"
    if [ "$kind" = Deployment ]; then
      if [ -z "$(get_json "$obj")" ]; then
        # Same selector and template: it adopts its orphaned ReplicaSet, no pod restarts.
        jq 'del(.metadata.ownerReferences)' <<<"$json" | k create -f -
      fi
      k rollout status "$obj" --timeout=5m
    else
      # Service and binding: selector, ports, labels and annotations exactly as they were
      # ("add" replaces a member that exists).
      jq -c '[{op: "add", path: "/metadata/labels", value: (.metadata.labels // {})},
              {op: "add", path: "/metadata/annotations", value: (.metadata.annotations // {})}]
             + (if .kind == "Service" then
                  [{op: "replace", path: "/spec/selector", value: .spec.selector},
                   {op: "replace", path: "/spec/ports", value: .spec.ports}]
                else [] end)' <<<"$json" > "$WORK/patch.json"
      k patch "$obj" --type=json --patch-file="$WORK/patch.json"
    fi
    echo "$obj restored"
  done 3< <(k get secret "$BACKUP" -o jsonpath='{.data.objects\.json}' | base64 -d \
    | jq -r '.[] | "\(.apiVersion) \(.kind) \(.metadata.name)"')

  local rs
  for rs in $(marked_replicasets); do
    k annotate replicaset "$rs" "$RETIRE_KEY-" >/dev/null
    k label replicaset "$rs" "$RELEASE_KEY-" >/dev/null
  done
  # The restored Deployment (live, so its uid finds the ReplicaSets it took back).
  if [ -n "$(backup_object Deployment "$api_name")" ]; then
    unlabel_old_api_pods "$(get_json "deployment.apps/$api_name")"
  fi
  k delete secret "$BACKUP"
  echo "::endgroup::"
  serving_report
}

case "$phase" in
  plan) plan ;;
  deploy) deploy ;;
  restore) restore ;;
  *) die "usage: $0 plan|deploy|restore [helm value args...]" ;;
esac
