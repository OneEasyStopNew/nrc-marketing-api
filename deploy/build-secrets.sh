#!/usr/bin/env bash
# Builds the plain k8s Secrets of a deploy from Secrets Manager (no External Secrets yet). Called
# by .github/workflows/deploy-staging.yml with the secret ids in the environment; tested with
# stub aws, kubectl and jq (tests/test_build_secrets.py). Values never reach the log or argv.
set -euo pipefail
umask 077

# <secret id> <key>: one field of a JSON secret, non-empty and on one line (each value
# becomes one KEY=VALUE line of an env file below).
field() {
  aws secretsmanager get-secret-value --secret-id "$1" \
      --query SecretString --output text \
    | jq -er --arg k "$2" '.[$k] | strings | select(length > 0 and (test("[\r\n]") | not))' \
    || { echo "secret $1 has no usable '$2'" >&2; return 1; }
}
enc() { jq -rn --arg v "$1" '$v | @uri'; }
# <secret id>: one get-secret-value call. Succeeds with the whole response in $entry (the
# version id and the secret string of that one version; never printed) and the version id in
# $version. Fails when the entry was never created; any other error stops the deploy.
read_entry() {
  local err errfile="$RUNNER_TEMP/read.err"
  if entry="$(aws secretsmanager get-secret-value --secret-id "$1" --output json 2>"$errfile")"; then
    rm -f "$errfile"
    version="$(jq -er '.VersionId' <<<"$entry")" || { echo "secret $1 has no VersionId" >&2; exit 1; }
    return 0
  fi
  err="$(cat "$errfile")"
  rm -f "$errfile"
  if grep -q ResourceNotFoundException <<<"$err"; then
    return 1
  fi
  echo "reading secret $1 failed: $err" >&2
  exit 1
}
# <secret id> <key>: a field of the version held in $entry, same rules as field().
entry_field() {
  jq -er --arg k "$2" \
      '.SecretString | fromjson | .[$k] | strings | select(length > 0 and (test("[\r\n]") | not))' \
      <<<"$entry" \
    || { echo "secret $1 has no usable '$2'" >&2; return 1; }
}

app_user="$(field "$APP_SECRET" username)"
app_pass="$(field "$APP_SECRET" password)"
worker_user="$(field "$WORKER_SECRET" username)"
worker_pass="$(field "$WORKER_SECRET" password)"
admin_user="$(field "$ADMIN_SECRET" username)"
admin_pass="$(field "$ADMIN_SECRET" password)"
for value in "$app_pass" "$worker_pass" "$admin_pass"; do
  echo "::add-mask::$value"
  echo "::add-mask::$(enc "$value")"
done
# The staging Meta app (NRC-13). The app id is public; the app secret and the key that
# seals provider tokens at rest are not.
meta_app_id="$(field "$META_SECRET" app_id)"
meta_app_secret="$(field "$META_SECRET" app_secret)"
token_key="$(field "$META_SECRET" token_encryption_key)"
echo "::add-mask::$meta_app_secret"
echo "::add-mask::$token_key"

url() {  # <user> <password>
  printf 'postgresql+asyncpg://%s:%s@%s:5432/%s?ssl=require' \
    "$(enc "$1")" "$(enc "$2")" "$DB_HOST" "$DB_NAME"
}
libpq_url() {  # <user> <password>: the form KEDA's PostgreSQL scaler reads
  printf 'postgresql://%s:%s@%s:5432/%s?sslmode=require' \
    "$(enc "$1")" "$(enc "$2")" "$DB_HOST" "$DB_NAME"
}
apply_secret() {  # <name>, KEY=VALUE lines on stdin
  local file="$RUNNER_TEMP/$1.env"
  cat > "$file"
  kubectl -n "$NAMESPACE" create secret generic "$1" --from-env-file="$file" \
    --dry-run=client -o yaml | kubectl apply -f - >/dev/null
  rm -f "$file"
  echo "Secret $1 updated"
}

apply_secret marketing-db-app <<EOF
DATABASE_URL=$(url "$app_user" "$app_pass")
EOF
apply_secret marketing-db-worker <<EOF
DATABASE_URL=$(url "$worker_user" "$worker_pass")
WORKER_DATABASE_URL=$(url "$worker_user" "$worker_pass")
KEDA_DATABASE_URL=$(libpq_url "$worker_user" "$worker_pass")
EOF
# The migration job sets these passwords on the two login roles (as SCRAM verifiers),
# so RDS Proxy, which logs in with the same secrets, keeps working.
apply_secret marketing-db-admin <<EOF
MIGRATION_DATABASE_URL=$(url "$admin_user" "$admin_pass")
APP_DB_PASSWORD=$app_pass
WORKER_DB_PASSWORD=$worker_pass
EOF
# Read by the API (connect flow, token sealing) and the connector worker (publishing).
apply_secret marketing-meta <<EOF
META_APP_ID=$meta_app_id
META_APP_SECRET=$meta_app_secret
TOKEN_ENCRYPTION_KEY=$token_key
EOF

# Threads (NRC-34), LinkedIn (NRC-36), X (NRC-71), for the API and the connector worker.
# Optional in the pods (secrets.optional): a missing entry keeps that channel off. Its Secret
# from an earlier deploy is deleted, so pods started from now on can't pick up old credentials.

# Pods read a Secret only when they start. channel_state gets one line per channel (the entry's
# Secrets Manager version id, or "absent"); its hash goes to the chart as channelSecretsHash,
# so a changed, removed or restored entry changes both pod templates, even at the same commit.
# One read per channel gives the version id and both fields, so the hash and the applied Secret
# always describe the same version, even if the entry is rotated while the deploy runs.
# <secret id> <k8s Secret> <id key> <secret key> <ID ENV> <SECRET ENV>
channel_state=""
channel_secret() {
  local id secret deleted entry version
  if ! read_entry "$1"; then
    channel_state+="$2 absent"$'\n'
    deleted="$(kubectl -n "$NAMESPACE" delete secret "$2" --ignore-not-found)"
    if [[ -n "$deleted" ]]; then
      echo "::notice::$1 is not in Secrets Manager: deleted the old Secret $2, that channel is off"
    else
      echo "::notice::$1 is not in Secrets Manager yet: no Secret $2, that channel stays off"
    fi
    return 0
  fi
  channel_state+="$2 $version"$'\n'
  id="$(entry_field "$1" "$3")"
  secret="$(entry_field "$1" "$4")"
  echo "::add-mask::$secret"
  printf '%s=%s\n%s=%s\n' "$5" "$id" "$6" "$secret" | apply_secret "$2"
}
channel_secret "$THREADS_SECRET" marketing-threads app_id app_secret \
  THREADS_APP_ID THREADS_APP_SECRET
channel_secret "$LINKEDIN_SECRET" marketing-linkedin client_id client_secret \
  LINKEDIN_CLIENT_ID LINKEDIN_CLIENT_SECRET
channel_secret "$X_SECRET" marketing-x client_id client_secret X_CLIENT_ID X_CLIENT_SECRET

channel_hash="$(printf '%s' "$channel_state" | sha256sum | cut -d ' ' -f 1)"
echo "Channel Secrets state: $channel_hash"
# The next workflow steps read it as $CHANNEL_SECRETS_HASH.
if [[ -n "${GITHUB_ENV:-}" ]]; then
  echo "CHANNEL_SECRETS_HASH=$channel_hash" >> "$GITHUB_ENV"
fi
