#!/bin/bash
# test_nightly_batch.sh — stub-harness for scripts/nightly-batch.sh (issue #535)
#
# FixIssue ISC-1 (stub-harness dry-run) + the load-bearing safety property:
# ralph-engine is ALWAYS restarted at batch end. We stub systemctl / timeout /
# flock / curl / the job scripts and assert the restore trap fires on:
#   S1 normal completion   S2 a mid-batch job failure   S3 a job timeout
#   S4 a SIGTERM mid-batch  S5 flock-skip (engine UNTOUCHED)  S6 DRY_RUN
#
# Portable: macOS has no `timeout`/`flock` (both Linux-only) — both are stubbed,
# so this runs on the Mac dev host AND on dora. (candidate-gotcha: a missing
# Linux-only binary fails as silent-success, so we stub them explicitly.)
#
# Run:  bash scripts/test_nightly_batch.sh   (exit 0 = all pass)
set -uo pipefail

THIS_DIR="$(cd "$(dirname "$0")" && pwd)"
SRC="$THIS_DIR/nightly-batch.sh"
[[ -f "$SRC" ]] || { echo "FATAL: $SRC not found"; exit 2; }

PASS=0
FAIL=0
ok()   { echo "  ✅ $1"; PASS=$((PASS+1)); }
bad()  { echo "  ❌ $1"; FAIL=$((FAIL+1)); }

# ---------------------------------------------------------------------------
# Build an isolated sandbox: temp scripts dir (copy of the wrapper + stub jobs),
# a stub bin dir on PATH (timeout/flock/curl), and a recording systemctl.
# ---------------------------------------------------------------------------
make_sandbox() {
    T="$(mktemp -d)"
    mkdir -p "$T/scripts" "$T/engine" "$T/bin"
    cp "$SRC" "$T/scripts/nightly-batch.sh"

    REC_SYS="$T/systemctl.log"; : >"$REC_SYS"
    REC_TG="$T/telegram.log";   : >"$REC_TG"

    # --- recording systemctl ---
    cat >"$T/bin/systemctl-rec" <<EOF
#!/bin/bash
echo "\$*" >> "$REC_SYS"
exit 0
EOF
    chmod +x "$T/bin/systemctl-rec"

    # --- timeout stub: exit 124 if the command matches TIMEOUT_MATCH, else run it ---
    cat >"$T/bin/timeout" <<'EOF'
#!/bin/bash
dur="$1"; shift
if [[ -n "${TIMEOUT_MATCH:-}" && "$*" == *"$TIMEOUT_MATCH"* ]]; then exit 124; fi
exec "$@"
EOF
    chmod +x "$T/bin/timeout"

    # --- flock stub: honor FLOCK_FAIL to simulate a held lock ---
    cat >"$T/bin/flock" <<'EOF'
#!/bin/bash
[[ "${FLOCK_FAIL:-0}" == "1" ]] && exit 1
exit 0
EOF
    chmod +x "$T/bin/flock"

    # --- curl stub: record the Telegram text, echo HTTP 200 ---
    cat >"$T/bin/curl" <<EOF
#!/bin/bash
echo "\$*" >> "$REC_TG"
echo "200"
exit 0
EOF
    chmod +x "$T/bin/curl"

    # --- stub job scripts (identical behavior, keyed off the filename) ---
    for j in daily-ibkr-backfill link-roundtrip-wrapper execution-verify-wrapper \
             archetype-verify-wrapper edge-validate-wrapper; do
        cat >"$T/scripts/$j.sh" <<EOF
#!/bin/bash
echo "ran:$j" >> "$T/jobs.log"
if [[ "\${FAIL_JOB:-}" == "$j" ]]; then exit 1; fi
if [[ "\${SLEEP_JOB:-}" == "$j" ]]; then sleep 2; fi
exit 0
EOF
        chmod +x "$T/scripts/$j.sh"
    done

    # --- stub python (winner-refresh) ---
    cat >"$T/bin/py-stub" <<EOF
#!/bin/bash
echo "ran:winner-refresh" >> "$T/jobs.log"
[[ "\${FAIL_JOB:-}" == "winner-refresh" ]] && exit 1
exit 0
EOF
    chmod +x "$T/bin/py-stub"
}

run_batch() {
    # Args: extra env assignments are passed via the caller's environment.
    PATH="$T/bin:$PATH" \
    NIGHTLY_BATCH_SYSTEMCTL="$T/bin/systemctl-rec" \
    NIGHTLY_BATCH_PY="$T/bin/py-stub" \
    NIGHTLY_BATCH_LOG="$T/engine/nightly_batch.log" \
    NIGHTLY_BATCH_LOCK="$T/batch.lock" \
    TELEGRAM_BOT_TOKEN="x" TELEGRAM_CHAT_ID="y" \
    bash "$T/scripts/nightly-batch.sh"
}

# count restore (`start <engine>`) occurrences. grep -c prints "0" + exits 1 on no
# match; `|| true` swallows the exit so the substitution captures a single "0"
# (NOT the `|| echo 0` double-zero trap).
count_engine_starts() { grep -c "start ralph-engine.service" "$REC_SYS" 2>/dev/null || true; }
count_engine_stops()  { grep -c "stop ralph-engine.service"  "$REC_SYS" 2>/dev/null || true; }

echo "═══ test_nightly_batch.sh ═══"

# ---------------------------------------------------------------------------
# S1 — all jobs OK
# ---------------------------------------------------------------------------
echo "S1: all jobs OK"
make_sandbox
rc=0; ( NIGHTLY_BATCH_JOBS="link-roundtrip exec-verify winner-refresh" run_batch ) >/dev/null 2>&1 || rc=$?
[[ "$rc" == "0" ]] && ok "exit 0 on success" || bad "expected exit 0, got $rc"
grep -q "stop ralph-coordinator-schedule.timer" "$REC_SYS" && ok "paused reconciler timer" || bad "did not stop reconciler timer"
grep -q "stop ralph-engine.service" "$REC_SYS" && ok "paused engine" || bad "did not stop engine"
grep -q "start ralph-coordinator-schedule.timer" "$REC_SYS" && ok "restored reconciler timer" || bad "did not restart reconciler timer"
[[ "$(count_engine_starts)" == "1" ]] && ok "engine restored exactly once" || bad "engine restored $(count_engine_starts)x (want 1)"
# pause must precede restore (stop engine line appears before start engine line)
stop_ln=$(grep -n "stop ralph-engine.service" "$REC_SYS" | head -1 | cut -d: -f1)
start_ln=$(grep -n "start ralph-engine.service" "$REC_SYS" | head -1 | cut -d: -f1)
[[ -n "$stop_ln" && -n "$start_ln" && "$stop_ln" -lt "$start_ln" ]] && ok "pause precedes restore" || bad "pause/restore order wrong (stop@$stop_ln start@$start_ln)"
grep -q "Nightly batch STARTING" "$REC_TG" && ok "STARTING telegram fired" || bad "no STARTING telegram"
grep -q "Nightly batch COMPLETE" "$REC_TG" && ok "COMPLETE telegram fired" || bad "no COMPLETE telegram"
rm -rf "$T"

# ---------------------------------------------------------------------------
# S2 — a mid-batch job FAILS → engine still restored, exit 1, FAILED telegram
# ---------------------------------------------------------------------------
echo "S2: mid-batch job failure"
make_sandbox
rc=0; ( FAIL_JOB="execution-verify-wrapper" NIGHTLY_BATCH_JOBS="link-roundtrip exec-verify winner-refresh" run_batch ) >/dev/null 2>&1 || rc=$?
[[ "$rc" == "1" ]] && ok "exit 1 on failure" || bad "expected exit 1, got $rc"
[[ "$(count_engine_starts)" == "1" ]] && ok "engine restored despite job failure" || bad "engine restored $(count_engine_starts)x (want 1)"
grep -q "FINISHED with 1 failure" "$REC_TG" && ok "FAILED telegram fired" || bad "no FAILED telegram"
# subsequent job still ran (failure does NOT abort the batch)
grep -q "ran:winner-refresh" "$T/jobs.log" && ok "batch continued after failure" || bad "batch aborted after failure"
rm -rf "$T"

# ---------------------------------------------------------------------------
# S3 — a job TIMES OUT (rc 124) → engine restored, ⏱️ summary
# ---------------------------------------------------------------------------
echo "S3: job timeout (rc 124)"
make_sandbox
rc=0; ( TIMEOUT_MATCH="edge-validate-wrapper" NIGHTLY_BATCH_JOBS="edge-validate winner-refresh" run_batch ) >/dev/null 2>&1 || rc=$?
[[ "$rc" == "1" ]] && ok "exit 1 when a job times out" || bad "expected exit 1, got $rc"
[[ "$(count_engine_starts)" == "1" ]] && ok "engine restored after timeout" || bad "engine restored $(count_engine_starts)x (want 1)"
grep -q "TIMEOUT" "$REC_TG" && ok "TIMEOUT surfaced in telegram" || bad "timeout not surfaced"
rm -rf "$T"

# ---------------------------------------------------------------------------
# S4 — SIGTERM mid-batch → TERM trap restores engine, exit 143
# ---------------------------------------------------------------------------
echo "S4: SIGTERM mid-batch"
make_sandbox
# Background the nightly-batch process DIRECTLY (no wrapping subshell), so $! is
# the wrapper's own PID and `kill -TERM` exercises ITS trap — not a subshell's
# default-terminate (which would be a false 143 pass while the real wrapper runs
# orphaned). The TERM is deferred by bash until the foreground 2s sleep returns,
# then the TERM trap restores the engine and exits 143.
PATH="$T/bin:$PATH" \
NIGHTLY_BATCH_SYSTEMCTL="$T/bin/systemctl-rec" \
NIGHTLY_BATCH_PY="$T/bin/py-stub" \
NIGHTLY_BATCH_LOG="$T/engine/nightly_batch.log" \
NIGHTLY_BATCH_LOCK="$T/batch.lock" \
TELEGRAM_BOT_TOKEN="x" TELEGRAM_CHAT_ID="y" \
SLEEP_JOB="execution-verify-wrapper" NIGHTLY_BATCH_JOBS="exec-verify winner-refresh" \
bash "$T/scripts/nightly-batch.sh" >/dev/null 2>&1 &
bpid=$!
sleep 0.6
kill -TERM "$bpid" 2>/dev/null
wait "$bpid"; rc=$?
[[ "$rc" == "143" ]] && ok "exit 143 on SIGTERM" || bad "expected exit 143, got $rc"
[[ "$(count_engine_starts)" -ge 1 ]] && ok "engine restored on SIGTERM" || bad "engine NOT restored on SIGTERM"
[[ "$(count_engine_starts)" -le 1 ]] && ok "engine restored at most once on SIGTERM" || bad "engine restored $(count_engine_starts)x (>1)"
rm -rf "$T"

# ---------------------------------------------------------------------------
# S5 — flock held → SKIPPED, exit 0, engine state UNTOUCHED (no systemctl calls)
# ---------------------------------------------------------------------------
echo "S5: flock-skip leaves engine untouched"
make_sandbox
rc=0; ( FLOCK_FAIL=1 NIGHTLY_BATCH_JOBS="link-roundtrip" run_batch ) >/dev/null 2>&1 || rc=$?
[[ "$rc" == "0" ]] && ok "exit 0 on flock-skip" || bad "expected exit 0, got $rc"
[[ "$(count_engine_stops)" == "0" && "$(count_engine_starts)" == "0" ]] && ok "engine UNTOUCHED on flock-skip" || bad "engine touched on flock-skip (stops=$(count_engine_stops) starts=$(count_engine_starts))"
grep -q "SKIPPED" "$T/engine/nightly_batch.log" && ok "SKIPPED logged" || bad "no SKIPPED log line"
rm -rf "$T"

# ---------------------------------------------------------------------------
# S6 — DRY_RUN → no real systemctl calls, exit 0
# ---------------------------------------------------------------------------
echo "S6: DRY_RUN"
make_sandbox
rc=0; ( DRY_RUN=1 NIGHTLY_BATCH_JOBS="link-roundtrip exec-verify" run_batch ) >/dev/null 2>&1 || rc=$?
[[ "$rc" == "0" ]] && ok "exit 0 on dry-run" || bad "expected exit 0, got $rc"
[[ "$(count_engine_starts)" == "0" && "$(count_engine_stops)" == "0" ]] && ok "no real systemctl calls in dry-run" || bad "dry-run touched systemctl"
grep -q "DRY_RUN: would" "$T/engine/nightly_batch.log" && ok "dry-run logged intended actions" || bad "no dry-run log"
rm -rf "$T"

echo "═══════════════════════════════"
echo "PASS=$PASS FAIL=$FAIL"
[[ "$FAIL" == "0" ]] && { echo "ALL PASS"; exit 0; } || { echo "FAILURES PRESENT"; exit 1; }
