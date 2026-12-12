#!/usr/bin/env bash
# Rehearses the first Helm cutover on a throwaway kind cluster, running deploy/helm-deploy.sh
# exactly as the staging workflow does, against stand-ins: the old plain manifests
# (old-manifests.yaml), a busybox image that plays each release (standin/) and the
# TargetGroupBinding CRD without its controller. A prober pod calls the API Service every second
# the whole time; any failed request fails the rehearsal.
#
# Scenarios, in order, on the same cluster:
#   1. no cutover allowed               -> refused, nothing changed
#   2. a second binding on the group    -> refused, nothing changed
#      2b. a ServiceAccount a workload runs under is missing -> refused, nothing changed
#   3. first cutover, migration fails   -> refused after the migration, old API and worker untouched
#   4. first cutover, new pods never ready -> release rolled back, old pods still serving through
#      the same Service and binding; then restore puts the old Deployments back on the same pods
#   5. first cutover succeeds           -> Service and binding adopted in place, old pods retired,
#      and Helm the only owner of their fields (no before-first-apply left, NRC-59)
#   6. later upgrade, migration fails   -> Helm's pre-upgrade hook stops it, release keeps serving
#   7. later upgrade succeeds           -> rolling update, no failed request
# Throughout, another app in the same namespace (other-app.yaml) whose pods match the old API's
# selector, and whose ReplicaSet another release marked to retire, must stay exactly as it is.
#
# Needs docker, kind, kubectl, helm 4, jq and yq (mikefarah v4). Env: CLUSTER (default
# nrc-cutover-rehearsal), NODE_IMAGE, KEEP_CLUSTER=1 to keep the cluster afterwards,
# KIND_INTERNAL=1 when this runs in a container on the docker host (joins the kind network).
set -Eeuo pipefail
trap 'echo "REHEARSAL ERROR line $LINENO: \"$BASH_COMMAND\" failed" >&2' ERR

HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
CLUSTER="${CLUSTER:-nrc-cutover-rehearsal}"
NODE_IMAGE="${NODE_IMAGE:-kindest/node:v1.35.8@sha256:07b2536e30b803ed61d1677a79df6115f798ce64c80f9e22f6ed45afd09323c0}"
export RELEASE=nrc-marketing-api NAMESPACE=nrc-marketing CHART="$ROOT/deploy/helm/nrc-marketing-api"
export DRAIN_SECONDS=5 MIGRATION_TIMEOUT=180
DEPLOY="$ROOT/deploy/helm-deploy.sh"
VALUES=(-f "$CHART/values-staging.yaml" -f "$HERE/values-rehearsal.yaml")
VARIANTS=(old migration-fails never-ready good good-2)
# The old API's own pods: the other app's pods carry app=marketing-api too (other-app.yaml).
OLD_API_PODS_SEL='app=marketing-api,!track'
NEW_API_SEL="app.kubernetes.io/instance=$RELEASE,app.kubernetes.io/component=api"
NEW_WORKER_SEL="app.kubernetes.io/instance=$RELEASE,app.kubernetes.io/component=worker"

k() { kubectl -n "$NAMESPACE" "$@"; }

for tool in docker kind kubectl helm jq yq; do
  command -v "$tool" >/dev/null || { echo "$tool is not installed" >&2; exit 1; }
done

cleanup() {
  if [ "${KEEP_CLUSTER:-}" = 1 ]; then
    echo "Keeping cluster $CLUSTER (kind delete cluster --name $CLUSTER)"
  else
    kind delete cluster --name "$CLUSTER" >/dev/null 2>&1 || true
  fi
}

# ---- checks -------------------------------------------------------------------------------

PASSED=0
dump() {
  echo "---- cluster state" >&2
  k get deploy,rs,pods,svc,endpointslices,jobs,secrets -o wide >&2 || true
  k get targetgroupbindings.elbv2.k8s.aws -o yaml >&2 || true
  helm -n "$NAMESPACE" history "$RELEASE" >&2 || true
  echo "---- prober (last 20)" >&2
  k logs prober --tail=20 >&2 || true
}
fail() { echo "FAIL: $*" >&2; dump; exit 1; }
expect() {  # <what> <actual> <expected>
  if [ "$2" = "$3" ]; then
    echo "  ok    $1"
    PASSED=$((PASSED + 1))
  else
    fail "$1: expected [$3], got [$2]"
  fi
}

uid() { k get "$1" -o jsonpath='{.metadata.uid}' --ignore-not-found; }
live_pods() {  # <label selector>: uids of pods that are not terminating
  k get pods -l "$1" -o json \
    | jq -r '[.items[] | select(.metadata.deletionTimestamp == null) | .metadata.uid] | sort | join(",")'
}
ready_ips() {
  k get endpointslices -l kubernetes.io/service-name=marketing-api -o json \
    | jq -r '[.items[].endpoints[]? | select(.conditions.ready == true) | .addresses[]] | unique | join(",")'
}
pod_ips() {  # <label selector>
  k get pods -l "$1" -o json \
    | jq -r '[.items[] | select(.metadata.deletionTimestamp == null) | .status.podIP] | sort | join(",")'
}
svc_selector() { k get service marketing-api -o json | jq -c '.spec.selector'; }
helm_owned() {  # <resource>: "yes" when it carries Helm's ownership label
  k get "$1" -o json --show-managed-fields | jq -r 'if .metadata.labels["app.kubernetes.io/managed-by"] == "Helm" then "yes" else "no" end'
}
leftover_owners() {  # <resource>: field managers the old manifests left (NRC-59), comma separated
  k get "$1" -o json --show-managed-fields | jq -r '[.metadata.managedFields[]?.manager
    | select(. == "before-first-apply" or . == "kubectl-client-side-apply")] | unique | join(",")'
}
# Staging's Service and binding carry a kubectl-client-side-apply field owner from the years of
# plain `kubectl apply`; that owner is what the deploy drops. The runner's kubectl does not leave
# one on a fresh object, and a failed cutover's restore replaces the objects, so give both that
# owner explicitly before each cutover that should drop it.
give_old_apply_owner() {
  local adopted
  for adopted in service/marketing-api targetgroupbinding.elbv2.k8s.aws/marketing-api; do
    # A new value each time: an unchanged annotation is a no-op that records no owner.
    k annotate "$adopted" rehearsal.nrc/applied-at="$(date +%s%N)" --overwrite \
      --field-manager=kubectl-client-side-apply >/dev/null
    expect "$adopted has the client-side apply owner" \
      "$(has_manager "$adopted" kubectl-client-side-apply)" yes
  done
}
has_manager() {  # <resource> <manager>: "yes" when that field manager owns something on it
  k get "$1" -o json --show-managed-fields | jq -r --arg m "$2" 'if any(.metadata.managedFields[]?; .manager == $m) then "yes" else "no" end'
}
release_state() { helm -n "$NAMESPACE" status "$RELEASE" -o json 2>/dev/null | jq -r '"\(.version) \(.info.status)"' || echo none; }
backup_exists() { if [ -n "$(k get secret "$RELEASE-cutover-backup" --ignore-not-found -o name)" ]; then echo yes; else echo no; fi; }
retiring_count() {  # ReplicaSets marked to retire, the other app's (marked by its own release) aside
  k get replicasets -o json | jq --arg other "$OTHER_RS_UID" \
    '[.items[] | select(.metadata.annotations["nrc-marketing/cutover"] == "retire" and .metadata.uid != $other)] | length'
}
other_rs() {
  k get replicasets -l track=reports -o json \
    | jq -c '[.items[] | {uid: .metadata.uid, labels: .metadata.labels, retire: .metadata.annotations["nrc-marketing/cutover"]}]'
}
other_pods() {
  k get pods -l track=reports -o json \
    | jq -c '[.items[] | select(.metadata.deletionTimestamp == null) | {uid: .metadata.uid, labels: .metadata.labels}] | sort_by(.uid)'
}

now() { date +%s; }
# Prober lines since <epoch>: "<epoch> ok <variant>" or "<epoch> FAIL".
probes_since() { k logs prober | awk -v t="$1" '$1 >= t'; }
expect_no_failed_requests() {  # <since epoch>
  local lines failed
  lines="$(probes_since "$1")"
  failed="$(grep -c FAIL <<<"$lines" || true)"
  expect "no failed request through the Service ($(wc -l <<<"$lines") probes)" "$failed" 0
}
answers_since() {  # <since epoch>: the variants that answered, in the order each first answered
  probes_since "$1" | awk '$2 == "ok" && !seen[$3]++ {print $3}' | paste -sd, -
}
# helm --wait returns once the new pods are ready, which can be a few seconds before the Service
# sends them a request, so the prober may not have met the new release yet. Polls until <variant>
# has answered since <epoch>, for at most <seconds>; the checks after it fail if it never does.
wait_for_answer() {  # <since epoch> <variant> <seconds>
  local deadline=$(($(now) + $3))
  until probes_since "$1" | awk -v v="$2" '$2 == "ok" && $3 == v {seen = 1} END {exit !seen}'; do
    [ "$(now)" -lt "$deadline" ] || return 0
    sleep 1
  done
}

run_deploy() {  # <expected: ok|fail> <tag> [env assignments...]
  local want="$1" tag="$2" status=ok
  shift 2
  echo "  > deploy image.tag=$tag $*"
  if ! env "$@" "$DEPLOY" deploy "${VALUES[@]}" --set image.tag="$tag" >"$LOG" 2>&1; then
    status=fail
  fi
  sed 's/^/    | /' "$LOG"
  expect "deploy with $tag ends $want" "$status" "$want"
}

snapshot_old() {
  OLD_API_UID="$(uid deployment/marketing-api)"
  OLD_WORKER_UID="$(uid deployment/connector-worker)"
  SVC_UID="$(uid service/marketing-api)"
  TGB_UID="$(uid targetgroupbinding.elbv2.k8s.aws/marketing-api)"
  OLD_API_PODS="$(live_pods "$OLD_API_PODS_SEL")"
  OLD_WORKER_PODS="$(live_pods app=connector-worker)"
  OLD_SELECTOR="$(svc_selector)"
  OLD_TGB="$(k get targetgroupbinding.elbv2.k8s.aws/marketing-api -o json | jq -c '{labels: .metadata.labels, annotations: (.metadata.annotations // {}), spec}')"
}

expect_old_untouched() {
  expect "old API Deployment untouched" "$(uid deployment/marketing-api)" "$OLD_API_UID"
  expect "old API Deployment not Helm's" "$(helm_owned deployment/marketing-api)" no
  expect "old worker Deployment untouched" "$(uid deployment/connector-worker)" "$OLD_WORKER_UID"
  expect "old API pods unchanged" "$(live_pods "$OLD_API_PODS_SEL")" "$OLD_API_PODS"
  expect "old worker pod unchanged" "$(live_pods app=connector-worker)" "$OLD_WORKER_PODS"
  expect "Service untouched" "$(uid service/marketing-api)" "$SVC_UID"
  expect "Service selector unchanged" "$(svc_selector)" "$OLD_SELECTOR"
  expect "Service still has the old pods ready" "$(ready_ips)" "$(pod_ips "$OLD_API_PODS_SEL")"
  expect "binding untouched" "$(uid targetgroupbinding.elbv2.k8s.aws/marketing-api)" "$TGB_UID"
  expect "binding labels and spec unchanged" \
    "$(k get targetgroupbinding.elbv2.k8s.aws/marketing-api -o json | jq -c '{labels: .metadata.labels, annotations: (.metadata.annotations // {}), spec}')" "$OLD_TGB"
  expect "no Helm release" "$(release_state)" none
  expect "no backup left" "$(backup_exists)" no
  expect "no leftover cutover migration job" \
    "$(k get job "$RELEASE-cutover-migrations" --ignore-not-found -o name)" ""
}

snapshot_other() {
  OTHER_DEPLOY_UID="$(uid deployment/marketing-api-reports)"
  OTHER_RS="$(other_rs)"
  OTHER_PODS="$(other_pods)"
}

expect_other_untouched() {  # <after which step>
  expect "$1: other app's Deployment untouched" "$(uid deployment/marketing-api-reports)" "$OTHER_DEPLOY_UID"
  expect "$1: other app's ReplicaSet untouched, still marked by its own release" "$(other_rs)" "$OTHER_RS"
  expect "$1: other app's pods unchanged, labels included" "$(other_pods)" "$OTHER_PODS"
}

# ---- cluster ------------------------------------------------------------------------------

LOG="$(mktemp)"
trap 'rm -f "$LOG"; cleanup' EXIT

echo "== Building the stand-in images"
for variant in "${VARIANTS[@]}"; do
  docker build -q --build-arg VARIANT="$variant" -t "nrc-standin:$variant" "$HERE/standin" >/dev/null
done

echo "== Creating kind cluster $CLUSTER"
kind delete cluster --name "$CLUSTER" >/dev/null 2>&1 || true
kind create cluster --name "$CLUSTER" --image "$NODE_IMAGE" --wait 120s
if [ "${KIND_INTERNAL:-}" = 1 ]; then
  kind export kubeconfig --name "$CLUSTER" --internal
  docker network connect kind "$(hostname)" 2>/dev/null || true
fi
for variant in "${VARIANTS[@]}"; do
  kind load docker-image --name "$CLUSTER" "nrc-standin:$variant" >/dev/null
done
echo "Helm $(helm version --short), kubectl $(kubectl version -o json | jq -r .serverVersion.gitVersion) server"

echo "== Staging as it runs before Helm: old manifests, Secrets, binding CRD"
kubectl create namespace "$NAMESPACE"
kubectl apply -f "$HERE/targetgroupbinding-crd.yaml"
kubectl wait --for=condition=Established crd/targetgroupbindings.elbv2.k8s.aws --timeout=60s
for secret in marketing-db-app marketing-db-worker marketing-db-admin marketing-meta; do
  # Rehearsal only: the stand-in image reads nothing from them.
  k create secret generic "$secret" --from-literal=REHEARSAL=1
done
k apply -f "$HERE/old-manifests.yaml"
give_old_apply_owner
k rollout status deployment/marketing-api deployment/connector-worker --timeout=120s
# Another app next to ours; it never gets ready, so wait for its pod to run, not for a rollout.
k apply -f "$HERE/other-app.yaml"
for _ in $(seq 1 60); do
  [ -z "$(k get pods -l track=reports -o name)" ] || break
  sleep 1
done
k wait --for=jsonpath='{.status.phase}'=Running pod -l track=reports --timeout=120s
OTHER_RS_NAME="$(k get replicasets -l track=reports -o jsonpath='{.items[0].metadata.name}')"
OTHER_RS_UID="$(uid "replicaset/$OTHER_RS_NAME")"
# As that release's own unfinished cutover would leave it.
k annotate replicaset "$OTHER_RS_NAME" nrc-marketing/cutover=retire
k label replicaset "$OTHER_RS_NAME" nrc-marketing/cutover-release=nrc-marketing-reports
# shellcheck disable=SC2016 # expands in the prober pod, not here
k run prober --image=nrc-standin:old --image-pull-policy=Never --restart=Never --command -- sh -c \
  'while :; do if out=$(wget -q -T 2 -O - http://marketing-api:8000/whoami); then echo "$(date +%s) ok $out"; else echo "$(date +%s) FAIL"; fi; sleep 1; done'
k wait --for=condition=Ready pod/prober --timeout=60s
sleep 3
snapshot_old
snapshot_other

echo "== 1. Deploy without the first cutover allowed"
t="$(now)"
run_deploy fail good
grep -q "old plain manifests are in the way" "$LOG" || fail "refused for another reason"
expect_old_untouched
expect_no_failed_requests "$t"

echo "== 2. A second binding already serves the target group"
yq 'select(.kind == "TargetGroupBinding") | .metadata.name = "marketing-api-extra"' \
  "$HERE/old-manifests.yaml" | k apply -f -
t="$(now)"
run_deploy fail good CUTOVER=allow
grep -q "is already bound by: marketing-api-extra" "$LOG" || fail "refused for another reason"
k delete targetgroupbinding.elbv2.k8s.aws marketing-api-extra
expect_old_untouched
expect_no_failed_requests "$t"

echo "== 2b. The policy worker's ServiceAccount does not exist yet"
k delete serviceaccount policy-worker
t="$(now)"
run_deploy fail good CUTOVER=allow
grep -q "the chart doesn't create them: policy-worker" "$LOG" || fail "refused for another reason"
yq 'select(.kind == "ServiceAccount" and .metadata.name == "policy-worker")' \
  "$HERE/old-manifests.yaml" | k apply -f -
expect_old_untouched
expect_no_failed_requests "$t"

echo "== 3. First cutover, the migration fails"
t="$(now)"
run_deploy fail migration-fails CUTOVER=allow
grep -q "alembic upgrade head failed (simulated)" "$LOG" || fail "the migration did not run and fail"
grep -q "the old API and worker are still serving" "$LOG" || fail "refused for another reason"
expect_old_untouched
expect_no_failed_requests "$t"
expect "only the old API answered" "$(answers_since "$t")" old

echo "== 4. First cutover, the new pods never become ready"
t="$(now)"
run_deploy fail never-ready CUTOVER=allow HELM_TIMEOUT=60s
grep -q "the old pods are still serving" "$LOG" || fail "failed for another reason"
expect "release rolled back (uninstalled)" "$(release_state)" none
expect "old API pods still running, same pods" "$(live_pods "$OLD_API_PODS_SEL")" "$OLD_API_PODS"
expect "old worker pod still running, same pod" "$(live_pods app=connector-worker)" "$OLD_WORKER_PODS"
expect "Service kept (same object)" "$(uid service/marketing-api)" "$SVC_UID"
expect "binding kept (same object)" "$(uid targetgroupbinding.elbv2.k8s.aws/marketing-api)" "$TGB_UID"
expect "Service routes to the old pods" "$(ready_ips)" "$(pod_ips "$OLD_API_PODS_SEL")"
expect "no new Deployments left" \
  "$(k get deployments -o name --field-selector metadata.name!=marketing-api-reports | wc -l)" 0
expect "backup kept for restore" "$(backup_exists)" yes
expect_no_failed_requests "$t"
expect "only the old API answered" "$(answers_since "$t")" old
expect_other_untouched "after the failed install"

echo "== 4b. Restore the old manifests' objects"
t="$(now)"
"$DEPLOY" restore "${VALUES[@]}" --set image.tag=never-ready >"$LOG" 2>&1 || { cat "$LOG"; fail "restore failed"; }
sed 's/^/    | /' "$LOG"
OLD_API_UID="$(uid deployment/marketing-api)"
OLD_WORKER_UID="$(uid deployment/connector-worker)"
expect_old_untouched
expect "old ReplicaSets unmarked" "$(retiring_count)" 0
expect "old API pods carry only their own labels" \
  "$(k get pods -l "$OLD_API_PODS_SEL" -o json | jq -c '[.items[].metadata.labels | has("app.kubernetes.io/component")] | unique')" '[false]'
expect_no_failed_requests "$t"
expect_other_untouched "after restore"

echo "== 5. First cutover succeeds"
give_old_apply_owner
t="$(now)"
# A controller writes to each adopted object between the deploy reading it and dropping the old
# field owners (NRC-59 review): the drop must notice, read again, and keep that writer's entry.
# shellcheck disable=SC2016 # expanded later, by the deploy script running the hook
RACE='kubectl -n "$NAMESPACE" annotate "$1" rehearsal.nrc/touched="$(date +%s%N)" --overwrite --field-manager=rehearsal-controller >/dev/null'
run_deploy ok good CUTOVER=allow FIELD_OWNER_RACE_HOOK="$RACE"
grep -q "service/marketing-api: changed while dropping the old field owners" "$LOG" \
  || fail "the concurrent update on the Service was not noticed"
grep -q "service/marketing-api: dropped field owners left by the old manifests" "$LOG" \
  || fail "the old field owners were not dropped from the Service after reading it again"
expect "release deployed" "$(release_state)" "1 deployed"
expect "Service adopted in place" "$(uid service/marketing-api)" "$SVC_UID"
expect "Service now Helm's" "$(helm_owned service/marketing-api)" yes
expect "binding adopted in place" "$(uid targetgroupbinding.elbv2.k8s.aws/marketing-api)" "$TGB_UID"
expect "binding now Helm's" "$(helm_owned targetgroupbinding.elbv2.k8s.aws/marketing-api)" yes
expect "Service has no field owner left by the old manifests" "$(leftover_owners service/marketing-api)" ""
expect "binding has no field owner left by the old manifests" \
  "$(leftover_owners targetgroupbinding.elbv2.k8s.aws/marketing-api)" ""
expect "Service keeps the concurrent writer as an owner" "$(has_manager service/marketing-api rehearsal-controller)" yes
expect "binding keeps the concurrent writer as an owner" \
  "$(has_manager targetgroupbinding.elbv2.k8s.aws/marketing-api rehearsal-controller)" yes
expect "binding spec unchanged" \
  "$(k get targetgroupbinding.elbv2.k8s.aws/marketing-api -o json | jq -c .spec)" "$(jq -c .spec <<<"$OLD_TGB")"
expect "old API pods gone" "$(live_pods "$OLD_API_PODS_SEL")" ""
expect "old worker pod gone" "$(live_pods app=connector-worker)" ""
expect "Service routes to the new API pods" "$(ready_ips)" "$(pod_ips "$NEW_API_SEL")"
expect "new worker running" \
  "$(k get pods -l "$NEW_WORKER_SEL" -o jsonpath='{.items[*].status.phase}')" Running
expect "backup removed" "$(backup_exists)" no
expect "nothing left to retire" "$(retiring_count)" 0
wait_for_answer "$t" good 60
expect_no_failed_requests "$t"
expect "old, then the new release answered" "$(answers_since "$t")" old,good
expect_other_untouched "after the cutover"
NEW_API_PODS="$(live_pods "$NEW_API_SEL")"

echo "== 6. Later upgrade, the migration fails"
t="$(now)"
run_deploy fail migration-fails
expect "release still on revision 1 or rolled back to it" \
  "$(k get deployment marketing-api -o jsonpath='{.spec.template.spec.containers[0].image}')" nrc-standin:good
expect "API pods unchanged" "$(live_pods "$NEW_API_SEL")" "$NEW_API_PODS"
expect_no_failed_requests "$t"
expect "only the current release answered" "$(answers_since "$t")" good

echo "== 7. Later upgrade succeeds"
t="$(now)"
run_deploy ok good-2
expect "release deployed" "$(release_state | cut -d' ' -f2)" deployed
wait_for_answer "$t" good-2 60
expect_no_failed_requests "$t"
expect "rolled from good to good-2" "$(answers_since "$t")" good,good-2
# Old pods finish terminating (preStop + grace period) before the last check.
sleep 8
expect "the latest probe answered good-2" "$(k logs prober --tail=1 | awk '{print $2, $3}')" "ok good-2"
expect_other_untouched "after the later upgrades"

echo
echo "REHEARSAL PASSED: $PASSED checks"
