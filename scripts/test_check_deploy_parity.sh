#!/usr/bin/env bash
# =============================================================================
# test_check_deploy_parity.sh
#
# Stub-harness for the issue #290 cron wrapper. Mandatory shell-shape ISC-1
# (FixIssue v6.4.0 / 2026-05-12 / issue #52) — static grep does not prove
# control-flow propagation in `.sh`, `.hook.ts`, or cron wrappers. This file
# wraps `check-deploy-parity-cron.sh` with stubs for `curl`, `ssh`, and
# `shasum` so we can prove the wrapper aborts at the loud-assert points,
# fires the Telegram alert path on failure, and reaches the OK path on
# success — all without touching dora or the live Telegram bot.
#
# Run: bash scripts/test_check_deploy_parity.sh
#   or: ./scripts/test_check_deploy_parity.sh
# Pass condition: prints "ALL_TESTS_PASS" with exit 0.
# =============================================================================

set -uo pipefail   # gotcha #81 — same posture as the wrappers under test

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WRAPPER="${REPO_ROOT}/scripts/check-deploy-parity-cron.sh"
PARITY="${REPO_ROOT}/scripts/check-deploy-parity.sh"

if [[ ! -f "$WRAPPER" ]] || [[ ! -f "$PARITY" ]]; then
  echo "FAIL: wrapper or parity script missing under $REPO_ROOT/scripts/" >&2
  exit 1
fi

TMPDIR_HARNESS="$(mktemp -d -t parity-harness-XXXXXX)"
trap 'rm -rf "$TMPDIR_HARNESS"' EXIT

CURL_LOG="${TMPDIR_HARNESS}/curl_posts.log"
: > "$CURL_LOG"

STUB_BIN="${TMPDIR_HARNESS}/bin"
mkdir -p "$STUB_BIN"

# ── curl stub: log payload, return configurable HTTP code via env var ──────
cat > "$STUB_BIN/curl" <<'STUB_CURL'
#!/usr/bin/env bash
# Stub curl. Logs the POST payload. Returns the http_code requested via
# STUB_CURL_HTTP_CODE (default 200) for -w '%{http_code}' callers.
log_file="${STUB_CURL_LOG:-/dev/null}"
{
  echo "CURL_CALL: $*"
  for arg in "$@"; do
    if [[ "$arg" == text=* ]] || [[ "$arg" == chat_id=* ]]; then
      echo "  ARG: $arg"
    fi
  done
} >> "$log_file"
# Replicate the -w '%{http_code}' contract — print code to stdout
printf '%s' "${STUB_CURL_HTTP_CODE:-200}"
STUB_CURL
chmod +x "$STUB_BIN/curl"

# ── ssh stub: behaviour depends on STUB_SSH_MODE ───────────────────────────
cat > "$STUB_BIN/ssh" <<'STUB_SSH'
#!/usr/bin/env bash
# Modes: match | mismatch | missing | fail
case "${STUB_SSH_MODE:-match}" in
  match)    echo "deadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeef" ;;
  mismatch) echo "cafebabecafebabecafebabecafebabecafebabecafebabecafebabecafebabe" ;;
  missing)  echo "missing" ;;
  fail)     exit 255 ;;
esac
STUB_SSH
chmod +x "$STUB_BIN/ssh"

# ── shasum stub: always return the "match" hash ─────────────────────────────
cat > "$STUB_BIN/shasum" <<'STUB_SHASUM'
#!/usr/bin/env bash
echo "deadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeef  stub"
STUB_SHASUM
chmod +x "$STUB_BIN/shasum"

# ── Fake repo + env in a sandboxed HOME ─────────────────────────────────────
FAKE_HOME="${TMPDIR_HARNESS}"
FAKE_REPO="${FAKE_HOME}/live/ralph-trades-v3"
mkdir -p "$FAKE_REPO/engine/src/live" "$FAKE_REPO/engine/src" "$FAKE_REPO/scripts" "$FAKE_REPO/services/nt-webhook"
touch \
  "$FAKE_REPO/engine/src/live/executor.py" \
  "$FAKE_REPO/engine/src/main.py" \
  "$FAKE_REPO/engine/src/coordinator.py" \
  "$FAKE_REPO/scripts/refresh_bench.ts" \
  "$FAKE_REPO/services/nt-webhook/RalphFillsExporter.cs"

# Copy the parity scripts into the fake repo so SCRIPT_DIR resolves correctly.
cp "$WRAPPER" "$FAKE_REPO/scripts/check-deploy-parity-cron.sh"
cp "$PARITY" "$FAKE_REPO/scripts/check-deploy-parity.sh"
chmod +x "$FAKE_REPO/scripts/check-deploy-parity-cron.sh" "$FAKE_REPO/scripts/check-deploy-parity.sh"

FAKE_WRAPPER="$FAKE_REPO/scripts/check-deploy-parity-cron.sh"

FAKE_ENV="${TMPDIR_HARNESS}/fake.env"
cat > "$FAKE_ENV" <<EOF
DORA_TELEGRAM_BOT_TOKEN=stub-token-123
TELEGRAM_CHAT_ID=stub-chat-456
EOF

run_case() {
  local case_name="$1"
  local ssh_mode="$2"
  local http_code="$3"
  local expected_exit="$4"
  local must_contain="$5"
  local must_not_contain="${6:-}"

  : > "$CURL_LOG"
  local actual_exit=0
  env -i \
    PATH="$STUB_BIN:/usr/bin:/bin" \
    HOME="$FAKE_HOME" \
    STUB_CURL_LOG="$CURL_LOG" \
    STUB_CURL_HTTP_CODE="$http_code" \
    STUB_SSH_MODE="$ssh_mode" \
    DORA_ENV="$FAKE_ENV" \
    HOSTNAME="macbookpro" \
    bash "$FAKE_WRAPPER" >/dev/null 2>&1 || actual_exit=$?

  if [[ "$actual_exit" != "$expected_exit" ]]; then
    echo "FAIL [$case_name]: expected exit=$expected_exit, got $actual_exit"
    echo "  CURL log:"
    sed 's/^/    /' "$CURL_LOG" 2>/dev/null || echo "    (empty)"
    return 1
  fi

  if [[ -n "$must_contain" ]] && ! grep -qF "$must_contain" "$CURL_LOG"; then
    echo "FAIL [$case_name]: CURL log missing '$must_contain'"
    sed 's/^/    /' "$CURL_LOG" 2>/dev/null || true
    return 1
  fi

  if [[ -n "$must_not_contain" ]] && grep -qF "$must_not_contain" "$CURL_LOG"; then
    echo "FAIL [$case_name]: CURL log contains forbidden '$must_not_contain'"
    sed 's/^/    /' "$CURL_LOG" 2>/dev/null || true
    return 1
  fi

  local posts
  posts=$(wc -l < "$CURL_LOG" | tr -d ' ')
  echo "PASS [$case_name]: exit=$actual_exit (curl_log_lines=${posts})"
  return 0
}

FAIL_COUNT=0

# Case 1 — happy path: hash match, Telegram 200 → exit 0, STARTING + OK fire.
run_case "happy_path"             "match"    "200" "0" "STARTING"                 || FAIL_COUNT=$((FAIL_COUNT+1))

# Case 2 — hash mismatch: ssh returns different hash → exit 1, FAILED fires.
run_case "hash_mismatch"          "mismatch" "200" "1" "FAILED"     "OK — Mac"     || FAIL_COUNT=$((FAIL_COUNT+1))

# Case 3 — remote missing: ssh returns "missing" → exit 1, FAILED fires.
run_case "remote_missing"         "missing"  "200" "1" "FAILED"     "OK — Mac"     || FAIL_COUNT=$((FAIL_COUNT+1))

# Case 4 — ssh fails: connection unreachable → exit 1, FAILED fires.
run_case "ssh_fails"              "fail"     "200" "1" "FAILED"     "OK — Mac"     || FAIL_COUNT=$((FAIL_COUNT+1))

# Case 5 — Telegram 404 on STARTING: wrapper aborts at exit 4 (loud-assert).
run_case "telegram_404_starting"  "match"    "404" "4" "STARTING"   ""             || FAIL_COUNT=$((FAIL_COUNT+1))

# Case 6 — missing TELEGRAM_CHAT_ID: wrapper aborts at exit 3 (loud-assert).
EMPTY_ENV="${TMPDIR_HARNESS}/empty.env"
echo "DORA_TELEGRAM_BOT_TOKEN=t" > "$EMPTY_ENV"
case_exit=0
env -i \
  PATH="$STUB_BIN:/usr/bin:/bin" \
  HOME="$FAKE_HOME" \
  STUB_CURL_LOG="$CURL_LOG" \
  STUB_CURL_HTTP_CODE="200" \
  STUB_SSH_MODE="match" \
  DORA_ENV="$EMPTY_ENV" \
  HOSTNAME="macbookpro" \
  bash "$FAKE_WRAPPER" >/dev/null 2>&1 || case_exit=$?
if [[ "$case_exit" == "3" ]]; then
  echo "PASS [missing_chat_id]: exit=3 (loud-assert fired)"
else
  echo "FAIL [missing_chat_id]: expected exit=3, got $case_exit"
  FAIL_COUNT=$((FAIL_COUNT+1))
fi

if [[ $FAIL_COUNT -eq 0 ]]; then
  echo "ALL_TESTS_PASS"
  exit 0
else
  echo "TESTS_FAILED count=$FAIL_COUNT"
  exit 1
fi
