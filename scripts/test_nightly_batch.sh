#!/bin/bash
# test_nightly_batch.sh — stub-harness for scripts/nightly-batch.sh (issue #535)
#
# FixIssue ISC-1 (stub-harness dry-run) + the load-bearing safety property:
# ralph-engine is ALWAYS restarted at batch end, and the restore is VERIFIED.
# We stub systemctl (STATEFUL — models engine up/down) / timeout / flock / curl /
# the job scripts and assert across:
#   S1 normal completion        S2 mid-batch job failure     S3 job timeout
#   S4 SIGTERM mid-batch         S5 flock-skip (engine UNTOUCHED)
#   S6 DRY_RUN                   S7 restore FAILS → loud CRITICAL alarm
#   S8 window-guard skip (no-op) S9 systemd user-bus unreachable → fail-fast abort
#   S10 pause can't stop engine → contention WARN (no silent run-against-live)
#   S11 engine unit not loaded    S12 discovery/audit split-box default contract
#   S13-S19 explicit legacy audit override / verdict compatibility cases
#   S20 edge-validate timeout = PARTIAL not failure (#535)  S21 non-124 from a
#   partial-OK job is STILL a failure  S22 #548 orphaned grandchild reaped on timeout
#
# Portable: macOS has no `timeout`/`flock` (Linux-only) — both stubbed, so this
# runs on the Mac dev host AND on dora.
#
# Run:  bash scripts/test_nightly_batch.sh   (exit 0 = all pass)
set -uo pipefail
# Issue #2104: notify.sh defaults to RALPH_TELEGRAM_MODE=off (no Telegram send);
# this harness asserts on Telegram sends, so it runs in `all` mode.
export RALPH_TELEGRAM_MODE=all

THIS_DIR="$(cd "$(dirname "$0")" && pwd)"
SRC="$THIS_DIR/nightly-batch.sh"
WRAPPER_SRC="$THIS_DIR/post-market-audit-wrapper.sh"
[[ -f "$SRC" ]] || { echo "FATAL: $SRC not found"; exit 2; }
[[ -f "$WRAPPER_SRC" ]] || { echo "FATAL: $WRAPPER_SRC not found"; exit 2; }

PASS=0
FAIL=0
ok()   { echo "  ✅ $1"; PASS=$((PASS+1)); }
bad()  { echo "  ❌ $1"; FAIL=$((FAIL+1)); }

# ---------------------------------------------------------------------------
make_sandbox() {
    T="$(mktemp -d)"
    mkdir -p "$T/scripts" "$T/engine" "$T/bin"
    cp "$SRC" "$T/scripts/nightly-batch.sh"
    cp "$THIS_DIR/notify.sh" "$THIS_DIR/notify.endpoint" "$T/scripts/"
    chmod +x "$T/scripts/notify.sh"
    cp "$WRAPPER_SRC" "$T/scripts/post-market-audit-wrapper.sh"
    chmod +x "$T/scripts/post-market-audit-wrapper.sh"

    # The real wrapper writes verdicts under $HOME/live/ralph-trades-v3/engine,
    # while nightly-batch reads $REPO_DIR/engine. Symlink them in the sandbox so
    # the wrapper's real output path is exactly the file the batch surfaces.
    mkdir -p "$T/live/ralph-trades-v3/logs"
    ln -s "$T/engine" "$T/live/ralph-trades-v3/engine"

    REC_SYS="$T/systemctl.log"; : >"$REC_SYS"
    REC_TG="$T/telegram.log";   : >"$REC_TG"
    echo "active" >"$T/engine.state"   # engine starts up (normal pre-batch state)

    # --- STATEFUL recording systemctl stub ---
    # Models ralph-engine.service up/down so is-active reflects stop/start, and
    # honors fault-injection env flags (STUB_NO_USER_BUS / STUB_ENGINE_START_FAILS
    # / STUB_ENGINE_STOP_FAILS).
    cat >"$T/bin/systemctl-rec" <<EOF
#!/bin/bash
echo "\$*" >> "$REC_SYS"
STATE_F="$T/engine.state"
cmd="\${1:-}"; unit="\${2:-}"
case "\$cmd" in
  show)
    # mimics dora systemd 255: show is exit-0 even for a not-found unit, so the
    # guard is the LoadState VALUE. No-bus exits 1 (empty); not-loaded prints not-found.
    [[ "\${STUB_NO_USER_BUS:-0}" == "1" ]] && exit 1
    [[ "\${STUB_ENGINE_NOT_LOADED:-0}" == "1" ]] && { echo "not-found"; exit 0; }
    echo "loaded"; exit 0 ;;
  is-active)
    if [[ "\$unit" == "ralph-engine.service" ]]; then cat "\$STATE_F" 2>/dev/null || echo active; fi
    exit 0 ;;
  start)
    if [[ "\$unit" == "ralph-engine.service" ]]; then
      [[ "\${STUB_ENGINE_START_FAILS:-0}" == "1" ]] && exit 1
      echo active > "\$STATE_F"
    fi
    exit 0 ;;
  stop)
    if [[ "\$unit" == "ralph-engine.service" ]]; then
      [[ "\${STUB_ENGINE_STOP_FAILS:-0}" == "1" ]] && exit 1
      echo inactive > "\$STATE_F"
    fi
    exit 0 ;;
  *) exit 0 ;;
esac
EOF
    chmod +x "$T/bin/systemctl-rec"

    cat >"$T/bin/timeout" <<'EOF'
#!/bin/bash
# Skip getopt-style options (e.g. --kill-after=N, --signal=TERM) THEN the duration,
# so this matches both `timeout 3600 cmd` and `timeout --kill-after=30 3600 cmd` (#548).
while [[ "$1" == -* ]]; do shift; done
dur="$1"; shift
if [[ -n "${TIMEOUT_MATCH:-}" && "$*" == *"$TIMEOUT_MATCH"* ]]; then
  # #573: model the scorer banking progress (or not) into its sentinel BEFORE the
  # kill — real edge_validate.py writes EDGE_VALIDATE_PROGRESS_FILE incrementally and
  # the file survives the SIGKILL. nightly-batch exports that path for a partial-OK
  # job that has one, so the stub sees it here. STUB_PROGRESS sets the banked count
  # (default 50 = healthy drain → legacy timeout tests stay PARTIAL); STUB_PROGRESS_RM=1
  # models a sentinel that was never written / vanished (→ wedged, fail-safe escalate).
  if [[ -n "${EDGE_VALIDATE_PROGRESS_FILE:-}" ]]; then
    if [[ "${STUB_PROGRESS_RM:-0}" == "1" ]]; then
      rm -f "$EDGE_VALIDATE_PROGRESS_FILE"
    else
      echo "${STUB_PROGRESS:-50}" > "$EDGE_VALIDATE_PROGRESS_FILE"
    fi
  fi
  exit 124
fi
exec "$@"
EOF
    chmod +x "$T/bin/timeout"

    # Portable `setsid` for the harness — macOS lacks util-linux setsid (Linux-only,
    # same class as timeout/flock). Genuinely create a new session/group via Python's
    # os.setsid() then exec, so kill_job_group's `kill -- -PID` targets the job group
    # exactly as real setsid does on dora. Only the harness uses this stub; prod uses
    # the real setsid on PATH.
    cat >"$T/bin/setsid" <<'EOF'
#!/bin/bash
exec python3 -c 'import os,sys; os.setsid(); os.execvp(sys.argv[1], sys.argv[1:])' "$@"
EOF
    chmod +x "$T/bin/setsid"

    cat >"$T/bin/flock" <<'EOF'
#!/bin/bash
[[ "${FLOCK_FAIL:-0}" == "1" ]] && exit 1
exit 0
EOF
    chmod +x "$T/bin/flock"

    cat >"$T/bin/curl" <<EOF
#!/bin/bash
echo "\$*" >> "$REC_TG"
echo "200"
exit 0
EOF
    chmod +x "$T/bin/curl"

    # NB: l3-monitor-wrapper is in the discovery JOBS_DEFAULT (#725). Keep every
    # current default job stubbed so S12 proves the split-box default batch itself,
    # without accidentally depending on the separately scheduled ralph-live audit.
    for j in daily-ibkr-backfill link-roundtrip-wrapper execution-verify-wrapper \
             l3-monitor-wrapper archetype-verify-wrapper edge-validate-wrapper \
             session-grid-score-wrapper; do
        cat >"$T/scripts/$j.sh" <<EOF
#!/bin/bash
echo "ran:$j" >> "$T/jobs.log"
# #759 S35: model the engine creeping back up DURING a job (a manual start / health-check
# restart / reboot catch-up). The NEXT job's reassert_engine_paused must detect it and
# re-pause before running. The stateful systemctl stub reads engine.state for is-active.
if [[ "\${CREEP_JOB:-}" == "$j" ]]; then echo active > "$T/engine.state"; fi
if [[ "\${FAIL_JOB:-}" == "$j" ]]; then exit 1; fi
# S22/S23 (#548): spawn a long-lived grandchild then exit, simulating the wrapper
# dying (timeout/crash) while its scorer python keeps running. The grandchild
# inherits the job's setsid process group, so kill_job_group must reap it.
# ORPHAN_IGNORES_TERM=1 → a SIGTERM-ignoring grandchild (python SIG_IGN, no killable
# sleep child), so only the kill -KILL escalation branch can reap it (S23).
if [[ "\${ORPHAN_JOB:-}" == "$j" ]]; then
  if [[ "\${ORPHAN_IGNORES_TERM:-0}" == "1" ]]; then
    python3 -c 'import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(300)' &
  else
    sleep 300 &
  fi
  echo \$! > "\${ORPHAN_PIDFILE:-/dev/null}"; exit 0
fi
if [[ "\${SLEEP_JOB:-}" == "$j" ]]; then sleep 2; fi
exit 0
EOF
        chmod +x "$T/scripts/$j.sh"
    done

    cat >"$T/bin/py-stub" <<EOF
#!/bin/bash
echo "ran:winner-refresh" >> "$T/jobs.log"
[[ "\${FAIL_JOB:-}" == "winner-refresh" ]] && exit 1
exit 0
EOF
    chmod +x "$T/bin/py-stub"

    cat >"$T/scripts/run_full_post_market_audit.sh" <<EOF
#!/bin/bash
echo "ran:post-market-audit" >> "$T/jobs.log"
audit_date="\${1:-}"
echo "post-market audit for \$audit_date"
cat_f="\${STUB_AUDIT_CAT_F:-0}"
i=0
while [[ "\$i" -lt "\$cat_f" ]]; do
  echo "CATEGORY F stub finding \$i"
  i=\$((i + 1))
done
exit "\${STUB_AUDIT_RC:-0}"
EOF
    chmod +x "$T/scripts/run_full_post_market_audit.sh"

    cat >"$T/scripts/log_audit_run.sh" <<EOF
#!/bin/bash
printf '%s\n' "\$*" >> "$T/audit-log-args.log"
if [[ -n "\${STUB_LOG_VERDICT_LINE:-}" ]]; then
  printf '%s\n' "\$STUB_LOG_VERDICT_LINE" > "$T/engine/post_market_audit_verdict.txt"
fi
if [[ "\${STUB_LOG_DELETE_VERDICT:-0}" == "1" ]]; then
  rm -f "$T/engine/post_market_audit_verdict.txt"
fi
[[ "\${STUB_LOG_RC:-0}" != "0" ]] && exit "\$STUB_LOG_RC"
exit 0
EOF
    chmod +x "$T/scripts/log_audit_run.sh"
}

# run the batch with the window-guard forced OPEN (weekday 17:00 ET) unless the
# caller overrides NIGHTLY_BATCH_ET_* — so tests are independent of real clock.
run_batch() {
    PATH="$T/bin:$PATH" \
    NIGHTLY_BATCH_SYSTEMCTL="$T/bin/systemctl-rec" \
    NIGHTLY_BATCH_PY="$T/bin/py-stub" \
    NIGHTLY_BATCH_LOG="$T/engine/nightly_batch.log" \
    NIGHTLY_BATCH_LOCK="$T/batch.lock" \
    NIGHTLY_BATCH_ET_DOW="${NIGHTLY_BATCH_ET_DOW:-2}" \
    NIGHTLY_BATCH_ET_HHMM="${NIGHTLY_BATCH_ET_HHMM:-1700}" \
    HOME="$T" \
    TELEGRAM_BOT_TOKEN="x" TELEGRAM_CHAT_ID="y" \
    bash "$T/scripts/nightly-batch.sh"
}

count_engine_starts() { grep -c "start ralph-engine.service" "$REC_SYS" 2>/dev/null || true; }
count_engine_stops()  { grep -c "stop ralph-engine.service"  "$REC_SYS" 2>/dev/null || true; }

echo "═══ test_nightly_batch.sh ═══"

# S1 — all jobs OK
echo "S1: all jobs OK"
make_sandbox
rc=0; ( NIGHTLY_BATCH_JOBS="link-roundtrip exec-verify winner-refresh" run_batch ) >/dev/null 2>&1 || rc=$?
[[ "$rc" == "0" ]] && ok "exit 0 on success" || bad "expected exit 0, got $rc"
grep -q "stop ralph-coordinator-schedule.timer" "$REC_SYS" && ok "paused reconciler timer" || bad "no stop reconciler timer"
grep -q "stop ralph-coordinator-schedule.service" "$REC_SYS" && ok "stopped in-flight reconciler tick (C2)" || bad "no stop reconciler service"
grep -q "stop ralph-engine.service" "$REC_SYS" && ok "paused engine" || bad "no stop engine"
grep -q "start ralph-coordinator-schedule.timer" "$REC_SYS" && ok "restored reconciler timer" || bad "no restart reconciler timer"
[[ "$(count_engine_starts)" == "1" ]] && ok "engine restored exactly once" || bad "engine restored $(count_engine_starts)x (want 1)"
grep -q "is-active ralph-engine.service" "$REC_SYS" && ok "restore VERIFIED engine via is-active" || bad "no is-active verify"
stop_ln=$(grep -n "stop ralph-engine.service" "$REC_SYS" | head -1 | cut -d: -f1)
start_ln=$(grep -n "start ralph-engine.service" "$REC_SYS" | head -1 | cut -d: -f1)
[[ -n "$stop_ln" && -n "$start_ln" && "$stop_ln" -lt "$start_ln" ]] && ok "pause precedes restore" || bad "pause/restore order wrong"
[[ ! -s "$REC_TG" ]] && ok "clean batch is Telegram-silent" || bad "clean batch emitted Telegram"
grep -q "nightly-batch COMPLETE" "$T/engine/nightly_batch.log" && ok "clean completion retained in log" || bad "completion missing from log"
grep -q "could NOT restore" "$REC_TG" && bad "spurious CRITICAL alarm on success" || ok "no false restore alarm"
rm -rf "$T"

# S2 — a mid-batch job FAILS → engine still restored, exit 1, FAILED telegram
echo "S2: mid-batch job failure"
make_sandbox
rc=0; ( FAIL_JOB="execution-verify-wrapper" NIGHTLY_BATCH_JOBS="link-roundtrip exec-verify winner-refresh" run_batch ) >/dev/null 2>&1 || rc=$?
[[ "$rc" == "1" ]] && ok "exit 1 on failure" || bad "expected exit 1, got $rc"
[[ "$(count_engine_starts)" == "1" ]] && ok "engine restored despite job failure" || bad "engine restored $(count_engine_starts)x"
grep -q "FINISHED with 1 failure" "$REC_TG" && ok "FAILED telegram fired" || bad "no FAILED telegram"
grep -q "ran:winner-refresh" "$T/jobs.log" && ok "batch continued after failure" || bad "batch aborted after failure"
rm -rf "$T"

# S3 — a MUST-COMPLETE job TIMES OUT (rc 124) → exit 1 (exec-verify is NOT partial-OK)
echo "S3: must-complete job timeout (rc 124)"
make_sandbox
rc=0; ( TIMEOUT_MATCH="execution-verify-wrapper" NIGHTLY_BATCH_JOBS="exec-verify winner-refresh" run_batch ) >/dev/null 2>&1 || rc=$?
[[ "$rc" == "1" ]] && ok "exit 1 when a must-complete job times out" || bad "expected exit 1, got $rc"
[[ "$(count_engine_starts)" == "1" ]] && ok "engine restored after timeout" || bad "engine restored $(count_engine_starts)x"
grep -q "TIMEOUT" "$REC_TG" && ok "TIMEOUT surfaced in telegram" || bad "timeout not surfaced"
grep -q "FINISHED with 1 failure" "$REC_TG" && ok "must-complete timeout marks batch FAILED" || bad "no FAILED telegram on must-complete timeout"
rm -rf "$T"

# S4 — SIGTERM mid-batch → TERM trap kills job + restores engine PROMPTLY, exit 143
echo "S4: SIGTERM mid-batch (interruptible wait)"
make_sandbox
PATH="$T/bin:$PATH" \
NIGHTLY_BATCH_SYSTEMCTL="$T/bin/systemctl-rec" \
NIGHTLY_BATCH_PY="$T/bin/py-stub" \
NIGHTLY_BATCH_LOG="$T/engine/nightly_batch.log" \
NIGHTLY_BATCH_LOCK="$T/batch.lock" \
NIGHTLY_BATCH_ET_DOW="2" NIGHTLY_BATCH_ET_HHMM="1700" \
TELEGRAM_BOT_TOKEN="x" TELEGRAM_CHAT_ID="y" \
HOME="$T" \
SLEEP_JOB="execution-verify-wrapper" NIGHTLY_BATCH_JOBS="exec-verify winner-refresh" \
bash "$T/scripts/nightly-batch.sh" >/dev/null 2>&1 &
bpid=$!
sleep 0.6
kill -TERM "$bpid" 2>/dev/null
wait "$bpid"; rc=$?
[[ "$rc" == "143" ]] && ok "exit 143 on SIGTERM" || bad "expected exit 143, got $rc"
[[ "$(count_engine_starts)" -ge 1 ]] && ok "engine restored on SIGTERM" || bad "engine NOT restored on SIGTERM"
[[ "$(count_engine_starts)" -le 1 ]] && ok "engine restored at most once on SIGTERM" || bad "engine restored $(count_engine_starts)x"
# the second job must NOT have run — SIGTERM aborts the batch promptly
grep -q "ran:winner-refresh" "$T/jobs.log" 2>/dev/null && bad "batch did NOT abort on SIGTERM (ran next job)" || ok "batch aborted promptly on SIGTERM"
rm -rf "$T"

# S5 — flock held → SKIPPED, exit 0, engine UNTOUCHED
echo "S5: flock-skip leaves engine untouched"
make_sandbox
rc=0; ( FLOCK_FAIL=1 NIGHTLY_BATCH_JOBS="link-roundtrip" run_batch ) >/dev/null 2>&1 || rc=$?
[[ "$rc" == "0" ]] && ok "exit 0 on flock-skip" || bad "expected exit 0, got $rc"
[[ "$(count_engine_stops)" == "0" && "$(count_engine_starts)" == "0" ]] && ok "engine UNTOUCHED on flock-skip" || bad "engine touched (stops=$(count_engine_stops) starts=$(count_engine_starts))"
grep -q "SKIPPED" "$T/engine/nightly_batch.log" && ok "SKIPPED logged" || bad "no SKIPPED log line"
rm -rf "$T"

# S6 — DRY_RUN → no real systemctl calls, exit 0
echo "S6: DRY_RUN"
make_sandbox
rc=0; ( DRY_RUN=1 NIGHTLY_BATCH_JOBS="link-roundtrip exec-verify" run_batch ) >/dev/null 2>&1 || rc=$?
[[ "$rc" == "0" ]] && ok "exit 0 on dry-run" || bad "expected exit 0, got $rc"
[[ "$(count_engine_starts)" == "0" && "$(count_engine_stops)" == "0" ]] && ok "no real systemctl calls in dry-run" || bad "dry-run touched systemctl"
grep -q "DRY_RUN: would" "$T/engine/nightly_batch.log" && ok "dry-run logged intended actions" || bad "no dry-run log"
rm -rf "$T"

# S7 — restore's engine start FAILS → loud CRITICAL alarm, no false green
echo "S7: restore failure → loud CRITICAL alarm"
make_sandbox
rc=0; ( STUB_ENGINE_START_FAILS=1 NIGHTLY_BATCH_JOBS="link-roundtrip" run_batch ) >/dev/null 2>&1 || rc=$?
grep -q "could NOT restore the discovery engine" "$REC_TG" && ok "CRITICAL restore-failed alarm fired" || bad "no CRITICAL alarm on restore failure"
grep -q "Discovery engine restored" "$REC_TG" && bad "false 'restored' telegram on a failed restore" || ok "no false 'restored' message"
rm -rf "$T"

# S8 — window guard: pre-close catch-up → no-op, engine untouched, exit 0
echo "S8: window-guard skip (wrong time)"
make_sandbox
rc=0; ( NIGHTLY_BATCH_ET_DOW=2 NIGHTLY_BATCH_ET_HHMM=1000 NIGHTLY_BATCH_JOBS="link-roundtrip" run_batch ) >/dev/null 2>&1 || rc=$?
[[ "$rc" == "0" ]] && ok "exit 0 on out-of-window" || bad "expected exit 0, got $rc"
[[ "$(count_engine_stops)" == "0" && "$(count_engine_starts)" == "0" ]] && ok "engine UNTOUCHED outside window" || bad "engine touched outside window"
grep -q "skipping batch" "$T/engine/nightly_batch.log" && ok "skip logged" || bad "no skip log"
rm -rf "$T"

# S9 — systemd user bus unreachable → fail-fast abort, NO state touched
echo "S9: user-bus unreachable → fail-fast"
make_sandbox
rc=0; ( STUB_NO_USER_BUS=1 NIGHTLY_BATCH_JOBS="link-roundtrip" run_batch ) >/dev/null 2>&1 || rc=$?
[[ "$rc" == "2" ]] && ok "exit 2 on no user bus" || bad "expected exit 2, got $rc"
[[ "$(count_engine_stops)" == "0" && "$(count_engine_starts)" == "0" ]] && ok "no engine state touched on bad install" || bad "engine touched despite no user bus"
grep -q "cannot manage" "$REC_TG" && ok "loud abort telegram fired" || bad "no abort telegram"
rm -rf "$T"

# S10 — pause cannot stop the engine → contention WARN, batch still runs + restores
echo "S10: pause cannot stop engine → contention warning"
make_sandbox
rc=0; ( STUB_ENGINE_STOP_FAILS=1 NIGHTLY_BATCH_JOBS="link-roundtrip" run_batch ) >/dev/null 2>&1 || rc=$?
grep -q "could not stop the discovery engine" "$REC_TG" && ok "contention WARN telegram fired" || bad "no contention warning on stuck engine"
# it still attempts a second stop (re-assert)
[[ "$(count_engine_stops)" -ge 2 ]] && ok "re-asserted engine-down (2nd stop attempt)" || bad "no second stop attempt (stops=$(count_engine_stops))"
rm -rf "$T"

# S11 — engine unit not loaded (system/root mis-install: `show` exit-0 but LoadState
# != loaded) → fail-fast abort, NO state touched (Forge r2 HIGH residual)
echo "S11: engine unit not loaded → fail-fast"
make_sandbox
rc=0; ( STUB_ENGINE_NOT_LOADED=1 NIGHTLY_BATCH_JOBS="link-roundtrip" run_batch ) >/dev/null 2>&1 || rc=$?
[[ "$rc" == "2" ]] && ok "exit 2 when LoadState != loaded" || bad "expected exit 2, got $rc"
[[ "$(count_engine_stops)" == "0" && "$(count_engine_starts)" == "0" ]] && ok "no engine state touched on not-loaded unit" || bad "engine touched despite not-loaded unit"
grep -q "cannot manage" "$REC_TG" && ok "loud abort telegram fired (not-loaded)" || bad "no abort telegram on not-loaded"
rm -rf "$T"

# S12 — #821 split-box contract: discovery's default batch excludes the money-path
# post-market audit, which runs independently on ralph-live. session-grid is therefore
# the final discovery job; the retained audit case arms are tested only via overrides.
echo "S12: split-box default excludes post-market audit"
grep -q '^JOBS_DEFAULT=".* session-grid"$' "$SRC" \
  && ! grep -q '^JOBS_DEFAULT=".* post-market-audit' "$SRC" \
  && ok "discovery default ends with session-grid and excludes post-market audit" \
  || bad "discovery JOBS_DEFAULT violates the #821 split-box contract"
make_sandbox
rc=0; ( run_batch ) >/dev/null 2>&1 || rc=$?
[[ "$rc" == "0" ]] && ok "default discovery batch exits 0" || bad "expected exit 0, got $rc"
last_job=$(tail -n 1 "$T/jobs.log" 2>/dev/null || true)
[[ "$last_job" == "ran:session-grid-score-wrapper" ]] && ok "session-grid dispatched last" || bad "last job was '${last_job:-<empty>}'"
grep -qx 'ran:post-market-audit' "$T/jobs.log" 2>/dev/null \
  && bad "default discovery batch dispatched the ralph-live audit" \
  || ok "default discovery batch did not dispatch post-market audit"
rm -rf "$T"

# S13 — today's verdict line is surfaced in the COMPLETE telegram
echo "S13: today's audit verdict surfaces"
make_sandbox
rc=0; ( NIGHTLY_BATCH_JOBS="post-market-audit" STUB_AUDIT_CAT_F=2 run_batch ) >/dev/null 2>&1 || rc=$?
today="$(date -u +%Y-%m-%d)"
[[ "$rc" == "0" ]] && ok "findings verdict does not fail batch" || bad "expected exit 0, got $rc"
grep -q "AUDIT_VERDICT: result=FINDINGS cat_f=2 date=$today" "$REC_TG" && ok "today verdict appears in COMPLETE telegram" || bad "today verdict missing from COMPLETE telegram"
rm -rf "$T"

# S14 — stale or missing verdict is unavailable, never fatal
echo "S14: unavailable verdict is fail-proof"
make_sandbox
stale_line="AUDIT_VERDICT: result=PASS cat_f=0 date=1970-01-01 artifact=/tmp/stale.log"
rc=0; ( NIGHTLY_BATCH_JOBS="post-market-audit" STUB_LOG_VERDICT_LINE="$stale_line" run_batch ) >/dev/null 2>&1 || rc=$?
[[ "$rc" == "0" ]] && ok "stale verdict leaves successful batch exit 0" || bad "expected exit 0 with stale verdict, got $rc"
grep -q "audit verdict unavailable" "$REC_TG" && ok "stale verdict reported unavailable" || bad "stale verdict was not reported unavailable"
rm -rf "$T"
make_sandbox
rc=0; ( NIGHTLY_BATCH_JOBS="post-market-audit" STUB_LOG_DELETE_VERDICT=1 run_batch ) >/dev/null 2>&1 || rc=$?
[[ "$rc" == "0" ]] && ok "missing verdict leaves successful batch exit 0" || bad "expected exit 0 with missing verdict, got $rc"
grep -q "audit verdict unavailable" "$REC_TG" && ok "missing verdict reported unavailable" || bad "missing verdict was not reported unavailable"
rm -rf "$T"

# S15 — retained explicit-override compatibility: when an operator manually opts the
# audit back into nightly-batch AND names it best-effort, rc != 0 is surfaced LOUDLY
# (🚨 summary + dedicated
# Telegram alarm + COMPLETE-headline flag) but does NOT flip the batch to FAILURE. The
# engine is still restored. Replaces the pre-#759 "audit failure → exit 1" contract: a
# contended-day audit miss must not cascade the whole batch to status=1/FAILURE.
echo "S15: audit job failure is best-effort (batch NOT failed)"
make_sandbox
rc=0; ( NIGHTLY_BATCH_JOBS="post-market-audit" NIGHTLY_BATCH_BEST_EFFORT_JOBS="post-market-audit" STUB_AUDIT_RC=7 run_batch ) >/dev/null 2>&1 || rc=$?
[[ "$rc" == "0" ]] && ok "audit failure does NOT fail the batch (exit 0)" || bad "expected exit 0 (best-effort), got $rc"
grep -q "Post-market audit rc=7" "$REC_TG" && ok "dedicated 🚨 audit alarm telegram fired" || bad "no dedicated audit alarm telegram"
grep -q "Post-market audit" "$REC_TG" && ok "audit miss remains loud" || bad "audit miss alert missing"
grep -q "Nightly batch COMPLETE" "$REC_TG" && bad "routine COMPLETE emitted with audit miss" || ok "no routine COMPLETE alert"
grep -q "FINISHED with" "$REC_TG" && bad "audit miss wrongly flipped batch to FAILED" || ok "no false batch FAILURE on audit miss"
[[ "$(count_engine_starts)" == "1" ]] && ok "engine restored after audit failure" || bad "engine restored $(count_engine_starts)x after audit failure"
rm -rf "$T"

# S15b — fail-safe default: naming the audit in NIGHTLY_BATCH_JOBS alone does not
# silently grant best-effort semantics. The operator must opt into both overrides.
echo "S15b: audit override without best-effort remains fatal"
make_sandbox
rc=0; ( NIGHTLY_BATCH_JOBS="post-market-audit" STUB_AUDIT_RC=7 run_batch ) >/dev/null 2>&1 || rc=$?
[[ "$rc" == "1" ]] && ok "audit-only override failure exits 1" || bad "expected exit 1 without best-effort, got $rc"
grep -q "FINISHED with 1 failure" "$REC_TG" \
  && ok "audit-only override failure uses normal fail-loud path" \
  || bad "audit-only override failure was not surfaced"
rm -rf "$T"

# S16 — wrapper has no Telegram surface
echo "S16: wrapper has no Telegram calls"
grep -q "api\.telegram\.org" "$WRAPPER_SRC" && bad "wrapper references the Telegram API host" || ok "wrapper has no direct Telegram API host"
grep -q "send_telegram" "$WRAPPER_SRC" && bad "wrapper calls send_telegram" || ok "wrapper has no send_telegram"

# S17 — PASS boundary: cat_f=0 classifies PASS (mutation guard — a FINDINGS-always
# wrapper passed S13; this pins the other side of the boundary)
echo "S17: clean audit classifies PASS"
make_sandbox
rc=0; ( NIGHTLY_BATCH_JOBS="post-market-audit" run_batch ) >/dev/null 2>&1 || rc=$?
today="$(date -u +%Y-%m-%d)"
[[ "$rc" == "0" ]] && ok "clean audit batch exits 0" || bad "expected exit 0, got $rc"
[[ ! -s "$REC_TG" ]] && ok "PASS verdict is routine-success silent" || bad "PASS verdict emitted Telegram"
rm -rf "$T"

# S18 — explicit legacy override: JSONL append failure stays LOUD (the row is the PMC consumer's gate signal; a
# swallowed failure = silent daily manual-fallback with the cause never named). Under the
# #759 best-effort model the wrapper's exit-1 no longer fails the BATCH, but the escalation
# loudness is PRESERVED and now stronger: the wrapper's ALARM token still lands in the log
# AND the batch fires its own dedicated 🚨 audit alarm. The batch exit is decoupled (0).
echo "S18: JSONL append failure stays loud (best-effort decoupled exit)"
make_sandbox
rc=0; ( NIGHTLY_BATCH_JOBS="post-market-audit" NIGHTLY_BATCH_BEST_EFFORT_JOBS="post-market-audit" STUB_LOG_RC=3 run_batch ) >/dev/null 2>&1 || rc=$?
[[ "$rc" == "0" ]] && ok "append failure no longer fails the batch (exit 0, best-effort)" || bad "expected exit 0 (best-effort), got $rc"
grep -q "Post-market audit rc=1" "$REC_TG" && ok "dedicated 🚨 audit alarm telegram fired" || bad "no dedicated audit alarm telegram"
grep -q "ALARM: audit-runs JSONL append FAILED" "$T/engine/nightly_batch.log" && ok "wrapper ALARM token still lands in batch log" || bad "ALARM token missing from batch log"
grep -q "FINISHED with" "$REC_TG" && bad "append failure wrongly flipped batch to FAILED" || ok "no false batch FAILURE on append failure"
[[ "$(count_engine_starts)" == "1" ]] && ok "engine restored after append failure" || bad "engine restored $(count_engine_starts)x after append failure"
rm -rf "$T"

# S19 — producer→consumer summary contract pin: the JSONL summary arg must carry
# cat_f=<digits> and artifact=<path> (the PMC skill Step -2 extraction patterns).
# A summary-string reword would silently kill orchestrator mode daily.
echo "S19: JSONL summary carries the consumer contract fields"
make_sandbox
rc=0; ( NIGHTLY_BATCH_JOBS="post-market-audit" STUB_AUDIT_CAT_F=2 run_batch ) >/dev/null 2>&1 || rc=$?
args_line=$(grep "^post_market nightly-batch" "$T/audit-log-args.log" | tail -1)
echo "$args_line" | grep -qE "cat_f=[0-9]+" && ok "summary carries cat_f=<digits>" || bad "summary missing cat_f=<digits>: '$args_line'"
echo "$args_line" | grep -qE "artifact=[^ ]+/[0-9]{4}-[0-9]{2}-[0-9]{2}\.log" && ok "summary carries artifact=<date>.log path" || bad "summary missing artifact= path: '$args_line'"
echo "$args_line" | grep -q "^post_market nightly-batch fail " && ok "findings day logs result=fail with source=nightly-batch" || bad "expected 'post_market nightly-batch fail' prefix: '$args_line'"
rm -rf "$T"

# S20 — edge-validate TIMEOUT (rc 124) is a PARTIAL, not a failure (#535): the batch
# stays clean (exit 0, COMPLETE not 🚨 FINISHED), so it counts as a proven session.
echo "S20: edge-validate timeout = PARTIAL (clean batch)"
make_sandbox
rc=0; ( TIMEOUT_MATCH="edge-validate-wrapper" NIGHTLY_BATCH_JOBS="edge-validate winner-refresh" run_batch ) >/dev/null 2>&1 || rc=$?
[[ "$rc" == "0" ]] && ok "edge-validate timeout → exit 0 (clean)" || bad "expected exit 0, got $rc"
grep -q "Nightly batch COMPLETE" "$REC_TG" && bad "partial COMPLETE emitted Telegram" || ok "partial completion is log-only"
grep -q "FINISHED with" "$REC_TG" && bad "spurious FAILURE alarm on partial-OK timeout" || ok "no false FAILURE alarm"
grep -q "1 partial" "$REC_TG" && ok "partial count surfaced in COMPLETE" || bad "partial count not surfaced"
grep -q "PARTIAL" "$REC_TG" && ok "PARTIAL line in summary" || bad "no PARTIAL summary line"
grep -q "ran:winner-refresh" "$T/jobs.log" && ok "batch continued past partial" || bad "batch aborted after partial"
[[ "$(count_engine_starts)" == "1" ]] && ok "engine restored after partial" || bad "engine restored $(count_engine_starts)x"
rm -rf "$T"

# S21 — a NON-124 failure from a partial-OK job is STILL a failure (only a clean
# timeout is forgiven; a real edge-validate crash must NOT be masked).
echo "S21: non-124 crash from partial-OK job still fails"
make_sandbox
rc=0; ( FAIL_JOB="edge-validate-wrapper" NIGHTLY_BATCH_JOBS="edge-validate winner-refresh" run_batch ) >/dev/null 2>&1 || rc=$?
[[ "$rc" == "1" ]] && ok "edge-validate rc=1 → exit 1 (not masked)" || bad "expected exit 1, got $rc"
grep -q "FINISHED with 1 failure" "$REC_TG" && ok "real crash marked FAILED" || bad "crash not surfaced as failure"
grep -q "PARTIAL" "$REC_TG" && bad "non-124 crash wrongly classed PARTIAL" || ok "crash not classed PARTIAL"
rm -rf "$T"

# S22 — #548: an orphaned grandchild (scorer python surviving its wrapper) is reaped
# by the process-group kill after a job timeout — does NOT leak past batch end.
echo "S22: orphaned grandchild reaped on job timeout (#548)"
make_sandbox
GC_PIDFILE="$T/grandchild.pid"
rc=0; ( ORPHAN_JOB="edge-validate-wrapper" ORPHAN_PIDFILE="$GC_PIDFILE" \
        NIGHTLY_BATCH_JOB_KILL_GRACE=2 NIGHTLY_BATCH_JOBS="edge-validate" run_batch ) >/dev/null 2>&1 || rc=$?
gc_pid=$(cat "$GC_PIDFILE" 2>/dev/null || true)
[[ -n "$gc_pid" ]] && ok "grandchild was spawned (pid $gc_pid)" || bad "grandchild pid not recorded"
if [[ -n "$gc_pid" ]]; then
    # Give kill_job_group's TERM→KILL escalation a beat to land, then assert dead.
    sleep 3
    kill -0 "$gc_pid" 2>/dev/null && bad "grandchild $gc_pid still alive — NOT reaped (#548)" || ok "grandchild reaped by process-group kill"
fi
[[ "$(count_engine_starts)" == "1" ]] && ok "engine restored after orphan reap" || bad "engine restored $(count_engine_starts)x"
rm -rf "$T"

# S23 — #548: a SIGTERM-IGNORING orphan is reaped only by the kill -KILL escalation
# branch (mutation guard for the grace-expiry path pr-test flagged untested).
echo "S23: TERM-ignoring orphan reaped by SIGKILL escalation (#548)"
make_sandbox
GC_PIDFILE="$T/grandchild.pid"
rc=0; ( ORPHAN_JOB="edge-validate-wrapper" ORPHAN_IGNORES_TERM=1 ORPHAN_PIDFILE="$GC_PIDFILE" \
        NIGHTLY_BATCH_JOB_KILL_GRACE=2 NIGHTLY_BATCH_JOBS="edge-validate" run_batch ) >/dev/null 2>&1 || rc=$?
gc_pid=$(cat "$GC_PIDFILE" 2>/dev/null || true)
[[ -n "$gc_pid" ]] && ok "TERM-ignoring grandchild spawned (pid $gc_pid)" || bad "grandchild pid not recorded"
if [[ -n "$gc_pid" ]]; then
    sleep 1
    # TERM alone cannot kill it (SIG_IGN); only the kill -KILL escalation can.
    kill -0 "$gc_pid" 2>/dev/null && bad "grandchild $gc_pid survived — SIGKILL escalation never ran (#548)" || ok "grandchild reaped by kill -KILL escalation"
fi
[[ "$(count_engine_starts)" == "1" ]] && ok "engine restored after escalation reap" || bad "engine restored $(count_engine_starts)x"
rm -rf "$T"

# S24 — a PARTIAL and a real FAILURE in the same run → failure OVERRIDES partial
# (exit 1, FINISHED), and BOTH markers appear in the summary.
echo "S24: partial + failure in one run → failure wins"
make_sandbox
rc=0; ( TIMEOUT_MATCH="edge-validate-wrapper" FAIL_JOB="execution-verify-wrapper" \
        NIGHTLY_BATCH_JOBS="edge-validate exec-verify winner-refresh" run_batch ) >/dev/null 2>&1 || rc=$?
[[ "$rc" == "1" ]] && ok "failure overrides partial → exit 1" || bad "expected exit 1, got $rc"
grep -q "FINISHED with 1 failure" "$REC_TG" && ok "FINISHED telegram (1 failure, partial not counted)" || bad "no FINISHED telegram"
grep -q "PARTIAL" "$REC_TG" && ok "partial still surfaced alongside failure" || bad "partial not surfaced"
grep -q "FAILED (rc=1)" "$REC_TG" && ok "real failure surfaced" || bad "failure not surfaced"
[[ "$(count_engine_starts)" == "1" ]] && ok "engine restored on mixed partial+failure" || bad "engine restored $(count_engine_starts)x"
rm -rf "$T"

# ─── #598 session-grid wiring ────────────────────────────────────────────────
# S25 — session-grid is a recognized job, RUNS via its wrapper, batch clean.
echo "S25: session-grid job runs (wrapper)"
make_sandbox
rc=0; ( NIGHTLY_BATCH_JOBS="session-grid winner-refresh" run_batch ) >/dev/null 2>&1 || rc=$?
[[ "$rc" == "0" ]] && ok "session-grid clean run → exit 0" || bad "expected exit 0, got $rc"
grep -q "ran:session-grid-score-wrapper" "$T/jobs.log" && ok "session-grid wrapper invoked" || bad "session-grid wrapper NOT invoked"
grep -q "ran:winner-refresh" "$T/jobs.log" && ok "batch continued past session-grid" || bad "batch did not continue past session-grid"
[[ "$(count_engine_starts)" == "1" ]] && ok "engine restored once after session-grid" || bad "engine restored $(count_engine_starts)x"
rm -rf "$T"

# S26 — session-grid TIMEOUT (rc 124) is a PARTIAL, not a failure (#598, mirrors S20):
# it banks chunk progress and resumes next night, so a clean 124 must NOT fail the batch.
echo "S26: session-grid timeout = PARTIAL (clean batch)"
make_sandbox
rc=0; ( TIMEOUT_MATCH="session-grid-score-wrapper" NIGHTLY_BATCH_JOBS="session-grid winner-refresh" run_batch ) >/dev/null 2>&1 || rc=$?
[[ "$rc" == "0" ]] && ok "session-grid timeout → exit 0 (clean)" || bad "expected exit 0, got $rc"
grep -q "PARTIAL" "$REC_TG" && ok "PARTIAL line in summary" || bad "no PARTIAL summary line"
grep -q "ran:winner-refresh" "$T/jobs.log" && ok "batch continued past partial session-grid" || bad "batch aborted after partial"
[[ "$(count_engine_starts)" == "1" ]] && ok "engine restored on partial session-grid" || bad "engine restored $(count_engine_starts)x"
rm -rf "$T"

# S27 — a NON-124 crash of session-grid is STILL a failure (partial-OK forgives ONLY
# a clean timeout; a real scorer crash must NOT be masked — mirrors S21).
echo "S27: session-grid non-124 crash → failure (not masked)"
make_sandbox
rc=0; ( FAIL_JOB="session-grid-score-wrapper" NIGHTLY_BATCH_JOBS="session-grid winner-refresh" run_batch ) >/dev/null 2>&1 || rc=$?
[[ "$rc" == "1" ]] && ok "session-grid rc=1 → exit 1 (not masked)" || bad "expected exit 1, got $rc"
grep -q "PARTIAL" "$REC_TG" && bad "non-124 crash wrongly classed PARTIAL" || ok "crash not classed PARTIAL"
[[ "$(count_engine_starts)" == "1" ]] && ok "engine restored after session-grid crash" || bad "engine restored $(count_engine_starts)x"
rm -rf "$T"

# S28 — static wiring: session-grid is the final discovery JOBS_DEFAULT entry and
# remains in the partial-OK set. The money-path audit is independently scheduled
# on ralph-live (#821).
echo "S28: session-grid wired into JOBS_DEFAULT + partial-OK"
grep -q '^JOBS_DEFAULT=".*edge-validate winner-refresh session-grid"$' "$SRC" \
  && ok "session-grid after winner-refresh and last in discovery default" || bad "session-grid placement wrong in JOBS_DEFAULT"
grep -q '^PARTIAL_OK_ON_TIMEOUT=.*session-grid' "$SRC" && ok "session-grid in PARTIAL_OK_ON_TIMEOUT default" || bad "session-grid not partial-OK"
grep -q 'session-grid).*SESSION_GRID_WORKERS=${SESSION_GRID_WORKERS:-16}.*SESSION_GRID_CHUNK_SIZE=${SESSION_GRID_CHUNK_SIZE:-50}' "$SRC" \
  && ok "session-grid defaults to 16 workers / 50-row chunks" || bad "session-grid capacity defaults are not 16 workers / 50-row chunks"

# S29 — TWO partial-OK jobs (edge-validate + session-grid) both time out in ONE run
# (#598 / pr-test LOW): the shared partials counter must forgive BOTH (exit 0, "2 partial",
# no false FAILED) and the batch must continue to the must-complete winner-refresh.
echo "S29: two partial-OK jobs both timeout → exit 0, 2 partial"
make_sandbox
rc=0; ( TIMEOUT_MATCH="-wrapper.sh" NIGHTLY_BATCH_JOBS="edge-validate session-grid winner-refresh" run_batch ) >/dev/null 2>&1 || rc=$?
[[ "$rc" == "0" ]] && ok "both partials forgiven → exit 0" || bad "expected exit 0, got $rc"
grep -q "2 partial" "$REC_TG" && ok "COMPLETE telegram reports 2 partial" || bad "partial count != 2"
grep -q "FAILED" "$REC_TG" && bad "two partials wrongly produced a FAILED" || ok "no false FAILED on double-partial"
grep -q "ran:winner-refresh" "$T/jobs.log" && ok "batch continued to must-complete winner-refresh" || bad "batch aborted before winner-refresh"
[[ "$(count_engine_starts)" == "1" ]] && ok "engine restored once on double-partial" || bad "engine restored $(count_engine_starts)x"
rm -rf "$T"

# ─── #573 wedged-vs-drain progress sentinel ──────────────────────────────────
# S30 — edge-validate times out with ZERO banked progress → WEDGED, NOT PARTIAL.
# A clean rc=124 with no committed winners is a hung/deadlocked run; partial-OK
# forgiveness must NOT mask it. It escalates: failure, 🚨 FINISHED, exit 1.
echo "S30: edge-validate timeout w/ ZERO progress = WEDGED (escalates)"
make_sandbox
rc=0; ( TIMEOUT_MATCH="edge-validate-wrapper" STUB_PROGRESS=0 \
        NIGHTLY_BATCH_JOBS="edge-validate winner-refresh" run_batch ) >/dev/null 2>&1 || rc=$?
[[ "$rc" == "1" ]] && ok "zero-progress edge-validate 124 → exit 1 (escalated)" || bad "expected exit 1, got $rc"
grep -q "WEDGED" "$REC_TG" && ok "WEDGED marker in telegram" || bad "no WEDGED marker"
grep -q "FINISHED with 1 failure" "$REC_TG" && ok "wedged run marks batch FAILED" || bad "no FINISHED-with-failure telegram"
grep -q "⏳ Edge-Validate" "$REC_TG" && bad "wedged run wrongly emitted a ⏳ PARTIAL line" || ok "wedged run NOT classed PARTIAL"
grep -q "ran:winner-refresh" "$T/jobs.log" && ok "batch continued past wedged job" || bad "batch aborted after wedged job"
[[ "$(count_engine_starts)" == "1" ]] && ok "engine restored after wedged escalation" || bad "engine restored $(count_engine_starts)x"
rm -rf "$T"

# S31 — edge-validate times out AFTER banking progress (>0) → PARTIAL (healthy drain),
# batch stays clean. Pins the non-wedged side of the boundary S30 guards, and that the
# banked count surfaces in the summary.
echo "S31: edge-validate timeout w/ banked progress = PARTIAL (clean)"
make_sandbox
rc=0; ( TIMEOUT_MATCH="edge-validate-wrapper" STUB_PROGRESS=123 \
        NIGHTLY_BATCH_JOBS="edge-validate winner-refresh" run_batch ) >/dev/null 2>&1 || rc=$?
[[ "$rc" == "0" ]] && ok "banked-progress edge-validate 124 → exit 0 (clean)" || bad "expected exit 0, got $rc"
grep -q "banked 123 units" "$REC_TG" && ok "banked count surfaced in PARTIAL summary" || bad "banked count not surfaced"
grep -q "WEDGED" "$REC_TG" && bad "healthy drain wrongly flagged WEDGED" || ok "no false WEDGED on healthy drain"
grep -q "FINISHED with" "$REC_TG" && bad "spurious FAILURE on healthy drain" || ok "no false FAILURE on healthy drain"
rm -rf "$T"

# S32 — fail-safe: the sentinel nightly-batch reset to 0 pre-launch is MISSING after a
# 124 (never written / vanished). Treat as zero progress → WEDGED escalate, never a
# silent PARTIAL. Guards the missing-file branch of the classifier.
echo "S32: edge-validate 124 with vanished sentinel = WEDGED (fail-safe)"
make_sandbox
rc=0; ( TIMEOUT_MATCH="edge-validate-wrapper" STUB_PROGRESS_RM=1 \
        NIGHTLY_BATCH_JOBS="edge-validate winner-refresh" run_batch ) >/dev/null 2>&1 || rc=$?
[[ "$rc" == "1" ]] && ok "missing sentinel after 124 → exit 1 (escalated)" || bad "expected exit 1, got $rc"
grep -q "WEDGED" "$REC_TG" && ok "missing sentinel classed WEDGED" || bad "missing sentinel not WEDGED"
[[ "$(count_engine_starts)" == "1" ]] && ok "engine restored after fail-safe escalation" || bad "engine restored $(count_engine_starts)x"
rm -rf "$T"

# S33 — a partial-OK job with NO sentinel (session-grid) keeps the LEGACY "any clean
# 124 = PARTIAL" path: the wedged-detector must not regress jobs that don't emit a
# progress count. (edge-validate is sentinel-gated; session-grid is not, yet.)
echo "S33: no-sentinel partial-OK job keeps legacy PARTIAL on 124"
make_sandbox
rc=0; ( TIMEOUT_MATCH="session-grid-score-wrapper" NIGHTLY_BATCH_JOBS="session-grid winner-refresh" run_batch ) >/dev/null 2>&1 || rc=$?
[[ "$rc" == "0" ]] && ok "session-grid 124 → exit 0 (legacy PARTIAL, no sentinel)" || bad "expected exit 0, got $rc"
grep -q "WEDGED" "$REC_TG" && bad "no-sentinel job wrongly flagged WEDGED" || ok "no-sentinel job NOT flagged WEDGED"
grep -q "PARTIAL" "$REC_TG" && ok "legacy PARTIAL line present" || bad "no PARTIAL line"
rm -rf "$T"

# ─── #759 nightly-batch audit timeout / engine-pause / decouple ──────────────
# S34 — explicit legacy override with best-effort enabled: audit TIMEOUT (rc 124)
# exits 0 with a dedicated 🚨 alarm, AND
# the batch writes a result=error audit-runs.jsonl row itself (the killed wrapper can't
# write one on a timeout — AC2: "JSONL result=error … without silently dropping the day's
# verdict"). TIMEOUT_MATCH short-circuits the wrapper, exactly like a real 30/45-min kill.
echo "S34: audit timeout is best-effort + batch writes result=error JSONL row (#759)"
make_sandbox
rc=0; ( TIMEOUT_MATCH="post-market-audit-wrapper" NIGHTLY_BATCH_JOBS="winner-refresh post-market-audit" NIGHTLY_BATCH_BEST_EFFORT_JOBS="post-market-audit" run_batch ) >/dev/null 2>&1 || rc=$?
[[ "$rc" == "0" ]] && ok "audit timeout does NOT fail the batch (exit 0)" || bad "expected exit 0 (best-effort), got $rc"
grep -q "Post-market audit TIMEOUT after 2700s cap" "$REC_TG" && ok "dedicated 🚨 audit timeout alarm fired" || bad "no dedicated audit timeout alarm"
grep -q "Post-market audit" "$REC_TG" && ok "audit timeout remains loud" || bad "audit timeout alert missing"
grep -q "Nightly batch COMPLETE" "$REC_TG" && bad "routine COMPLETE emitted after audit timeout" || ok "no routine COMPLETE alert"
grep -q "FINISHED with" "$REC_TG" && bad "audit timeout wrongly flipped batch to FAILED" || ok "no false batch FAILURE on audit timeout"
grep -q "^post_market nightly-batch error " "$T/audit-log-args.log" && ok "batch wrote result=error audit-runs row on timeout" || bad "no result=error JSONL row written on timeout"
[[ "$(count_engine_starts)" == "1" ]] && ok "engine restored after audit timeout" || bad "engine restored $(count_engine_starts)x after audit timeout"
rm -rf "$T"

# S35 — reassert_engine_paused (#759, the PRIMARY fix): the engine crept back up DURING
# an early job; before the NEXT job runs, reassert detects it (is-active) and re-pauses,
# so the contention-sensitive jobs never run against a live engine (the 2026-06-22 root
# cause). CREEP_JOB flips engine.state→active while edge-validate runs; winner-refresh's
# pre-run reassert must catch + re-stop it.
echo "S35: engine creep mid-batch is re-paused before the next job (#759)"
make_sandbox
rc=0; ( CREEP_JOB="edge-validate-wrapper" NIGHTLY_BATCH_JOBS="edge-validate winner-refresh" run_batch ) >/dev/null 2>&1 || rc=$?
[[ "$rc" == "0" ]] && ok "creep-then-repause run still exits 0" || bad "expected exit 0, got $rc"
grep -q "engine ACTIVE again before this job — re-pausing" "$T/engine/nightly_batch.log" && ok "reassert detected the creep + re-paused" || bad "reassert did NOT fire on engine creep"
grep -q "\[pause:winner-refresh\]" "$T/engine/nightly_batch.log" && ok "re-pause fired before the next job (winner-refresh)" || bad "re-pause not tied to the next job"
[[ "$(count_engine_starts)" == "1" ]] && ok "engine restored exactly once (reassert never starts)" || bad "engine restored $(count_engine_starts)x"
rm -rf "$T"

# S36 — no-creep run: reassert is a pure no-op (no extra stop, no spurious creep log).
# Guards against reassert regressing the common path where the engine stays down.
echo "S36: reassert is a no-op when the engine stays paused (#759)"
make_sandbox
rc=0; ( NIGHTLY_BATCH_JOBS="link-roundtrip exec-verify" run_batch ) >/dev/null 2>&1 || rc=$?
[[ "$rc" == "0" ]] && ok "clean run exits 0 with reassert wired" || bad "expected exit 0, got $rc"
grep -q "engine ACTIVE again before this job" "$T/engine/nightly_batch.log" && bad "spurious creep re-pause on a clean run" || ok "no spurious re-pause when engine stays down"
[[ "$(count_engine_starts)" == "1" ]] && ok "engine restored exactly once" || bad "engine restored $(count_engine_starts)x"
rm -rf "$T"

# S37 — static wiring guards (mutation-resistant): the retained 2700s manual-override
# cap, empty discovery best-effort default, override dispatcher, and in-loop reassert call.
echo "S37: #759 static wiring (timeout=2700, best-effort, reassert call)"
grep -qE '^[[:space:]]*post-market-audit\) echo 2700;;' "$SRC" && ok "audit timeout raised to 2700s" || bad "audit timeout not 2700s"
grep -qxF 'BEST_EFFORT_JOBS="${NIGHTLY_BATCH_BEST_EFFORT_JOBS:-}"' "$SRC" \
  && ok "discovery best-effort default is empty (#821)" || bad "discovery best-effort default is not empty"
grep -q 'job_best_effort() {' "$SRC" && ok "job_best_effort dispatcher present" || bad "job_best_effort missing"
grep -q 'reassert_engine_paused "$key"' "$SRC" && ok "reassert_engine_paused called in the job loop" || bad "reassert not wired into job loop"

# S38 — explicit legacy best-effort override duplicate-row guard (#759): on an audit TIMEOUT the batch only
# self-writes the result=error JSONL row when today's verdict is genuinely MISSING. If a
# FRESH (today-dated) verdict already exists — a manual audit earlier today, or the near-nil
# case where the audit script itself exits 124 and the wrapper wrote its own row — the batch
# must NOT write a duplicate/contradictory row. (S34 covers the no-verdict → row-written side.)
echo "S38: audit timeout with a fresh verdict → no duplicate error row (#759)"
make_sandbox
seed_today="$(date -u +%Y-%m-%d)"
printf 'AUDIT_VERDICT: result=PASS cat_f=0 date=%s artifact=/tmp/x.log\n' "$seed_today" > "$T/engine/post_market_audit_verdict.txt"
rc=0; ( TIMEOUT_MATCH="post-market-audit-wrapper" NIGHTLY_BATCH_JOBS="post-market-audit" NIGHTLY_BATCH_BEST_EFFORT_JOBS="post-market-audit" run_batch ) >/dev/null 2>&1 || rc=$?
[[ "$rc" == "0" ]] && ok "timeout-with-verdict still exit 0 (best-effort)" || bad "expected exit 0, got $rc"
grep -q "^post_market nightly-batch error " "$T/audit-log-args.log" 2>/dev/null && bad "wrote a duplicate error row despite a fresh today-dated verdict" || ok "no duplicate error row when today's verdict exists"
grep -q "today-dated verdict already exists" "$T/engine/nightly_batch.log" && ok "skip is logged" || bad "duplicate-skip not logged"
grep -q "Post-market audit TIMEOUT" "$REC_TG" && ok "timeout still surfaced loudly via telegram" || bad "timeout not surfaced"
rm -rf "$T"

# S39 — #535 regression guard: ibkr-backfill must NOT be in JOBS_DEFAULT (it hit
# "IB Gateway not reachable" every run on ralph-discovery post dora-split, flipping
# the batch to status=1/FAILURE; the real backfill runs on ralph-live). Pin the full
# seven-job default and all three dispatcher mappings, then prove an explicit override
# reaches the stubbed backfill end-to-end.
echo "S39: #535 ibkr-backfill dropped from JOBS_DEFAULT, override retained"
expected_default='JOBS_DEFAULT="link-roundtrip exec-verify l3-monitor archetype-verify edge-validate winner-refresh session-grid"'
[[ "$(grep -c '^JOBS_DEFAULT' "$SRC")" == "1" ]] && grep -qxF "$expected_default" "$SRC" \
    && ok "JOBS_DEFAULT contains exactly the seven discovery-box jobs" || bad "JOBS_DEFAULT changed or reintroduced ibkr-backfill"
grep -qF 'ibkr-backfill)    echo "IBKR backfill (fresh stitched bars)";;' "$SRC" \
    && grep -qF 'ibkr-backfill)    echo 1800;;' "$SRC" \
    && grep -qF 'ibkr-backfill)    echo "bash $SCRIPT_DIR/daily-ibkr-backfill.sh";;' "$SRC" \
    && ok "ibkr-backfill label, timeout, and command mappings retained" || bad "an ibkr-backfill dispatcher mapping is missing"
make_sandbox
rc=0; ( run_batch ) >/dev/null 2>&1 || rc=$?
[[ "$rc" == "0" ]] && ! grep -qx 'ran:daily-ibkr-backfill' "$T/jobs.log" \
    && ok "effective default path does not dispatch ibkr-backfill" || bad "effective default path dispatched ibkr-backfill (rc=$rc)"
rm -rf "$T"
make_sandbox
rc=0; ( NIGHTLY_BATCH_JOBS="ibkr-backfill" run_batch ) >/dev/null 2>&1 || rc=$?
[[ "$rc" == "0" ]] && grep -qx 'ran:daily-ibkr-backfill' "$T/jobs.log" \
    && ok "explicit override dispatches the backfill end-to-end" || bad "explicit ibkr-backfill override did not dispatch (rc=$rc)"
rm -rf "$T"

# S40 — #1199: the scheduled winner producer covers every seated winner. Pin
# the dispatcher itself and reject any scheduled refresh_winner_scores producer
# that narrows back to --live.
echo "S40: scheduled winner refresh uses --seated, never --live"
grep -qF 'refresh_winner_scores.py --seated --trigger weekly' "$SRC" \
    && ok "winner-refresh dispatcher uses --seated" || bad "winner-refresh dispatcher is not --seated"
if rg -n 'refresh_winner_scores\.py --live' "$THIS_DIR" \
    --glob '*.sh' --glob '*.service' --glob '*.timer' >/dev/null 2>&1; then
    bad "a scheduled refresh_winner_scores producer still uses --live"
else
    ok "no scheduled refresh_winner_scores producer uses --live"
fi

# S41 — #1222: every batch diagnostic reaches stderr, which systemd captures in
# the user journal. The file and journal copies must agree, and paired logline/echo
# calls must not duplicate the final failure verdict.
echo "S41: logline mirrors diagnostics to stderr journal (#1222)"
make_sandbox
rc=0; ( FAIL_JOB="execution-verify-wrapper" NIGHTLY_BATCH_JOBS="link-roundtrip exec-verify" run_batch ) >/dev/null 2>"$T/stderr.log" || rc=$?
[[ "$rc" == "1" ]] && ok "failing journal-visibility run exits 1" || bad "expected failure exit 1, got $rc"
grep -qF "===== nightly-batch START" "$T/stderr.log" && ok "stderr has batch START marker" || bad "stderr missing batch START marker"
grep -qF "[job:exec-verify] START" "$T/stderr.log" && ok "stderr has exec-verify START" || bad "stderr missing exec-verify START"
grep -qF "[job:exec-verify] FAILED rc=1" "$T/stderr.log" && ok "stderr names failed job and exit code" || bad "stderr missing named failure rc=1"
grep -qF "nightly-batch FINISHED with 1 failure(s)" "$T/stderr.log" && ok "stderr has batch failure verdict" || bad "stderr missing batch failure verdict"
finished_count=$(grep -cF "nightly-batch FINISHED with" "$T/stderr.log" || true)
[[ "$finished_count" == "1" ]] && ok "stderr has one final failure verdict (no duplicate)" || bad "stderr has $finished_count final failure verdicts (want 1)"
file_job_lines=0
missing_job_lines=0
while IFS= read -r line; do
    file_job_lines=$((file_job_lines + 1))
    grep -qF "$line" "$T/stderr.log" || missing_job_lines=$((missing_job_lines + 1))
done < <(grep -F "[job:" "$T/engine/nightly_batch.log")
[[ "$file_job_lines" -gt 0 && "$missing_job_lines" == "0" ]] && ok "every file [job:] line reaches stderr" || bad "$missing_job_lines of $file_job_lines file [job:] lines missing from stderr"
rm -rf "$T"

make_sandbox
rc=0; ( run_batch ) >/dev/null 2>"$T/stderr.log" || rc=$?
[[ "$rc" == "0" ]] && ok "clean journal-visibility run exits 0" || bad "expected clean exit 0, got $rc"
grep -qF "===== nightly-batch COMPLETE" "$T/stderr.log" && ok "stderr has batch COMPLETE marker" || bad "stderr missing batch COMPLETE marker"
grep -qE '\[job:[^]]+\] OK' "$T/stderr.log" && ok "stderr has per-job OK lines" || bad "stderr missing per-job OK lines"
rm -rf "$T"

echo "═══════════════════════════════"
echo "PASS=$PASS FAIL=$FAIL"
[[ "$FAIL" == "0" ]] && { echo "ALL PASS"; exit 0; } || { echo "FAILURES PRESENT"; exit 1; }
