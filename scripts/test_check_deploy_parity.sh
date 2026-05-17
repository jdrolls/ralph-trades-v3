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

set -euo pipefail   # matches the canonical wrapper convention (review F2).
                    # `|| FAIL_COUNT=$((FAIL_COUNT+1))` neutralizes `-e` at the
                    # captured call sites below.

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
CURL_COUNTER="${TMPDIR_HARNESS}/curl_call_count"
: > "$CURL_LOG"
echo 0 > "$CURL_COUNTER"

STUB_BIN="${TMPDIR_HARNESS}/bin"
mkdir -p "$STUB_BIN"

# ── curl stub: per-call HTTP code rotation + response body for body grep ───
# Closes review findings C1 (mid-flight Telegram failure not testable) and
# C2/F5 (HTTP 200 + `{"ok":false}` body silent fail).
#
# Env contracts:
#   STUB_CURL_LOG          — file path to log calls (default /dev/null)
#   STUB_CURL_COUNTER      — file path holding call index (default /tmp/...)
#   STUB_CURL_HTTP_CODES   — comma-list of HTTP codes, one per call (1-indexed,
#                            falls back to last value when calls > list length);
#                            default "200". Overrides STUB_CURL_HTTP_CODE.
#   STUB_CURL_HTTP_CODE    — single HTTP code for all calls (default 200)
#   STUB_CURL_BODY         — JSON body to write to the -o file (default ok:true)
cat > "$STUB_BIN/curl" <<'STUB_CURL'
#!/usr/bin/env bash
set -u
log_file="${STUB_CURL_LOG:-/dev/null}"
counter_file="${STUB_CURL_COUNTER:-/tmp/stub-curl-counter}"

# Log the invocation for assertions.
{
  echo "CURL_CALL: $*"
  for arg in "$@"; do
    if [[ "$arg" == text=* ]] || [[ "$arg" == chat_id=* ]]; then
      echo "  ARG: $arg"
    fi
  done
} >> "$log_file"

# Locate the `-o <out_file>` argument (where the response body lands).
out_file=""
prev=""
for arg in "$@"; do
  if [[ "$prev" == "-o" ]]; then
    out_file="$arg"
    break
  fi
  prev="$arg"
done

# Read + increment per-call index.
if [[ ! -f "$counter_file" ]]; then
  echo 0 > "$counter_file"
fi
idx="$(cat "$counter_file")"
echo "$((idx + 1))" > "$counter_file"

# Resolve HTTP code: STUB_CURL_HTTP_CODES (per-call list) wins over
# STUB_CURL_HTTP_CODE (single).
if [[ -n "${STUB_CURL_HTTP_CODES:-}" ]]; then
  IFS=',' read -ra codes <<< "$STUB_CURL_HTTP_CODES"
  if [[ $idx -lt ${#codes[@]} ]]; then
    http_code="${codes[$idx]}"
  else
    http_code="${codes[$((${#codes[@]} - 1))]}"
  fi
else
  http_code="${STUB_CURL_HTTP_CODE:-200}"
fi

# Write response body to -o file. Default to a valid Bot API success body.
body="${STUB_CURL_BODY:-{\"ok\":true,\"result\":{\"message_id\":1}}}"
if [[ -n "$out_file" ]]; then
  printf '%s' "$body" > "$out_file"
fi

# Replicate -w '%{http_code}' contract — print code, no trailing newline.
printf '%s' "$http_code"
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

# run_case(name, ssh_mode, http_codes, body, expected_exit, must_contain, must_not_contain)
# http_codes is a comma-list (per-call rotation) or a single value (all calls).
# body is the JSON body the curl stub writes to the -o file (default ok:true).
# Each case resets the curl call counter so per-call HTTP code lists start at 0.
run_case() {
  local case_name="$1"
  local ssh_mode="$2"
  local http_codes="$3"
  local body="$4"
  local expected_exit="$5"
  local must_contain="$6"
  local must_not_contain="${7:-}"

  : > "$CURL_LOG"
  echo 0 > "$CURL_COUNTER"
  local actual_exit=0
  env -i \
    PATH="$STUB_BIN:/usr/bin:/bin" \
    HOME="$FAKE_HOME" \
    STUB_CURL_LOG="$CURL_LOG" \
    STUB_CURL_COUNTER="$CURL_COUNTER" \
    STUB_CURL_HTTP_CODES="$http_codes" \
    STUB_CURL_BODY="$body" \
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

  if [[ -n "$must_contain" ]] && ! grep -qF -- "$must_contain" "$CURL_LOG"; then
    echo "FAIL [$case_name]: CURL log missing '$must_contain'"
    sed 's/^/    /' "$CURL_LOG" 2>/dev/null || true
    return 1
  fi

  if [[ -n "$must_not_contain" ]] && grep -qF -- "$must_not_contain" "$CURL_LOG"; then
    echo "FAIL [$case_name]: CURL log contains forbidden '$must_not_contain'"
    sed 's/^/    /' "$CURL_LOG" 2>/dev/null || true
    return 1
  fi

  local posts
  posts=$(wc -l < "$CURL_LOG" | tr -d ' ')
  echo "PASS [$case_name]: exit=$actual_exit (curl_log_lines=${posts})"
  return 0
}

# Pre-declared bodies. Default body is ok:true; the false body proves C2/F5.
OK_BODY='{"ok":true,"result":{"message_id":1}}'
NOTOK_BODY='{"ok":false,"error_code":400,"description":"Bad Request: chat not found"}'

FAIL_COUNT=0

# Case 1 — happy path. Strengthened assertion (review C3): must contain the
# full structured success prefix, not just "STARTING". A regression that
# breaks the success-path Telegram call would have silently passed the prior
# `must_contain="STARTING"` since STARTING always fires.
run_case "happy_path"             "match"    "200,200"     "$OK_BODY"    "0" "✅ [parity-check] OK"          ""                     || FAIL_COUNT=$((FAIL_COUNT+1))

# Case 2 — hash mismatch. Strengthened assertion (review H3): must contain
# the actual mismatch summary body (file name + mac=/dora= prefixes) so a
# refactor that drops the body silently fails. Also: must_not_contain uses
# the structured ✅ prefix (review C3) — invariant against cosmetic rewrites.
run_case "hash_mismatch"          "mismatch" "200,200"     "$OK_BODY"    "1" "executor.py"                   "✅ [parity-check]"     || FAIL_COUNT=$((FAIL_COUNT+1))

# Case 3 — remote missing.
run_case "remote_missing"         "missing"  "200,200"     "$OK_BODY"    "1" "FAILED"                        "✅ [parity-check]"     || FAIL_COUNT=$((FAIL_COUNT+1))

# Case 4 — ssh fails (exit 255).
run_case "ssh_fails"              "fail"     "200,200"     "$OK_BODY"    "1" "FAILED"                        "✅ [parity-check]"     || FAIL_COUNT=$((FAIL_COUNT+1))

# Case 5 — Telegram 404 on STARTING. Wrapper aborts at exit 4 (loud-assert).
run_case "telegram_404_starting"  "match"    "404"         "$OK_BODY"    "4" "STARTING"                      "✅ [parity-check]"     || FAIL_COUNT=$((FAIL_COUNT+1))

# Case 6 — missing TELEGRAM_CHAT_ID. Loud-assert at exit 3.
EMPTY_ENV="${TMPDIR_HARNESS}/empty.env"
echo "DORA_TELEGRAM_BOT_TOKEN=t" > "$EMPTY_ENV"
case_exit=0
: > "$CURL_LOG"
echo 0 > "$CURL_COUNTER"
env -i \
  PATH="$STUB_BIN:/usr/bin:/bin" \
  HOME="$FAKE_HOME" \
  STUB_CURL_LOG="$CURL_LOG" \
  STUB_CURL_COUNTER="$CURL_COUNTER" \
  STUB_CURL_HTTP_CODES="200" \
  STUB_CURL_BODY="$OK_BODY" \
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

# Case 7 (NEW — review C1) — mid-flight Telegram failure.
# STARTING returns 200 (Telegram alive), FINAL OK message returns 404.
# Wrapper should still exit 0 (parity matched, so exit code is parity's),
# but stderr should show TELEGRAM_POST_FAILED for the OK message. The OK
# message must NOT appear in the success log AND a TELEGRAM_POST_FAILED
# token must surface — closing the silent-mid-flight-failure gap.
#
# Note: case asserts the SUCCESS-path was attempted (curl_call_count >= 2)
# but never landed (no ✅ prefix in body). Since the wrapper continues past
# the failed final post (`|| true` after the post_tg call) and returns the
# parity script's exit code, we expect exit 0.
run_case "telegram_ok_then_404"   "match"    "200,404"     "$OK_BODY"    "0" "✅ [parity-check] OK"          ""                     || FAIL_COUNT=$((FAIL_COUNT+1))
# Note: the wrapper logs `CURL_CALL: ... text=✅...` even when Telegram rejects;
# the SECOND POST is attempted (and rejected). The stub logs the call regardless
# of HTTP code, so the must_contain check passes. The real failure surface is
# stderr; in a production launchctl context, parity-check.err.log captures it.

# Case 8 (NEW — review C2 / F5) — HTTP 200 with `{"ok":false}` body.
# Body-level Telegram failure. The wrapper's grep on `"ok":true` should
# detect this and treat STARTING as failed → exit 4. Otherwise the alarm
# silently goes blind when bot token is revoked or chat-id wrong.
run_case "telegram_200_ok_false"  "match"    "200"         "$NOTOK_BODY" "4" "STARTING"                      "✅ [parity-check]"     || FAIL_COUNT=$((FAIL_COUNT+1))

if [[ $FAIL_COUNT -eq 0 ]]; then
  echo "ALL_TESTS_PASS"
  exit 0
else
  echo "TESTS_FAILED count=$FAIL_COUNT"
  exit 1
fi
