#!/usr/bin/env bash
# =============================================================================
# test_check_deploy_parity_script.sh
#
# DIRECT unit tests for `scripts/check-deploy-parity.sh`. Sibling of
# `test_check_deploy_parity.sh` which only exercises the cron wrapper
# (`check-deploy-parity-cron.sh`). Closes issue #297 (the F8 follow-up
# carved out of #295 because the original /FixIssue agent token-capped at
# 170k before reaching this item).
#
# WHY a separate file: the wrapper short-circuits at exit codes 3 (missing
# creds) and 4 (STARTING Telegram post failed) BEFORE it ever invokes the
# parity script. A regression in the parity script's sentinel guards —
# specifically the per-file branch at lines ~110-126 and the F7 count-drift
# branch at lines ~165-175 of `check-deploy-parity.sh` — would land green
# under the wrapper-only test harness whenever the wrapper exited on an
# earlier code, because the parity script never ran. This file invokes the
# parity script DIRECTLY with stubbed ssh/shasum/find so each sentinel
# branch is exercised in isolation.
#
# Scope:
#   - Stubs: ssh, shasum (PATH override, per-call counter — same pattern as
#     the wrapper harness)
#   - Asserts: exit code + key substrings in the parity script's stdout
#     (NOT the Telegram CURL_LOG — there is no Telegram here)
#
# Run: bash scripts/test_check_deploy_parity_script.sh
# Pass condition: prints "ALL_TESTS_PASS" with exit 0.
# =============================================================================

set -euo pipefail   # matches wrapper-harness convention; `|| FAIL_COUNT=...`
                    # at each captured call site neutralizes `-e`.

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PARITY="${REPO_ROOT}/scripts/check-deploy-parity.sh"

if [[ ! -f "$PARITY" ]]; then
  echo "FAIL: parity script missing at $PARITY" >&2
  exit 1
fi

TMPDIR_HARNESS="$(mktemp -d -t parity-script-harness-XXXXXX)"
trap 'rm -rf "$TMPDIR_HARNESS"' EXIT

STUB_BIN="${TMPDIR_HARNESS}/bin"
mkdir -p "$STUB_BIN"

# ── ssh stub: per-call mode rotation ───────────────────────────────────────
# The direct parity script makes EXACTLY 6 ssh calls per run:
#   calls 1..5 — one per CANONICAL_FILES entry (executor.py, main.py,
#                coordinator.py, refresh_bench.ts, RalphFillsExporter.cs).
#                Each returns either a hex hash, the literal string
#                "missing", or exits non-zero (which the parity script's
#                `|| true` + sentinel-empty-string check promotes to
#                "ssh_failed").
#   call 6     — the F7 count-drift probe. Returns an integer count, the
#                literal string "missing", or exits non-zero.
#
# STUB_SSH_MODES is a comma-list — one mode per call. Modes match the
# wrapper-harness stub so a future refactor can share the stub if the two
# diverge meaningfully (no urgent reason today).
#
# Env contracts:
#   STUB_SSH_MODE_COUNTER  — file path holding the call-index counter
#   STUB_SSH_MODES         — comma-list of modes (per-call; falls back to
#                            last value when calls > list length)
cat > "$STUB_BIN/ssh" <<'STUB_SSH'
#!/usr/bin/env bash
set -u
counter_file="${STUB_SSH_MODE_COUNTER:-/tmp/stub-ssh-script-counter}"
if [[ ! -f "$counter_file" ]]; then
  echo 0 > "$counter_file"
fi
idx="$(cat "$counter_file")"
echo "$((idx + 1))" > "$counter_file"

if [[ -n "${STUB_SSH_MODES:-}" ]]; then
  IFS=',' read -ra modes <<< "$STUB_SSH_MODES"
  if [[ $idx -lt ${#modes[@]} ]]; then
    mode="${modes[$idx]}"
  else
    mode="${modes[$((${#modes[@]} - 1))]}"
  fi
else
  mode="match"
fi

case "$mode" in
  match)    echo "deadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeef" ;;
  mismatch) echo "cafebabecafebabecafebabecafebabecafebabecafebabecafebabecafebabe" ;;
  missing)  echo "missing" ;;
  fail)     exit 255 ;;
  count_5)  echo "5" ;;
  count_6)  echo "6" ;;
  count_99) echo "99" ;;
  *)        echo "deadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeef" ;;
esac
STUB_SSH
chmod +x "$STUB_BIN/ssh"

# ── shasum stub: STUB_SHASUM_MODE controls success/failure ─────────────────
# Default "ok" → emits canonical match hash. "fail" → exit 1 (no output)
# so the parity script's `shasum | awk` pipeline yields an empty LOCAL_HASH,
# the sentinel branch promotes it to "hash_failed", and the equality check
# rejects every file. Exercises the hash_failed sentinel guard at parity
# script line ~97.
cat > "$STUB_BIN/shasum" <<'STUB_SHASUM'
#!/usr/bin/env bash
case "${STUB_SHASUM_MODE:-ok}" in
  ok)   echo "deadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeef  stub" ;;
  fail) exit 1 ;;
  *)    echo "deadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeef  stub" ;;
esac
STUB_SHASUM
chmod +x "$STUB_BIN/shasum"

# ── Fake repo in sandboxed HOME ────────────────────────────────────────────
# Parity script resolves REPO_LOCAL as "${HOME}/live/ralph-trades-v3".
# Touch all 5 CANONICAL_FILES so the parity script's `[[ -f ... ]]` branch
# enters the shasum call (otherwise LOCAL_HASH stays "missing" and the
# hash_failed path can't be exercised distinctly from the missing path).
FAKE_HOME="${TMPDIR_HARNESS}"
FAKE_REPO="${FAKE_HOME}/live/ralph-trades-v3"
mkdir -p "$FAKE_REPO/engine/src/live" "$FAKE_REPO/engine/src" "$FAKE_REPO/scripts" "$FAKE_REPO/services/nt-webhook"
touch \
  "$FAKE_REPO/engine/src/live/executor.py" \
  "$FAKE_REPO/engine/src/main.py" \
  "$FAKE_REPO/engine/src/coordinator.py" \
  "$FAKE_REPO/scripts/refresh_bench.ts" \
  "$FAKE_REPO/services/nt-webhook/RalphFillsExporter.cs"

# F7 fixture: 5 *.py files under engine/src/live/ so LOCAL_LIVE_COUNT=5.
# Without these, the count-drift check would see Mac=1 (just executor.py)
# vs whatever ssh returns, forcing every "happy path" case to drift.
touch \
  "$FAKE_REPO/engine/src/live/risk_manager.py" \
  "$FAKE_REPO/engine/src/live/session.py" \
  "$FAKE_REPO/engine/src/live/order_state.py" \
  "$FAKE_REPO/engine/src/live/__init__.py"

# Copy the parity script into the fake repo. SCRIPT_DIR is not used by the
# parity script itself (only the wrapper uses it), but keeping the copy
# colocated mirrors the wrapper-harness pattern.
cp "$PARITY" "$FAKE_REPO/scripts/check-deploy-parity.sh"
chmod +x "$FAKE_REPO/scripts/check-deploy-parity.sh"

FAKE_PARITY="$FAKE_REPO/scripts/check-deploy-parity.sh"

SSH_COUNTER="${TMPDIR_HARNESS}/ssh_call_count"
echo 0 > "$SSH_COUNTER"

OUTPUT_LOG="${TMPDIR_HARNESS}/parity_output.log"

# run_case <name> <ssh_modes> <expected_exit> <must_contain> [must_not_contain] [shasum_mode]
# Positional contract:
#   1 case_name        — human label
#   2 ssh_modes        — comma-list of 6 modes (5 per-file + 1 count probe)
#   3 expected_exit    — direct parity-script exit code (0 = full parity,
#                        1 = any mismatch, 2 = guard rail (dora self-run,
#                        missing local repo))
#   4 must_contain     — string that MUST appear in parity-script stdout
#                        (set "" to skip)
#   5 must_not_contain — string that MUST NOT appear (optional; default "")
#   6 shasum_mode      — "ok" | "fail" (default "ok")
run_case() {
  local case_name="$1"
  local ssh_modes="$2"
  local expected_exit="$3"
  local must_contain="$4"
  local must_not_contain="${5:-}"
  local shasum_mode="${6:-ok}"

  : > "$OUTPUT_LOG"
  echo 0 > "$SSH_COUNTER"
  local actual_exit=0
  env -i \
    PATH="$STUB_BIN:/usr/bin:/bin" \
    HOME="$FAKE_HOME" \
    STUB_SSH_MODES="$ssh_modes" \
    STUB_SSH_MODE_COUNTER="$SSH_COUNTER" \
    STUB_SHASUM_MODE="$shasum_mode" \
    HOSTNAME="macbookpro" \
    bash "$FAKE_PARITY" > "$OUTPUT_LOG" 2>&1 || actual_exit=$?

  if [[ "$actual_exit" != "$expected_exit" ]]; then
    echo "FAIL [$case_name]: expected exit=$expected_exit, got $actual_exit"
    echo "  Parity output:"
    sed 's/^/    /' "$OUTPUT_LOG" 2>/dev/null || echo "    (empty)"
    return 1
  fi

  if [[ -n "$must_contain" ]] && ! grep -qF -- "$must_contain" "$OUTPUT_LOG"; then
    echo "FAIL [$case_name]: parity output missing '$must_contain'"
    sed 's/^/    /' "$OUTPUT_LOG" 2>/dev/null || true
    return 1
  fi

  if [[ -n "$must_not_contain" ]] && grep -qF -- "$must_not_contain" "$OUTPUT_LOG"; then
    echo "FAIL [$case_name]: parity output contains forbidden '$must_not_contain'"
    sed 's/^/    /' "$OUTPUT_LOG" 2>/dev/null || true
    return 1
  fi

  echo "PASS [$case_name]: exit=$actual_exit"
  return 0
}

# SSH mode lists. Length 6 — five per-file hash calls followed by one count
# probe. The count_5 trailer matches the local fixture (5 *.py files in
# engine/src/live/) for happy-path equality.
SSH_ALL_MATCH="match,match,match,match,match,count_5"
SSH_ALL_MISSING="missing,missing,missing,missing,missing,count_5"
SSH_ALL_FAIL="fail,fail,fail,fail,fail,fail"
SSH_MATCH_BUT_COUNT_DRIFT="match,match,match,match,match,count_99"

FAIL_COUNT=0

# Case 0 (sanity) — happy path.
# Confirms the harness itself is correctly wired: all 5 hashes match,
# count probe returns 5 (matches fixture), parity script exits 0 and
# emits ALL_PARITY_OK. If this case fails the four sentinel-guard cases
# below cannot be trusted (any of them might be falsely "passing" because
# the stub setup is broken, not because the guard works).
run_case "happy_path"            "$SSH_ALL_MATCH"            "0" "ALL_PARITY_OK" "PARITY_FAILED" || FAIL_COUNT=$((FAIL_COUNT+1))

# Case 1 (#297 acceptance) — `missing` sentinel.
# ssh stub returns literal string "missing" for every per-file call.
# Parity script's per-file branch sets DORA_HASH="missing", the sentinel
# guard at line ~115 (`!= "missing"`) rejects equality even when LOCAL
# also lands on a sentinel, so MISMATCH rows are emitted and exit=1.
# Catches the silent-failure mode where a future refactor accidentally
# drops the sentinel-string check from the equality test, letting
# `LOCAL_HASH=missing == DORA_HASH=missing` silently pass as "OK".
# Count probe is count_5 (no drift) so this case isolates the missing
# sentinel from the count-drift sentinel.
run_case "ssh_missing_sentinel"  "$SSH_ALL_MISSING"          "1" "PARITY_FAILED" "ALL_PARITY_OK" || FAIL_COUNT=$((FAIL_COUNT+1))

# Case 2 (#297 acceptance) — local shasum failure (hash_failed surface).
# Local shasum stub exits 1 (no stdout). Two facts about the parity script:
#   (a) Line 97 promotes empty LOCAL_HASH to "hash_failed" — defensive sentinel
#   (b) But the script runs under `set -euo pipefail`, so `shasum | awk` itself
#       returns non-zero (pipefail) and `set -e` kills the script BEFORE the
#       promotion on line 97 can run. The script exits 1 silently.
# Either way the safety invariant we care about holds: a local-shasum-failure
# MUST NOT silently produce ALL_PARITY_OK. That's what we assert here — exit 1
# AND no "ALL_PARITY_OK" string. We don't assert PARITY_FAILED because the
# `set -e` path kills the script before the summary block runs; asserting it
# would couple this test to internal control-flow that the parity script may
# later harden (gotcha #81 pattern: `cmd || EXIT_CODE=$?` would let the
# promotion fire and emit PARITY_FAILED — that's a desirable future change,
# and this test stays green either way). The forbidden-string assertion is
# the silent-failure guard.
run_case "local_hash_failed_sentinel" "$SSH_ALL_MATCH"       "1" "" "ALL_PARITY_OK" "fail" || FAIL_COUNT=$((FAIL_COUNT+1))

# Case 3 (#297 acceptance) — `ssh_failed` sentinel.
# ssh stub exits 255 for every call. Parity script's `ssh ... || true`
# neutralizes set -e, the empty-string check at line ~108 promotes
# DORA_HASH to "ssh_failed", and the sentinel guard rejects equality.
# MISMATCH rows fire, exit=1. The count probe also fails (call 6),
# producing the F7 ssh_failed branch as well — this case exercises BOTH
# sentinel-guard arms on one ssh-outage shape.
run_case "ssh_failed_sentinel"   "$SSH_ALL_FAIL"             "1" "PARITY_FAILED" "ALL_PARITY_OK" || FAIL_COUNT=$((FAIL_COUNT+1))

# Case 4 (#297 acceptance) — F7 count-drift sentinel.
# All 5 hash calls return matching hashes. The 6th call (count probe)
# returns "99", but the local fixture has 5 *.py files in
# engine/src/live/. The F7 block at line ~165-175 fires COUNT_DRIFT,
# appends to MISMATCH_LIST, and forces exit=1. Output must contain
# "COUNT_DRIFT:" (the parity script's structured marker for this branch).
# Without the F7 guard, this drift would land green even though it's the
# exact meta-divergence class that originally bit issue #290.
run_case "count_drift_sentinel"  "$SSH_MATCH_BUT_COUNT_DRIFT" "1" "COUNT_DRIFT" "ALL_PARITY_OK" || FAIL_COUNT=$((FAIL_COUNT+1))

if [[ $FAIL_COUNT -eq 0 ]]; then
  echo "ALL_TESTS_PASS"
  exit 0
else
  echo "TESTS_FAILED count=$FAIL_COUNT"
  exit 1
fi
