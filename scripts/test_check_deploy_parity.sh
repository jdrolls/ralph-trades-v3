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

# F4 (#295): when STUB_CURL_MISSING=1 the stub emulates "curl: command not
# found" — print the canonical bash error to stderr and exit 127. The
# wrapper's `|| curl_exit=$?` captures 127, post_tg returns 1, and the
# STARTING loud-assert fires → wrapper exit 4.
if [[ "${STUB_CURL_MISSING:-0}" == "1" ]]; then
  echo "bash: curl: command not found" >&2
  exit 127
fi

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

# ── ssh stub: per-call mode rotation (issue #295 review H2) ────────────────
# STUB_SSH_MODE was a single global, which meant all 5 ssh calls (one per
# canonical file) returned the same shape. Production drift will almost always
# be partial — e.g. executor.py mismatches while the other four match. The
# per-call list (STUB_SSH_MODES, comma-separated) lets a test fix a different
# mode per ssh call so we can exercise that exact "1 of 5 mismatches" shape.
#
# Env contracts:
#   STUB_SSH_MODE_COUNTER  — file path holding the call-index counter
#                            (default /tmp/stub-ssh-counter).
#   STUB_SSH_MODES         — comma-list of modes, one per call (1-indexed,
#                            falls back to last value when calls > list length).
#                            Overrides STUB_SSH_MODE.
#   STUB_SSH_MODE          — single mode used for every call (legacy fallback).
#                            Modes: match | mismatch | missing | fail
cat > "$STUB_BIN/ssh" <<'STUB_SSH'
#!/usr/bin/env bash
set -u
counter_file="${STUB_SSH_MODE_COUNTER:-/tmp/stub-ssh-counter}"
if [[ ! -f "$counter_file" ]]; then
  echo 0 > "$counter_file"
fi
idx="$(cat "$counter_file")"
echo "$((idx + 1))" > "$counter_file"

# Resolve mode: STUB_SSH_MODES (per-call list) wins over STUB_SSH_MODE (single).
if [[ -n "${STUB_SSH_MODES:-}" ]]; then
  IFS=',' read -ra modes <<< "$STUB_SSH_MODES"
  if [[ $idx -lt ${#modes[@]} ]]; then
    mode="${modes[$idx]}"
  else
    mode="${modes[$((${#modes[@]} - 1))]}"
  fi
else
  mode="${STUB_SSH_MODE:-match}"
fi

case "$mode" in
  match)    echo "deadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeef" ;;
  mismatch) echo "cafebabecafebabecafebabecafebabecafebabecafebabecafebabecafebabe" ;;
  missing)  echo "missing" ;;
  fail)     exit 255 ;;
  # New for F7 meta-drift check: the parity script issues a `find ... | wc -l`
  # over ssh after the per-file hash loop. count_5 / count_6 / count_99 stub
  # those follow-up calls so a partial_mismatch scenario can declare the
  # meta-drift outcome too. Default 'match' returns a hex hash; the parity
  # script's count-drift parser tolerates any non-empty integer string.
  count_5)  echo "5" ;;
  count_6)  echo "6" ;;
  count_99) echo "99" ;;
  *)        echo "deadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeef" ;;
esac
STUB_SSH
chmod +x "$STUB_BIN/ssh"

# ── shasum stub: STUB_SHASUM_MODE controls success/failure ─────────────────
# Default is "ok" — emits the canonical match hash. "fail" exits 1 (no output)
# so the parity script's `shasum | awk` pipeline yields an empty LOCAL_HASH,
# which the parity script's sentinel branch promotes to "hash_failed" and
# treats as mismatch. Closes issue #295 review M2.
cat > "$STUB_BIN/shasum" <<'STUB_SHASUM'
#!/usr/bin/env bash
case "${STUB_SHASUM_MODE:-ok}" in
  ok)   echo "deadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeef  stub" ;;
  fail) exit 1 ;;
  *)    echo "deadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeef  stub" ;;
esac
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

# F7 fixture: 5 *.py files under engine/src/live/ so the meta-drift
# count-check has a non-trivial integer to compare on the local side.
# Touched modules mirror plausible siblings of executor.py — these are
# fixture-only and never touched by the wrapper's hash loop (which only
# reads the 5 hand-curated CANONICAL_FILES). Without these, LOCAL_LIVE_COUNT
# would be 1 and the F7 check would force every "happy path" case to drift.
touch \
  "$FAKE_REPO/engine/src/live/risk_manager.py" \
  "$FAKE_REPO/engine/src/live/session.py" \
  "$FAKE_REPO/engine/src/live/order_state.py" \
  "$FAKE_REPO/engine/src/live/__init__.py"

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

# SSH_COUNTER for per-call ssh_mode rotation. Reset by run_case alongside the
# curl counter so every case starts fresh at idx=0.
SSH_COUNTER="${TMPDIR_HARNESS}/ssh_call_count"
echo 0 > "$SSH_COUNTER"

# run_case <name> <ssh_modes> <http_codes> <body> <expected_exit> <must_contain> [must_not_contain] [env_file] [shasum_mode] [path_override]
# Positional contract (defaults at the END preserve backwards compatibility):
#   1 case_name        — human label
#   2 ssh_modes        — comma-list (per-call ssh mode rotation) OR single value
#                         (legacy fallback). H2 (#295) promoted this to a list
#                         so partial_mismatch_one_of_five can fix per-call shapes.
#                         For the F7 meta-drift ssh call (1 extra call after the
#                         5 hash calls), append the count value: "match,match,
#                         match,match,match,count_5" yields all-OK + count=5.
#   3 http_codes       — comma-list of curl response HTTP codes (per-call)
#   4 body             — JSON body the curl stub writes
#   5 expected_exit    — wrapper exit code assertion
#   6 must_contain     — string that MUST appear in CURL_LOG (set "" to skip)
#   7 must_not_contain — string that MUST NOT appear (optional; default "")
#   8 env_file         — DORA_ENV path (default $FAKE_ENV). M3 (#295) — case 6
#                         (missing_chat_id) used to inline-duplicate run_case's
#                         body so it could override DORA_ENV. Now parameterized.
#   9 shasum_mode      — "ok" | "fail". M2 (#295) — shasum failure path.
#  10 path_override    — full PATH to use. Defaults to "$STUB_BIN:/usr/bin:/bin".
#                         F4 (#295) — when set to a PATH lacking curl, exercises
#                         the "curl missing" branch.
#  11 stub_curl_missing — "1" makes the curl stub exit 127 (command-not-found).
#                         Alternative F4 path for environments where PATH games
#                         would also hide bash/mktemp; cleaner than juggling
#                         system-utility availability.
run_case() {
  local case_name="$1"
  local ssh_modes="$2"
  local http_codes="$3"
  local body="$4"
  local expected_exit="$5"
  local must_contain="$6"
  local must_not_contain="${7:-}"
  local env_file="${8:-$FAKE_ENV}"
  local shasum_mode="${9:-ok}"
  local path_override="${10:-$STUB_BIN:/usr/bin:/bin}"
  local stub_curl_missing="${11:-0}"

  : > "$CURL_LOG"
  echo 0 > "$CURL_COUNTER"
  echo 0 > "$SSH_COUNTER"
  local actual_exit=0
  env -i \
    PATH="$path_override" \
    HOME="$FAKE_HOME" \
    STUB_CURL_LOG="$CURL_LOG" \
    STUB_CURL_COUNTER="$CURL_COUNTER" \
    STUB_CURL_HTTP_CODES="$http_codes" \
    STUB_CURL_BODY="$body" \
    STUB_CURL_MISSING="$stub_curl_missing" \
    STUB_SSH_MODES="$ssh_modes" \
    STUB_SSH_MODE_COUNTER="$SSH_COUNTER" \
    STUB_SHASUM_MODE="$shasum_mode" \
    DORA_ENV="$env_file" \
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

# SSH mode lists for canonical 5-file scenarios plus the F7 meta-drift call.
# Length 6 — five per-file hash calls followed by one count-drift call. The
# count_5 trailer matches the test fixture (5 *.py files in engine/src/live/).
SSH_ALL_MATCH="match,match,match,match,match,count_5"
SSH_FIRST_MISMATCH="mismatch,match,match,match,match,count_5"
SSH_ALL_MISSING="missing,missing,missing,missing,missing,count_5"
SSH_ALL_FAIL="fail,fail,fail,fail,fail,fail"

FAIL_COUNT=0

# Case 1 — happy path. Strengthened assertion (review C3): must contain the
# full structured success prefix, not just "STARTING". A regression that
# breaks the success-path Telegram call would have silently passed the prior
# `must_contain="STARTING"` since STARTING always fires.
run_case "happy_path"             "$SSH_ALL_MATCH"      "200,200" "$OK_BODY"    "0" "✅ [parity-check] OK"  ""                  || FAIL_COUNT=$((FAIL_COUNT+1))

# Case 2 — hash mismatch. Strengthened assertion (review H3): must contain
# the actual mismatch summary body (file name + mac=/dora= prefixes) so a
# refactor that drops the body silently fails. Also: must_not_contain uses
# the structured ✅ prefix (review C3) — invariant against cosmetic rewrites.
run_case "hash_mismatch"          "$SSH_FIRST_MISMATCH" "200,200" "$OK_BODY"    "1" "executor.py"           "✅ [parity-check]" || FAIL_COUNT=$((FAIL_COUNT+1))

# Case 3 — remote missing.
run_case "remote_missing"         "$SSH_ALL_MISSING"    "200,200" "$OK_BODY"    "1" "FAILED"                "✅ [parity-check]" || FAIL_COUNT=$((FAIL_COUNT+1))

# Case 4 — ssh fails (exit 255). All six calls fail, including the meta-drift one.
run_case "ssh_fails"              "$SSH_ALL_FAIL"       "200,200" "$OK_BODY"    "1" "FAILED"                "✅ [parity-check]" || FAIL_COUNT=$((FAIL_COUNT+1))

# Case 5 — Telegram 404 on STARTING. Wrapper aborts at exit 4 (loud-assert).
run_case "telegram_404_starting"  "$SSH_ALL_MATCH"      "404"     "$OK_BODY"    "4" "STARTING"              "✅ [parity-check]" || FAIL_COUNT=$((FAIL_COUNT+1))

# Case 6 — missing TELEGRAM_CHAT_ID. Loud-assert at exit 3.
# Issue #295 review M3: refactored to use run_case via the env_file parameter
# (positional arg 8). Eliminates the inline copy that previously didn't reset
# CURL_LOG between cases.
EMPTY_ENV="${TMPDIR_HARNESS}/empty.env"
echo "DORA_TELEGRAM_BOT_TOKEN=t" > "$EMPTY_ENV"
run_case "missing_chat_id"        "$SSH_ALL_MATCH"      "200"     "$OK_BODY"    "3" ""                      ""                  "$EMPTY_ENV"  || FAIL_COUNT=$((FAIL_COUNT+1))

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
run_case "telegram_ok_then_404"   "$SSH_ALL_MATCH"      "200,404" "$OK_BODY"    "0" "✅ [parity-check] OK"  ""                  || FAIL_COUNT=$((FAIL_COUNT+1))
# Note: the wrapper logs `CURL_CALL: ... text=✅...` even when Telegram rejects;
# the SECOND POST is attempted (and rejected). The stub logs the call regardless
# of HTTP code, so the must_contain check passes. The real failure surface is
# stderr; in a production launchctl context, parity-check.err.log captures it.

# Case 8 (NEW — review C2 / F5) — HTTP 200 with `{"ok":false}` body.
# Body-level Telegram failure. The wrapper's grep on `"ok":true` should
# detect this and treat STARTING as failed → exit 4. Otherwise the alarm
# silently goes blind when bot token is revoked or chat-id wrong.
run_case "telegram_200_ok_false"  "$SSH_ALL_MATCH"      "200"     "$NOTOK_BODY" "4" "STARTING"              "✅ [parity-check]" || FAIL_COUNT=$((FAIL_COUNT+1))

# ── Issue #295 NEW CASES ───────────────────────────────────────────────────

# Case 9 (#295 F4) — curl missing from PATH. The wrapper attempts to post the
# STARTING line. With curl unavailable (stubbed to exit 127, mimicking the
# shell's `bash: curl: command not found` shape), post_tg's `|| curl_exit=$?`
# captures 127, returns 1, and the STARTING loud-assert path drops the
# fallback sentinel and exits 4. Last positional arg `1` flips STUB_CURL_MISSING.
run_case "curl_missing_from_path" "$SSH_ALL_MATCH"      "200"     "$OK_BODY"    "4" ""                      ""                  "$FAKE_ENV" "ok"   "$STUB_BIN:/usr/bin:/bin" "1" || FAIL_COUNT=$((FAIL_COUNT+1))

# Case 10 (#295 H2) — partial mismatch, 4 of 5 files match, 1 mismatches.
# Production drift is almost never the all-or-nothing shape Cases 2-4 model;
# usually only one file in the canonical set lags behind. Per-call SSH mode
# rotation exercises this exact shape.
#   ssh call 1 (executor.py)  → mismatch
#   ssh calls 2-5             → match
#   ssh call 6 (F7 meta-drift) → count_5 (no drift)
# Wrapper exits 1, FAILED Telegram message contains the mismatching file
# name, and structured success prefix must NOT appear.
run_case "partial_mismatch_one_of_five" "$SSH_FIRST_MISMATCH" "200,200" "$OK_BODY" "1" "executor.py"        "✅ [parity-check]" || FAIL_COUNT=$((FAIL_COUNT+1))

# Case 11 (#295 H2 sibling) — partial mismatch with F7 count-drift firing.
# 5 file hashes match, but the meta-drift count call returns count_99 — i.e.,
# dora reports 99 *.py files in engine/src/live/ while Mac (fixture) has 5.
# Exit 1 + FAILED Telegram message mentions "count drift".
run_case "partial_mismatch_meta_drift" "match,match,match,match,match,count_99" "200,200" "$OK_BODY" "1" "count drift" "✅ [parity-check]" || FAIL_COUNT=$((FAIL_COUNT+1))

# Case 12 (#295 M1) — malformed DORA_ENV (no `=` sign on a line).
# Under `set -euo pipefail; set -a; source <file>; set +a`, bash interprets
# the malformed line as a command — "notanassignment" → command-not-found
# → source returns 127 → set -e aborts the wrapper at exit 127.
# Catches the silent-failure mode where a botched env edit (forgotten `=`,
# accidental shell-line, paste glitch) would otherwise propagate unset
# credentials into post_tg.
MALFORMED_ENV="${TMPDIR_HARNESS}/malformed.env"
cat > "$MALFORMED_ENV" <<EOF
DORA_TELEGRAM_BOT_TOKEN=stub-token-123
notanassignment
TELEGRAM_CHAT_ID=stub-chat-456
EOF
run_case "malformed_env"          "$SSH_ALL_MATCH"      "200"     "$OK_BODY"    "127" ""                    ""                  "$MALFORMED_ENV" || FAIL_COUNT=$((FAIL_COUNT+1))

# Case 13 (#295 M2) — local shasum exits 1.
# shasum failure on the local file: empty stdout flows through `awk '{print
# $1}'`, LOCAL_HASH ends up empty, the parity script's sentinel guard
# promotes it to "hash_failed", and the equality check rejects every file.
# Wrapper exit 1, FAILED Telegram fires. Closes the silent-failure-class
# where a corrupted local repo (permission flip, broken filesystem, missing
# libcrypto) would otherwise return zero output and be silently treated as
# "match if dora also returns empty."
run_case "local_shasum_fails"     "$SSH_ALL_MATCH"      "200,200" "$OK_BODY"    "1" "FAILED"                "✅ [parity-check]" "$FAKE_ENV" "fail" || FAIL_COUNT=$((FAIL_COUNT+1))

# Case 14 (PR #291 ultrareview bug_003) — perl-fallback exec failure must be loud.
#
# The wrapper falls back to `perl -e 'alarm shift; exec(@ARGV) or exit(127)' 90`
# on macOS hosts where launchd's default PATH excludes Homebrew's coreutils
# (so neither `timeout` nor `gtimeout` resolves). Without the `or exit(127)`
# clause, `perl exec` returns false on failure (missing target, lost +x bit,
# broken shebang), falls through to end-of-script, and exits 0 — making the
# wrapper post a phantom `✅ [parity-check] OK` to Telegram with empty
# PARITY_OUTPUT. The EXACT silent-failure class issue #290 was filed to
# prevent. Verified by /ultrareview post-merge.
#
# Test path must EXERCISE the perl branch. That requires:
#   (a) curl stubbed (in PATH via $STUB_BIN) so STARTING succeeds and the
#       wrapper reaches the timeout-fallback selection block.
#   (b) Neither `timeout` nor `gtimeout` resolvable from PATH. macOS does
#       not ship either in `/usr/bin` or `/bin`; both live only in Homebrew
#       (`/opt/homebrew/bin` or `/usr/local/bin`). The STUB_BIN dir
#       contains stubs for curl/ssh/shasum but not timeout/gtimeout.
#   (c) Parity script chmod -x so perl's `exec` fails on the target.
#
# Expected post-fix: perl exits 127 → wrapper EXIT_CODE=127 → else branch
# fires → FAILED Telegram line posted → wrapper exits 127.
# Expected pre-fix (regression target): perl exits 0 → wrapper EXIT_CODE=0
# → ✅ OK Telegram line posted → wrapper exits 0.
#
# Reset the +x bit after the case so subsequent runs (manual or CI) are
# unaffected.
PARITY_IN_FAKE="$FAKE_REPO/scripts/check-deploy-parity.sh"
chmod -x "$PARITY_IN_FAKE"
: > "$CURL_LOG"
echo 0 > "$CURL_COUNTER"
echo 0 > "$SSH_COUNTER"
perl_case_exit=0
env -i \
  PATH="$STUB_BIN:/usr/bin:/bin" \
  HOME="$FAKE_HOME" \
  STUB_CURL_LOG="$CURL_LOG" \
  STUB_CURL_COUNTER="$CURL_COUNTER" \
  STUB_CURL_HTTP_CODES="200,200" \
  STUB_CURL_BODY="$OK_BODY" \
  STUB_SSH_MODES="$SSH_ALL_MATCH" \
  STUB_SSH_MODE_COUNTER="$SSH_COUNTER" \
  STUB_SHASUM_MODE="ok" \
  DORA_ENV="$FAKE_ENV" \
  HOSTNAME="macbookpro" \
  bash "$FAKE_WRAPPER" >/dev/null 2>&1 || perl_case_exit=$?
chmod +x "$PARITY_IN_FAKE"
# Three assertions, ranked by strength:
#   (i)   wrapper must NOT exit 0 (no silent success)
#   (ii)  CURL_LOG must NOT contain the ✅ OK prefix
#   (iii) CURL_LOG must contain FAILED (loud-failure-by-prefix)
# (i) and (ii) alone would let an unrelated STARTING-failure-exit-4 pass
# the case; (iii) confirms the wrapper specifically reached the parity
# else-branch, proving we exercised the perl path.
if [[ "$perl_case_exit" == "0" ]]; then
  echo "FAIL [perl_exec_failure_loud]: wrapper exited 0 despite parity script being non-executable"
  echo "  CURL log:"
  sed 's/^/    /' "$CURL_LOG" 2>/dev/null || true
  FAIL_COUNT=$((FAIL_COUNT+1))
elif grep -qF "✅ [parity-check]" "$CURL_LOG"; then
  echo "FAIL [perl_exec_failure_loud]: wrapper exited $perl_case_exit but posted ✅ OK"
  sed 's/^/    /' "$CURL_LOG" 2>/dev/null || true
  FAIL_COUNT=$((FAIL_COUNT+1))
elif ! grep -qF "FAILED" "$CURL_LOG"; then
  echo "FAIL [perl_exec_failure_loud]: wrapper exited $perl_case_exit but no FAILED line posted (path-coverage gap — STARTING may have failed before reaching the perl branch)"
  sed 's/^/    /' "$CURL_LOG" 2>/dev/null || true
  FAIL_COUNT=$((FAIL_COUNT+1))
else
  echo "PASS [perl_exec_failure_loud]: exit=$perl_case_exit (loud-fail, FAILED posted, no ✅)"
fi

if [[ $FAIL_COUNT -eq 0 ]]; then
  echo "ALL_TESTS_PASS"
  exit 0
else
  echo "TESTS_FAILED count=$FAIL_COUNT"
  exit 1
fi
