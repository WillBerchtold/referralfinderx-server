#!/usr/bin/env bash
# The API fuzz pass: tools/api_fuzz_edges.py's exact sweep, then Schemathesis reads the running API's own
# openapi.json (the ticket move fed by tools/api_fuzz_links.py) and sends unexpected input to every route, signed in
# as a clinic Master (the `owner` role) and as a lite user.
# It fails on any 500 (the "not a server error" check) and on nothing else: undocumented
# 4xx codes and lax-but-safe validation are documentation, not defects.
#
# The monthly pass sets SCHEMATHESIS_HOOKS=tools.api_fuzz_attacks, which swaps every
# free-text input for an attack string; then the echo check is asked for too and each account's attack log is written
# beside its report (REPORT_DIR/<role>/attacks-sent.ndjson). FUZZ_PHASES and FUZZ_EXAMPLES narrow or widen the pass.
# With the variable unset the run is exactly the CI run.
#
# Needs: the API answering at FUZZ_URL with docs on, against the database
# tools/api_fuzz_seed.py seeded, started with the same SUPABASE_JWT_SECRET this
# shell has; schemathesis on PATH. Writes JUnit and NDJSON reports into REPORT_DIR/<role>/; the
# NDJSON is the per-request record.
#
#   tools/api_fuzz_run.sh REPORT_DIR
set -uo pipefail

REPORT_DIR=${1:?usage: tools/api_fuzz_run.sh REPORT_DIR}
FUZZ_URL=${FUZZ_URL:-http://127.0.0.1:8790}
mkdir -p "$REPORT_DIR"
cd "$(dirname "$0")/.." || exit 1

status=0
CHECKS=not_a_server_error
if [ -n "${SCHEMATHESIS_HOOKS:-}" ]; then
  CHECKS=not_a_server_error,no_unescaped_echo
fi
# The exact part first: every integer parameter of every GET route past Postgres's range.
# FUZZ_SKIP_EDGES skips it.
if [[ -z "${FUZZ_SKIP_EDGES:-}" ]]; then
  # shellcheck disable=SC2086 # the accounts are a space-separated list, split on purpose
  python tools/api_fuzz_edges.py ${FUZZ_ACCOUNTS:-owner@example.org lite@example.org} || status=1
fi

# FUZZ_ONLY_OPERATIONS, one "METHOD /path" per line, runs only those operations; unset, every operation.
ONLY=()
if [[ -n "${FUZZ_ONLY_OPERATIONS:-}" ]]; then
  while IFS= read -r name; do
    [[ -n "$name" ]] && ONLY+=(--include-name "$name")
  done <<< "$FUZZ_ONLY_OPERATIONS"
fi

# FUZZ_ACCOUNTS narrows the accounts (a local run split across calls); CI uses the default, both.
ACCOUNTS=${FUZZ_ACCOUNTS:-owner@example.org lite@example.org}
for email in $ACCOUNTS; do
  role=${email%%@*}
  # The pass before may have changed or removed this account; each pass starts from the seeded accounts.
  python tools/api_fuzz_seed.py reset || exit 1
  mkdir -p "$REPORT_DIR/$role"
  if [ -n "${SCHEMATHESIS_HOOKS:-}" ]; then
    export FUZZ_ATTACKS_FILE="$REPORT_DIR/$role/attacks-sent.ndjson"
    rm -f "$FUZZ_ATTACKS_FILE"
  else
    unset FUZZ_ATTACKS_FILE
  fi
  token=$(python tools/api_fuzz_seed.py token "$email") || exit 1
  # The schema this pass reads: the API's own, with the ticket move fed the ids this account lists right after the
  # reset (tools/api_fuzz_links.py), so a move pairs a ticket with another queue in many requests, not by luck.
  FUZZ_TOKEN=$token python tools/api_fuzz_links.py "$FUZZ_URL" "$REPORT_DIR/$role/openapi-fed.json" || exit 1
  # One worker and no example database, so the same seed sends the same requests every run and two runs
  # compare like with like: almost every route row comes out identical between two runs this way, against far
  # fewer with two workers or a kept database, at the same time per run (the API, not the client, is the
  # bottleneck).
  # Excluded: the routes that end the token's own sessions (every later request would
  # be a 401), and the ones that only work through the real sign-in service's admin
  # API (password-change proof, two-step reset, password reset); the CI API has none
  # and those answer "not configured"; a deployment with the admin API configured can cover them.
  # POST /users (create_user_users_post) for the same reason: a valid body reaches the sign-in service's
  # admin API, which the CI API has no admin credentials for, so it answers 503. An excluded route is left
  # out, not lost.
  schemathesis run "$REPORT_DIR/$role/openapi-fed.json" --url "$FUZZ_URL" \
    -H "Authorization: Bearer $token" \
    -c "$CHECKS" \
    --phases "${FUZZ_PHASES:-examples,coverage,fuzzing,stateful}" \
    -n "${FUZZ_EXAMPLES:-50}" --seed "${FUZZ_SEED:-4242}" -w "${FUZZ_WORKERS:-1}" \
    --generation-database none \
    --request-timeout 30 \
    --exclude-path /me/password-changed \
    --exclude-path /me/sign-out \
    --exclude-path /me/sign-out-everywhere \
    --exclude-path '/users/{user_id}/sign-out-everywhere' \
    --exclude-path '/users/{user_id}/mfa/reset' \
    --exclude-path '/users/{user_id}/reset-password' \
    --exclude-operation-id create_user_users_post \
    ${ONLY[@]+"${ONLY[@]}"} \
    --report junit,ndjson --report-dir "$REPORT_DIR/$role" \
    --no-color --output-sanitize true || status=1
done
exit $status
