#!/bin/bash
# nightly-batch.sh — Ralph nightly-batch orchestrator (issue #535, PRD docs/prd/nightly-batch-orchestration.md)
#
# PHASE 1 (this file): orchestrator skeleton. Pauses the discovery engine + its
# market-pause reconciler, runs the existing heavy daily jobs SEQUENTIALLY (the
# current single-threaded scripts/wrappers, unparallelized — Phase 2 brings the
# ~10x parallel win), then ALWAYS restarts the engine in a trap. Ships the
# contention fix immediately: the heavy jobs get a clean, engine-free box right
# after the trading-day close instead of fighting the always-on 12-worker
# coordinator (which on 2026-06-08 starved winner-refresh/exec-verify/edge-validate
# into their timeouts — zero FT verdicts accrued).
#
# THE LOAD-BEARING SAFETY PROPERTY (PRD §4.1 step 6, acceptance criterion #2):
#   ralph-engine is *always* restarted at batch end — on normal completion, on a
#   mid-batch job failure, AND on a systemd SIGTERM (TimeoutStartSec / manual
#   `systemctl stop`). This is enforced by an idempotent `restore_engine` trap on
#   EXIT + INT + TERM. Tonight a human had to remember to restart the engine; this
#   trap makes that automatic and un-forgettable.
#
# SCHEDULING (PRD §4.1): the coordinator market-pause reconciler
# (ralph-coordinator-schedule.timer, every 15 min) asserts "engine RUNNING after
# 16:15 ET". That reconciler is exactly what would restart the engine mid-batch
# and re-introduce contention — so we STOP ITS TIMER for the duration of the batch
# and re-enable it in the restore trap. We do NOT `disable` it (that would survive
# a reboot); we `stop` the timer so a crash/reboot mid-batch leaves the system in a
# self-healing state.
#
# HARDENING (matches scripts/daily-ibkr-backfill.sh + the FT wrapper canon):
#   - gotcha #81: EXIT_CODE=0 + `|| rc=$?` everywhere; NEVER `set -e` + `rc=$?`
#     (the shell aborts before the capture line — silent-failure bug class).
#   - STARTING Telegram sent BEFORE any $LOG_FILE redirect, so an unwritable log
#     dir still yields one human-visible signal.
#   - flock so an overrunning batch never overlaps the next timer fire.
#   - per-job `timeout` (generous Phase-1 caps) yields a clean 124 we can name;
#     a job timeout/failure NEVER aborts the batch — we record it and press on so
#     every job is attempted and the engine is always restored.
#   - HTML-escaped log tail in the FAILED Telegram (tracebacks contain <>& which
#     break parse_mode=HTML and would silently 400).
#
# USAGE:
#   scripts/nightly-batch.sh                 # full batch (systemd timer path)
#   DRY_RUN=1 scripts/nightly-batch.sh       # echo each job instead of running it
#   NIGHTLY_BATCH_JOBS="link-roundtrip exec-verify" scripts/nightly-batch.sh
#                                            # run only a subset (space-separated keys)
#
# This is Phase 1. Out of scope here (own PRs): Phase 2 parallelization, Phase 3
# shared backtest pass, Phase 4 deterministic-PMC + Claude forensic session,
# Phase 5 settle-confirm, Phase 6 retire the scattered timers.

set -uo pipefail

# ---------------------------------------------------------------------------
# Paths + config
# ---------------------------------------------------------------------------
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(dirname "$SCRIPT_DIR")"
ENGINE_DIR="$REPO_DIR/engine"
ENV_FILE="$ENGINE_DIR/.env"
LOG_FILE="${NIGHTLY_BATCH_LOG:-$ENGINE_DIR/nightly_batch.log}"
LOCK_FILE="${NIGHTLY_BATCH_LOCK:-/tmp/ralph-nightly-batch.lock}"
VENV_PY="${NIGHTLY_BATCH_PY:-$ENGINE_DIR/.venv/bin/python}"

DRY_RUN="${DRY_RUN:-0}"

# systemd units we pause/restore. Overridable for the stub-harness.
ENGINE_UNIT="${NIGHTLY_BATCH_ENGINE_UNIT:-ralph-engine.service}"
RECONCILER_TIMER="${NIGHTLY_BATCH_RECONCILER_TIMER:-ralph-coordinator-schedule.timer}"
SYSTEMCTL="${NIGHTLY_BATCH_SYSTEMCTL:-systemctl --user}"

# Telegram creds (loaded from engine .env; EnvironmentFile in the unit covers the
# timer path, this covers a manual shell run).
TELEGRAM_BOT_TOKEN="${TELEGRAM_BOT_TOKEN:-}"
TELEGRAM_CHAT_ID="${TELEGRAM_CHAT_ID:-}"
if [[ -f "$ENV_FILE" ]]; then
    [[ -z "$TELEGRAM_BOT_TOKEN" ]] && TELEGRAM_BOT_TOKEN=$(grep '^TELEGRAM_BOT_TOKEN=' "$ENV_FILE" | cut -d= -f2- || true)
    [[ -z "$TELEGRAM_CHAT_ID" ]] && TELEGRAM_CHAT_ID=$(grep '^TELEGRAM_CHAT_ID=' "$ENV_FILE" | cut -d= -f2- || true)
fi

ts() { date -u '+%Y-%m-%dT%H:%M:%SZ'; }

# Telegram sender — fail-safe (never aborts the batch), captures HTTP code so a
# 401/404/5xx is not a silent success (feedback_curl_silent_telegram_failure).
send_telegram() {
    local text="$1"
    [[ -z "$TELEGRAM_BOT_TOKEN" || -z "$TELEGRAM_CHAT_ID" ]] && return 0
    local code
    code=$(curl -s -o /dev/null -w '%{http_code}' \
        --max-time 15 \
        -X POST "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
        -d "chat_id=${TELEGRAM_CHAT_ID}" \
        -d "parse_mode=HTML" \
        --data-urlencode "text=${text}" 2>/dev/null || echo "000")
    if [[ "$code" != "200" ]]; then
        echo "$(ts) WARN: Telegram send returned HTTP $code" >>"$LOG_FILE" 2>/dev/null || true
    fi
}

# HTML-escape for the FAILED-tail (tracebacks break parse_mode=HTML otherwise).
html_escape() { sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'; }

# ---------------------------------------------------------------------------
# THE LOAD-BEARING TRAP — restore the engine, always, exactly once.
# ---------------------------------------------------------------------------
_restored=0
restore_engine() {
    # Idempotency guard: EXIT + a signal trap can both fire; restore must run once.
    [[ "$_restored" == "1" ]] && return 0
    _restored=1

    echo "$(ts) [restore] re-enabling reconciler timer + starting engine" >>"$LOG_FILE" 2>/dev/null || true

    if [[ "$DRY_RUN" == "1" ]]; then
        echo "$(ts) [restore] DRY_RUN: would: $SYSTEMCTL start $RECONCILER_TIMER ; $SYSTEMCTL start $ENGINE_UNIT" >>"$LOG_FILE" 2>/dev/null || true
        return 0
    fi

    # Resume the market-pause reconciler FIRST (it owns long-run engine state), then
    # force-start the engine now so the acceptance criterion (engine always up at
    # batch end) holds even if the reconciler's next tick is 15 min away. If the
    # batch somehow ran during market hours, the reconciler self-heals to paused
    # within 15 min — correct behavior.
    $SYSTEMCTL start "$RECONCILER_TIMER" 2>>"$LOG_FILE" || true
    $SYSTEMCTL start "$ENGINE_UNIT"      2>>"$LOG_FILE" || true

    echo "$(ts) [restore] done" >>"$LOG_FILE" 2>/dev/null || true
}
# EXIT covers normal end + `set -e`-less natural fall-through + a trapped-signal
# handler's own exit. The INT/TERM handlers restore then exit with the conventional
# 128+signal code; the EXIT trap's idempotency guard makes the double-fire a no-op.
trap 'restore_engine' EXIT
trap 'echo "$(ts) [signal] SIGTERM — restoring engine and aborting batch" >>"$LOG_FILE" 2>/dev/null; restore_engine; exit 143' TERM
trap 'echo "$(ts) [signal] SIGINT — restoring engine and aborting batch"  >>"$LOG_FILE" 2>/dev/null; restore_engine; exit 130' INT

# ---------------------------------------------------------------------------
# Pause the engine + reconciler for the batch.
# ---------------------------------------------------------------------------
pause_engine() {
    echo "$(ts) [pause] stopping reconciler timer + engine" >>"$LOG_FILE" 2>/dev/null || true
    if [[ "$DRY_RUN" == "1" ]]; then
        echo "$(ts) [pause] DRY_RUN: would: $SYSTEMCTL stop $RECONCILER_TIMER ; $SYSTEMCTL stop $ENGINE_UNIT" >>"$LOG_FILE" 2>/dev/null || true
        return 0
    fi
    # Stop the reconciler TIMER first so it cannot restart the engine mid-batch.
    $SYSTEMCTL stop "$RECONCILER_TIMER" 2>>"$LOG_FILE" || true
    $SYSTEMCTL stop "$ENGINE_UNIT"      2>>"$LOG_FILE" || true
}

# ---------------------------------------------------------------------------
# Job table — key | label | timeout(s) | command. Phase 1 reuses the EXISTING
# proven wrappers/scripts (each carries its own flock + hardening). DAG order
# per PRD §4.2: fresh bars -> P2 chain (link -> exec-verify -> archetype) ->
# P1 edge -> winner-refresh. (PMC deterministic + Claude session = Phase 4.)
# ---------------------------------------------------------------------------
# Default job set (space-separated keys), overridable via NIGHTLY_BATCH_JOBS.
JOBS_DEFAULT="ibkr-backfill link-roundtrip exec-verify archetype-verify edge-validate winner-refresh"
JOBS="${NIGHTLY_BATCH_JOBS:-$JOBS_DEFAULT}"

job_label() {
    case "$1" in
        ibkr-backfill)    echo "IBKR backfill (fresh stitched bars)";;
        link-roundtrip)   echo "Round-trip fill linker (P2 input)";;
        exec-verify)      echo "Execution-verify P2 (T0/T1/T2 verdicts)";;
        archetype-verify) echo "Archetype shadow fidelity";;
        edge-validate)    echo "Edge-validate P1 (OOS rescore)";;
        winner-refresh)   echo "Winner-score refresh";;
        *)                echo "$1";;
    esac
}
job_timeout() {
    case "$1" in
        ibkr-backfill)    echo 1800;;   # ~16 min wall, 30 min cap
        link-roundtrip)   echo 900;;    # ~46 s, 15 min cap
        exec-verify)      echo 3600;;   # ~49 min wall single-thread, 60 min cap
        archetype-verify) echo 600;;    # ~2 min, 10 min cap
        edge-validate)    echo 3600;;   # ~40 min wall single-thread, 60 min cap
        winner-refresh)   echo 5400;;   # ~60 min wall single-thread, 90 min cap
        *)                echo 1800;;
    esac
}
job_command() {
    case "$1" in
        ibkr-backfill)    echo "bash $SCRIPT_DIR/daily-ibkr-backfill.sh";;
        link-roundtrip)   echo "bash $SCRIPT_DIR/link-roundtrip-wrapper.sh";;
        exec-verify)      echo "bash $SCRIPT_DIR/execution-verify-wrapper.sh";;
        archetype-verify) echo "bash $SCRIPT_DIR/archetype-verify-wrapper.sh";;
        edge-validate)    echo "bash $SCRIPT_DIR/edge-validate-wrapper.sh";;
        winner-refresh)   echo "$VENV_PY $SCRIPT_DIR/refresh_winner_scores.py --live --trigger weekly";;
        *)                echo "";;
    esac
}

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
main() {
    local batch_start batch_ts
    batch_ts="$(ts)"
    batch_start=$(date +%s)

    # STARTING signal BEFORE any redirect (gotcha #81) so an unwritable log dir
    # still produces one human-visible heartbeat.
    send_telegram "🌙 <b>Nightly batch STARTING</b> ${batch_ts}%0AJobs: ${JOBS}"
    echo "$(ts) ===== nightly-batch START (jobs: $JOBS) =====" >>"$LOG_FILE" 2>/dev/null || true

    pause_engine

    local failures=0
    local summary=""
    local key label cmd to rc job_start job_end dur tail

    for key in $JOBS; do
        label="$(job_label "$key")"
        cmd="$(job_command "$key")"
        to="$(job_timeout "$key")"
        if [[ -z "$cmd" ]]; then
            echo "$(ts) [job:$key] UNKNOWN job key — skipping" >>"$LOG_FILE" 2>/dev/null || true
            summary="${summary}%0A❔ ${label} — unknown key (skipped)"
            continue
        fi

        echo "$(ts) [job:$key] START ($label) timeout=${to}s" >>"$LOG_FILE" 2>/dev/null || true
        job_start=$(date +%s)
        rc=0

        if [[ "$DRY_RUN" == "1" ]]; then
            echo "$(ts) [job:$key] DRY_RUN: would run: timeout ${to} ${cmd}" >>"$LOG_FILE" 2>/dev/null || true
        else
            # A job failure/timeout MUST NOT abort the batch (set -e is off, and we
            # capture rc) — every job is attempted and the engine is always restored.
            timeout "${to}" bash -c "$cmd" >>"$LOG_FILE" 2>&1 || rc=$?
        fi

        job_end=$(date +%s)
        dur=$((job_end - job_start))

        if [[ "$rc" == "0" ]]; then
            echo "$(ts) [job:$key] OK (${dur}s)" >>"$LOG_FILE" 2>/dev/null || true
            summary="${summary}%0A✅ ${label} (${dur}s)"
        elif [[ "$rc" == "124" ]]; then
            failures=$((failures + 1))
            echo "$(ts) [job:$key] TIMEOUT after ${to}s (rc=124)" >>"$LOG_FILE" 2>/dev/null || true
            summary="${summary}%0A⏱️ ${label} — TIMEOUT (${to}s cap)"
        else
            failures=$((failures + 1))
            echo "$(ts) [job:$key] FAILED rc=$rc (${dur}s)" >>"$LOG_FILE" 2>/dev/null || true
            summary="${summary}%0A❌ ${label} — FAILED (rc=$rc)"
        fi
    done

    local total_dur=$(( $(date +%s) - batch_start ))

    # restore_engine runs via the EXIT trap; report the batch result. We send the
    # COMPLETED/FAILED Telegram here (before the trap's own restore log) and trust
    # the trap to bring discovery back.
    if [[ "$failures" -eq 0 ]]; then
        echo "$(ts) ===== nightly-batch COMPLETE (all jobs ok, ${total_dur}s) =====" >>"$LOG_FILE" 2>/dev/null || true
        send_telegram "🌙 <b>Nightly batch COMPLETE</b> (${total_dur}s)${summary}%0A%0A🟢 Discovery engine restoring…"
    else
        tail=$(tail -n 25 "$LOG_FILE" 2>/dev/null | html_escape || true)
        echo "$(ts) ===== nightly-batch FINISHED with $failures failure(s) (${total_dur}s) =====" >>"$LOG_FILE" 2>/dev/null || true
        send_telegram "🚨 <b>Nightly batch FINISHED with ${failures} failure(s)</b> (${total_dur}s)${summary}%0A%0A<pre>${tail}</pre>%0A🟢 Discovery engine restoring…"
    fi

    # Non-zero exit on failures so systemd marks the unit failed (observable), but
    # the EXIT trap has already guaranteed the engine restart.
    [[ "$failures" -eq 0 ]] || return 1
    return 0
}

# flock: never overlap the next timer fire. Released when fd 9 closes on exit.
exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    echo "$(ts) SKIPPED: another nightly-batch is already running (lock: $LOCK_FILE)" >>"$LOG_FILE" 2>/dev/null || true
    # No engine state was touched yet — safe to exit without restore. Disarm the
    # EXIT trap so we don't spuriously start the engine the other run is managing.
    trap - EXIT INT TERM
    exit 0
fi

main
exit $?
