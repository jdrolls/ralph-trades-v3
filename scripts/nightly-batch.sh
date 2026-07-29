#!/bin/bash
# nightly-batch.sh — Ralph nightly-batch orchestrator (issue #535, PRD docs/prd/nightly-batch-orchestration.md)
#
# PHASE 1 (this file): orchestrator skeleton. Pauses the discovery engine + its
# market-pause reconciler, runs the existing heavy daily jobs SEQUENTIALLY (the
# current single-threaded scripts/wrappers, unparallelized — Phase 2 brings the
# ~10x parallel win), then ALWAYS restarts the engine. Ships the contention fix
# immediately: the heavy jobs get a clean, engine-free box right after the
# trading-day close instead of fighting the always-on 12-worker coordinator
# (which on 2026-06-08 starved winner-refresh/exec-verify/edge-validate into
# their timeouts — zero FT verdicts accrued).
#
# ─── INSTALL: THIS IS A systemd *USER* UNIT ──────────────────────────────────
# It drives `ralph-engine.service` + `ralph-coordinator-schedule.timer`, which
# are USER units (`systemctl --user`, CLAUDE.md gotcha #2). The unit files in
# scripts/systemd/ MUST be installed to ~/.config/systemd/user/ and managed with
# `systemctl --user`, NEVER /etc/systemd/system (a root/system install has no
# user bus → every `systemctl --user` call fails). The `preflight_user_bus` check
# below fails LOUD-AND-FAST if this is mis-installed, so a wrong install can never
# become a silent pause/restore no-op (Forge audit CRITICAL-1, PR #536).
#
# ─── THE LOAD-BEARING SAFETY PROPERTY ────────────────────────────────────────
# (PRD §4.1 step 6, acceptance criterion #2): ralph-engine is *always* restarted
# at batch end AND the restart is VERIFIED — on normal completion, a mid-batch
# job failure, a job timeout, AND a systemd SIGTERM. Enforced by:
#   - an idempotent `restore_engine` trap on EXIT + INT + TERM;
#   - jobs run in the BACKGROUND with an interruptible `wait`, so a SIGTERM fires
#     the trap PROMPTLY (a foreground 60-min job would defer the trap past
#     systemd's SIGKILL budget → engine left down: PR #536 review CRITICAL);
#   - restore VERIFIES the engine came up (`is-active`) and fires a distinct LOUD
#     alarm + ground-truth final Telegram if it did NOT (a swallowed restore
#     failure was the #1 silent-failure finding: green message, dead discovery).
#
# ─── SCHEDULING ──────────────────────────────────────────────────────────────
# The reconciler (ralph-coordinator-schedule.timer, every 15 min) asserts "engine
# RUNNING after 16:15 ET" — it is exactly what would restart the engine mid-batch.
# We STOP ITS TIMER *and* any in-flight reconciler .service tick for the batch,
# then re-assert the engine stayed down (a tick that raced us is corrected). We
# re-enable the timer in the restore trap. We `stop` (not `disable`) so a
# crash/reboot mid-batch self-heals. A `Persistent=true` catch-up that fires at a
# wrong time (e.g. mid-market-hours after a reboot) is guarded by `should_run_now`
# so the batch never force-starts the engine during the session.
#
# ─── KNOWN PHASE-1 SOAK LIMITATION (benign; Phase 2 + Phase 6 remove it) ──────
# The legacy per-job timers stay enabled during the ≥3-session soak. They fire at
# 22:30–23:55 UTC; this batch fires at 14:05 MT (20:05/21:05 UTC) and each job
# finishes well before its legacy timer, so a shared-lockfile flock-skip is
# near-theoretical (the orchestrator releases each job's lock ~1.5 h before that
# job's legacy timer). winner-refresh's legacy timer is 11:00 UTC (9 h away). If a
# flock-skip DID occur, the legacy timer still runs the job that night — idempotent.
# Phase 2 shrinks the batch to ~15–20 min (finishes ~20:25 UTC, zero overlap);
# Phase 6 retires the legacy timers entirely. We deliberately do NOT stop the
# legacy timers here: they are Persistent=true, so stopping them mid-window would
# trigger an immediate catch-up burst at restore — worse than the benign overlap.
#
# ─── HARDENING (matches scripts/daily-ibkr-backfill.sh + the FT wrapper canon) ─
#   - gotcha #81: NO `set -e`; `rc=0; cmd || rc=$?` everywhere.
#   - Routine lifecycle states are log-only; failures/degradation stay loud.
#   - flock so an overrunning batch never overlaps the next timer fire.
#   - per-job `timeout` (generous Phase-1 caps) → a clean 124 we name; a job
#     timeout/failure NEVER aborts the batch (every job attempted, engine restored).
#   - HTML-escaped FAILED tail (with a fallback if the log is unreadable).
#   - Telegram HTTP-code-checked; WARN + alarms ALSO echo to stderr (the systemd
#     journal is the operator's second channel when Telegram itself is down).
#
# USAGE:
#   scripts/nightly-batch.sh                 # full batch (systemd timer path)
#   DRY_RUN=1 scripts/nightly-batch.sh       # echo each action instead of running it
#   NIGHTLY_BATCH_JOBS="link-roundtrip exec-verify" scripts/nightly-batch.sh   # subset
#
# Out of scope (own PRs): Phase 2 parallelization, Phase 3 shared backtest, Phase 4
# deterministic-PMC + Claude session, Phase 5 settle-confirm, Phase 6 retire timers.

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
RECONCILER_SERVICE="${NIGHTLY_BATCH_RECONCILER_SERVICE:-ralph-coordinator-schedule.service}"
SYSTEMCTL="${NIGHTLY_BATCH_SYSTEMCTL:-systemctl --user}"

# Jobs whose per-job TIMEOUT (rc=124) is an EXPECTED partial-progress outcome, NOT a
# batch failure. edge-validate drains a large OOS-rescore backlog and banks chunked
# progress each night (#544); it is DESIGNED to run to the cap until the backlog
# clears. session-grid (#598) is the same shape: it drains the multi-day session-grid
# re-score backlog (~16k winners), banking per-winner SAVEPOINT chunks, and is resumable
# (its default cohort = winners never scored OR scored under an older grid vintage), so a
# clean 124 is partial progress that resumes the next night. A clean 124 here must NOT
# mark the batch FAILED — that fired a nightly false-alarm Telegram AND blocked Phase 6's
# "proven session" count (#535). A NON-124 failure (a real crash) from these jobs is
# STILL a failure. Space-separated; override via NIGHTLY_BATCH_PARTIAL_OK_JOBS.
PARTIAL_OK_ON_TIMEOUT="${NIGHTLY_BATCH_PARTIAL_OK_JOBS:-edge-validate session-grid}"

# Best-effort jobs (#759). The post-market audit is a fidelity
# REPORT, not a gate — a timeout/failure there means "the audit could not RUN today",
# NOT "a live trade diverged" (a real Category-F finding still exits the wrapper 0 and
# surfaces via the verdict line). It must be surfaced LOUDLY (a dedicated 🚨 Telegram
# alarm + a result=error audit-runs.jsonl row), but it must NOT flip the whole batch
# service to status=1/FAILURE: the engine is already restored by the trap and every
# other job succeeded. Decoupling here stops a contended-day audit miss from cascading
# the batch to FAILURE (the 2026-06-22 incident — issue acceptance criterion: "an audit
# timeout should not necessarily flip the batch service to FAILURE"). Space-separated;
# overridable via NIGHTLY_BATCH_BEST_EFFORT_JOBS. #821: it now runs independently
# on ralph-live via ralph-post-market-audit.timer, so discovery defaults to none.
BEST_EFFORT_JOBS="${NIGHTLY_BATCH_BEST_EFFORT_JOBS:-}"

# Grace between SIGTERM and SIGKILL when reaping a timed-out job's process group (#548)
# and when `timeout --kill-after` escalates on its own direct child.
JOB_KILL_GRACE="${NIGHTLY_BATCH_JOB_KILL_GRACE:-30}"

# Telegram creds (from engine .env; EnvironmentFile in the unit covers the timer path).
TELEGRAM_BOT_TOKEN="${TELEGRAM_BOT_TOKEN:-}"
TELEGRAM_CHAT_ID="${TELEGRAM_CHAT_ID:-}"
if [[ -f "$ENV_FILE" ]]; then
    [[ -z "$TELEGRAM_BOT_TOKEN" ]] && TELEGRAM_BOT_TOKEN=$(grep '^TELEGRAM_BOT_TOKEN=' "$ENV_FILE" | cut -d= -f2- || true)
    [[ -z "$TELEGRAM_CHAT_ID" ]] && TELEGRAM_CHAT_ID=$(grep '^TELEGRAM_CHAT_ID=' "$ENV_FILE" | cut -d= -f2- || true)
fi
if [[ -z "$TELEGRAM_BOT_TOKEN" || -z "$TELEGRAM_CHAT_ID" ]]; then
    # L1: creds-absent must not be silent — the journal still records it.
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') WARN: Telegram creds absent — batch will run WITHOUT Telegram output" >&2
fi

# Track the currently-running job so a signal handler can kill it promptly.
CURRENT_JOB_PID=""

ts() { date -u '+%Y-%m-%dT%H:%M:%SZ'; }
# #1222: every logline goes to $LOG_FILE **and** stderr. systemd captures stderr into the
# journal, so a failing run now names the failed job and its exit code there — before this,
# all diagnostics were file-only and the journal held nothing but systemd's own
# "status=1/FAILURE" line (4 failures in 6 runs, Jul 15-21, zero journal diagnosis).
# The stderr write is INDEPENDENT of the file write: if $LOG_FILE is unwritable the journal
# copy must still land.
logline() {
    local line="$(ts) $*"
    echo "$line" >>"$LOG_FILE" 2>/dev/null || true
    # `|| true` preserves the old one-liner's contract: logline ALWAYS returns 0, so it
    # can never become the return status of a caller whose last statement it is (e.g.
    # restore_engine's success branch) if stderr is ever a closed pipe.
    echo "$line" >&2 || true
}

# Telegram sender — fail-safe. Delivery failures also echo to stderr so the
# systemd journal records them; missing credentials retain the legacy no-op.
send_telegram() {
    local text="$1"
    local type="nightly_batch_notification"
    local severity="INFO"

    case "$text" in
        *"nightly-batch ABORTED"*)
            type="nightly_batch_preflight_aborted"; severity="CRITICAL" ;;
        *"could NOT restore the discovery engine"*)
            type="nightly_batch_engine_restore_failure"; severity="CRITICAL" ;;
        *"could not stop the discovery engine"*)
            type="nightly_batch_engine_pause_failure"; severity="WARNING" ;;
        *"engine crept back up"*)
            type="nightly_batch_engine_restarted"; severity="WARNING" ;;
        *"Post-market audit findings"*)
            type="nightly_batch_post_market_audit_findings"; severity="WARNING" ;;
        *"Post-market audit verdict unavailable"*)
            type="nightly_batch_post_market_audit_verdict_unavailable"; severity="WARNING" ;;
        *"Post-market audit "*TIMEOUT*)
            type="nightly_batch_post_market_audit_timeout"; severity="CRITICAL" ;;
        *"Nightly batch DEGRADED"*)
            type="nightly_batch_degraded"; severity="WARNING" ;;
        *"Nightly batch FINISHED with"*)
            type="nightly_batch_failed"; severity="CRITICAL" ;;
    esac

    if ! TELEGRAM_BOT_TOKEN="$TELEGRAM_BOT_TOKEN" TELEGRAM_CHAT_ID="$TELEGRAM_CHAT_ID" \
        "$SCRIPT_DIR/notify.sh" --type "$type" --subject "ralph_engine" \
        --severity "$severity" --source "scripts/nightly-batch.sh" \
        --message "$text" --parse-mode HTML --timeout 15 \
        --silent-on-missing-creds; then
        logline "WARN: Telegram send not delivered"
    fi
}

# HTML-escape for the FAILED-tail (tracebacks break parse_mode=HTML otherwise).
html_escape() { sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'; }

# is-active check that works with the real `systemctl --user` AND the harness stub.
engine_is_active() { $SYSTEMCTL is-active "$ENGINE_UNIT" 2>/dev/null | grep -qx active; }

# ---------------------------------------------------------------------------
# Preflight: the systemd USER bus must be reachable, or every pause/restore
# `systemctl --user` call is a silent no-op (Forge CRITICAL-1). Fail LOUD + FAST
# BEFORE touching any state. `show` returns non-zero / errors when there is no
# user bus (e.g. a root/system mis-install).
# ---------------------------------------------------------------------------
preflight_user_bus() {
    [[ "$DRY_RUN" == "1" ]] && return 0
    # `systemctl show` returns exit 0 even for a not-found unit / no reachable bus
    # (proven on dora systemd 255 — Forge audit), so the EXIT CODE is not a guard.
    # Assert the VALUE: LoadState=loaded proves both that the user bus is reachable
    # AND that the engine unit actually exists in THIS manager (a system/root
    # mis-install or a missing unit yields "not-found" or empty → abort).
    local loadstate
    loadstate=$($SYSTEMCTL show "$ENGINE_UNIT" --property=LoadState --value 2>/dev/null || true)
    if [[ "$loadstate" != "loaded" ]]; then
        local msg="🆘 <b>nightly-batch ABORTED — cannot manage $ENGINE_UNIT</b>%0ALoadState='${loadstate:-<empty>}' (need 'loaded'). The systemd user bus is unreachable or the unit is not installed here. This MUST be a --user unit (~/.config/systemd/user/), not system-level. NO state was touched."
        send_telegram "$msg"
        logline "FATAL preflight: '$SYSTEMCTL show $ENGINE_UNIT' LoadState='${loadstate:-<empty>}' (need loaded) — wrong/incomplete install. Aborting before any state change."
        return 1
    fi
    return 0
}

# ---------------------------------------------------------------------------
# Window guard: a Persistent=true catch-up (or a manual misfire) must NOT run the
# batch + force-start the engine during market hours (Forge HIGH-2). Run only on a
# weekday at/after the 16:00 ET cash close. The normal 14:05 MT (16:05 ET) fire
# passes; a pre-close or weekend/overnight catch-up is a safe no-op (the reconciler
# keeps managing the engine). Time inputs are overridable for the stub-harness.
# ---------------------------------------------------------------------------
should_run_now() {
    local dow hhmm
    dow="${NIGHTLY_BATCH_ET_DOW:-$(TZ=America/New_York date +%u)}"     # 1=Mon..7=Sun
    hhmm="${NIGHTLY_BATCH_ET_HHMM:-$(TZ=America/New_York date +%H%M)}"
    hhmm=$((10#$hhmm))
    if [[ "$dow" -ge 1 && "$dow" -le 5 && "$hhmm" -ge 1600 ]]; then
        return 0
    fi
    return 1
}

# ---------------------------------------------------------------------------
# THE LOAD-BEARING TRAP — restore the engine, always, exactly once, VERIFIED.
# ---------------------------------------------------------------------------
_restored=0
restore_engine() {
    [[ "$_restored" == "1" ]] && return 0   # idempotency: EXIT + signal both fire
    _restored=1

    logline "[restore] re-enabling reconciler timer + starting engine"

    if [[ "$DRY_RUN" == "1" ]]; then
        logline "[restore] DRY_RUN: would: $SYSTEMCTL start $RECONCILER_TIMER ; $SYSTEMCTL start $ENGINE_UNIT"
        return 0
    fi

    # Resume the market-pause reconciler, then force-start the engine now so the
    # acceptance criterion holds even if the reconciler's next tick is 15 min away.
    local rec_rc=0 eng_rc=0
    $SYSTEMCTL start "$RECONCILER_TIMER" 2>>"$LOG_FILE" || rec_rc=$?
    $SYSTEMCTL start "$ENGINE_UNIT"      2>>"$LOG_FILE" || eng_rc=$?

    # VERIFY the engine actually came up — `start` can return 0 yet the unit fail
    # seconds later, and a swallowed failure here is the worst silent failure
    # (no discovery overnight, green message). Re-check is-active; alarm if down.
    if engine_is_active; then
        logline "[restore] engine confirmed active (reconciler start rc=$rec_rc)"
        logline "Discovery engine restored — nightly batch done, discovery resumed"
    else
        logline "[restore] FATAL: engine NOT active after start (eng rc=$eng_rc, reconciler rc=$rec_rc)"
        send_telegram "🆘 <b>CRITICAL: nightly-batch could NOT restore the discovery engine</b> (start rc=$eng_rc). Discovery is DOWN — manual fix: <code>systemctl --user start $ENGINE_UNIT</code>"
    fi
}

# Signal handlers: kill the in-flight job FIRST (so it cannot keep mutating state
# after we restore), then restore, then exit. Because jobs run in the background
# with an interruptible `wait`, the trap fires promptly (no foreground-job defer).
on_signal() {
    local signame="$1" code="$2"
    logline "[signal] $signame — killing current job group (pid ${CURRENT_JOB_PID:-none}), restoring engine, aborting batch"
    if [[ -n "${CURRENT_JOB_PID:-}" ]]; then
        # Kill the WHOLE process group, not just the leader, so the job's wrapper
        # AND its orphaned grandchild scorer workers die together (#548).
        kill_job_group "$CURRENT_JOB_PID"
    fi
    restore_engine
    exit "$code"
}
trap 'restore_engine' EXIT
trap 'on_signal SIGTERM 143' TERM
trap 'on_signal SIGINT 130' INT

# ---------------------------------------------------------------------------
# Pause the engine + reconciler for the batch (verified).
# ---------------------------------------------------------------------------
pause_engine() {
    logline "[pause] stopping reconciler timer + in-flight tick + engine"
    if [[ "$DRY_RUN" == "1" ]]; then
        logline "[pause] DRY_RUN: would: $SYSTEMCTL stop $RECONCILER_TIMER ; $SYSTEMCTL stop $RECONCILER_SERVICE ; $SYSTEMCTL stop $ENGINE_UNIT"
        return 0
    fi
    # Stop the reconciler TIMER (no future ticks) AND any in-flight .service tick
    # (a tick already running would assert "engine RUNNING" and restart it
    # mid-batch — C2 race). Then stop the engine.
    $SYSTEMCTL stop "$RECONCILER_TIMER"   2>>"$LOG_FILE" || true
    $SYSTEMCTL stop "$RECONCILER_SERVICE" 2>>"$LOG_FILE" || true
    $SYSTEMCTL stop "$ENGINE_UNIT"        2>>"$LOG_FILE" || true

    # Re-assert the engine actually went down. If a reconciler tick raced it back
    # up (C2) — or the stop itself failed (pr-test #3) — stop again and, if it is
    # STILL up, alarm: running the batch against the live 12-worker coordinator
    # silently defeats the whole purpose.
    if engine_is_active; then
        logline "[pause] engine still active after stop — racing reconciler or failed stop; stopping again"
        $SYSTEMCTL stop "$ENGINE_UNIT" 2>>"$LOG_FILE" || true
        if engine_is_active; then
            logline "[pause] WARN: engine STILL active — batch will run in contention"
            send_telegram "⚠️ <b>nightly-batch: could not stop the discovery engine</b> — running in contention (jobs may starve as on 2026-06-08)."
        fi
    fi
}

# ---------------------------------------------------------------------------
# Re-assert the engine stayed paused for THIS job (#759 — the PRIMARY fix).
# pause_engine runs ONCE at batch start, but the batch can run for >1h before the
# contention-sensitive jobs — especially the FINAL post-market-audit. If anything
# brought the engine back up mid-batch (a manual start, a reboot + Persistent
# catch-up, a health-check restart), the heavy jobs run in contention exactly as on
# 2026-06-22, where the engine was active (14 coordinators, load avg 38) and the
# audit ~doubled past its cap. This is a CHEAP is-active probe before each job; it
# only acts (re-stop + verify + WARN) if the engine actually crept back, and is a
# no-op in the common case (engine already down). Guarantees the clean window holds
# for every job, not just the earlier heavy ones (the #535 pause covered the start,
# not each step). Reuses the same verified-stop discipline as pause_engine.
# ---------------------------------------------------------------------------
reassert_engine_paused() {
    local key="$1"
    [[ "$DRY_RUN" == "1" ]] && return 0
    engine_is_active || return 0   # already paused → no-op (the common path)
    logline "[pause:$key] engine ACTIVE again before this job — re-pausing to hold the clean window"
    $SYSTEMCTL stop "$ENGINE_UNIT" 2>>"$LOG_FILE" || true
    if engine_is_active; then
        logline "[pause:$key] WARN: engine STILL active after re-stop — '$key' runs in contention"
        send_telegram "⚠️ <b>nightly-batch: engine crept back up before ${key}</b> — re-pause failed; this job runs in contention (as on 2026-06-22)."
    fi
}

# ---------------------------------------------------------------------------
# Job table — key | label | timeout(s) | command. Phase 1 reuses the EXISTING
# proven wrappers/scripts. DAG order per PRD §4.2.
# ---------------------------------------------------------------------------
# #821: post-market audit runs on ralph-live via ralph-post-market-audit.timer;
# retain its case arms so an explicit NIGHTLY_BATCH_JOBS override can re-enable it.
# #535: ibkr-backfill is NOT in the default set. This batch runs on ralph-discovery
# (engine box), but post the dora-split the IB Gateway lives on ralph-live, so the
# in-batch backfill hit "IB Gateway not reachable — aborting" (rc=1, ~2s) on EVERY
# weeknight run — the sole failure that flipped the whole batch to status=1/FAILURE
# (false nightly alarm + it blocked Phase 6's "proven session" count). The real
# daily bar refresh runs on ralph-live via ralph-daily-ibkr-backfill.timer
# (22:30 UTC, verified green), so dropping it here loses no data. Its case arms are
# retained so an explicit NIGHTLY_BATCH_JOBS override can re-enable it on a box that
# does reach the gateway.
JOBS_DEFAULT="link-roundtrip exec-verify l3-monitor archetype-verify edge-validate winner-refresh session-grid"
JOBS="${NIGHTLY_BATCH_JOBS:-$JOBS_DEFAULT}"

job_label() {
    case "$1" in
        ibkr-backfill)    echo "IBKR backfill (fresh stitched bars)";;
        link-roundtrip)   echo "Round-trip fill linker (P2 input)";;
        exec-verify)      echo "Execution-verify P2 (T0/T1/T2 verdicts)";;
        l3-monitor)       echo "L3 post-promotion fidelity monitor (#725)";;
        archetype-verify) echo "Archetype fidelity inheritance";;
        edge-validate)    echo "Edge-validate P1 (OOS rescore)";;
        session-grid)     echo "Session-grid score (#598 re-rank research)";;
        winner-refresh)   echo "Winner-score refresh";;
        post-market-audit) echo "Post-market audit (deterministic)";;
        *)                echo "$1";;
    esac
}
# Jobs in PARTIAL_OK_ON_TIMEOUT treat a clean rc=124 as partial progress, not failure.
job_partial_ok_on_timeout() {
    case " $PARTIAL_OK_ON_TIMEOUT " in
        *" $1 "*) return 0 ;;
        *)        return 1 ;;
    esac
}
# Jobs in BEST_EFFORT_JOBS: a NON-zero exit is surfaced loudly but does NOT fail the
# batch (#759). See the BEST_EFFORT_JOBS comment above for the rationale.
job_best_effort() {
    case " $BEST_EFFORT_JOBS " in
        *" $1 "*) return 0 ;;
        *)        return 1 ;;
    esac
}
# Per-run progress-sentinel file for partial-OK jobs that emit one (#573). The job's
# scorer writes the count of work-units it has COMMITTED this run here; the rc=124
# classifier reads it to tell a healthy backlog-drain (count>0 → PARTIAL) from a
# WEDGED run (count==0 → escalate). EMPTY ⇒ the job has no sentinel ⇒ the classifier
# keeps the legacy "any clean 124 = PARTIAL" behavior (no regression — e.g. session-grid
# until it grows its own sentinel). The default path is honored by edge-validate-wrapper.sh
# via `${EDGE_VALIDATE_PROGRESS_FILE:-...}`, and exported below so the python child writes
# EXACTLY the path this function reads (producer-path == consumer-path).
job_progress_file() {
    case "$1" in
        edge-validate) echo "${EDGE_VALIDATE_PROGRESS_FILE:-$ENGINE_DIR/.edge_validate_progress}";;
        *)             echo "";;
    esac
}
job_timeout() {
    # Single knob to shrink every cap for the stub-harness process-group reap test (#548).
    if [[ -n "${NIGHTLY_BATCH_JOB_TIMEOUT_OVERRIDE:-}" ]]; then
        echo "$NIGHTLY_BATCH_JOB_TIMEOUT_OVERRIDE"; return
    fi
    case "$1" in
        ibkr-backfill)    echo 1800;;
        link-roundtrip)   echo 900;;
        # Outer cap = inner scorer budget (3600) + ~300s grace, so the wrapper's
        # inner `timeout` self-times-out CLEANLY first (writes its 124 alert) and the
        # scorer keeps its FULL 3600 budget — no implicit haircut (Forge MED). The
        # process-group reap is the backstop if the outer ever has to fire.
        exec-verify)      echo 3900;;
        # Outer cap = inner L3_MONITOR_TIMEOUT (1500, set in job_command) + ~300s grace.
        l3-monitor)       echo 1800;;
        archetype-verify) echo 600;;
        edge-validate)    echo 3900;;
        # Bounded incremental nightly drain of the #598 session-grid re-score backlog
        # (multi-day, ~16k winners). OUTER cap 1800 = inner SESSION_GRID_TIMEOUT (1500,
        # set in job_command) + ~300s grace, so the wrapper's inner `timeout` self-times-
        # out CLEANLY first → a clean 124 the batch classifies PARTIAL (banks committed
        # SAVEPOINT chunks, resumes next night). Modest vs edge-validate's 3900 — keeps the
        # research re-rank from dominating the batch envelope. The process-group reap backs it.
        session-grid)     echo 1800;;
        winner-refresh)   echo 5400;;
        # Raised 1800→2700 (#759). The audit's INTRINSIC runtime is ~18.5 min at the
        # current ~35-strategy count; on 2026-06-22 a contended box (engine creep + a
        # heavy 181-trade day) ~doubled it past the 30-min cap → killed, no verdict, and
        # the timeout cascaded the whole batch to status=1/FAILURE. 2700 (45 min) ≈ 2.4×
        # the clean runtime — headroom for strategy growth + residual load, and would have
        # survived that contended ~29-min run with margin. The reassert_engine_paused call
        # below is the PRIMARY fix (keeps the audit near 18.5 min); this is the safety net.
        post-market-audit) echo 2700;;
        *)                echo 1800;;
    esac
}
job_command() {
    case "$1" in
        ibkr-backfill)    echo "bash $SCRIPT_DIR/daily-ibkr-backfill.sh";;
        link-roundtrip)   echo "bash $SCRIPT_DIR/link-roundtrip-wrapper.sh";;
        # --workers parallelizes scorer compute. Safe here: the batch pauses ralph-engine
        # so the cores are free and the run lands in the post-close window. The scorers
        # cap eff at os.cpu_count and --workers 1 stays byte-identical; wrappers default
        # to 1 OUTSIDE the batch.
        # Pin the wrapper's INNER `timeout` to the scorer's full 3600 budget, BELOW
        # the 3900 OUTER cap (job_timeout) — so the inner self-times-out cleanly
        # (writes its own 124 alert, returns 124) ~300s BEFORE the outer kill, with
        # NO budget haircut (Forge MED). Fixes #548's original inner 7200 / outer
        # 3600 inversion (outer always killed → orphaned grandchild python). The
        # run_one_job process-group reap is the backstop for any ProcessPool workers
        # the inner timeout's python-death still leaves behind.
        exec-verify)      echo "EXECUTION_VERIFY_WORKERS=${EXECUTION_VERIFY_WORKERS:-8} EXECUTION_VERIFY_TIMEOUT=${EXECUTION_VERIFY_TIMEOUT:-3600} bash $SCRIPT_DIR/execution-verify-wrapper.sh";;
        # #725/#1074: config-driven L3 demotion; wrapper preserves explicit FALSE emergency opt-out.
        l3-monitor)       echo "L3_MONITOR_WORKERS=${L3_MONITOR_WORKERS:-8} L3_MONITOR_TIMEOUT=${L3_MONITOR_TIMEOUT:-1500} bash $SCRIPT_DIR/l3-monitor-wrapper.sh";;
        archetype-verify) echo "bash $SCRIPT_DIR/archetype-verify-wrapper.sh";;
        edge-validate)    echo "EDGE_VALIDATE_WORKERS=${EDGE_VALIDATE_WORKERS:-8} EDGE_VALIDATE_TIMEOUT=${EDGE_VALIDATE_TIMEOUT:-3600} bash $SCRIPT_DIR/edge-validate-wrapper.sh";;
        # --workers parallelizes the score compute (#535 Phase 2 / #538). Safe here:
        # the batch pauses ralph-engine for its duration, so the cores are free, and
        # the run lands in the post-close window (futures near the daily halt → the
        # live executor is mostly idle). refresh_winner_scores caps eff at os.cpu_count
        # and --workers 1 stays byte-identical. Override via WINNER_REFRESH_WORKERS.
        winner-refresh)   echo "$VENV_PY $SCRIPT_DIR/refresh_winner_scores.py --seated --trigger weekly --workers ${WINNER_REFRESH_WORKERS:-8}";;
        # #598 session-grid scorer — RE-RANK RESEARCH ONLY (writes additive winners.best_session
        # columns no picker/executor reads). WRAPPED (not inlined) because the scorer prints
        # "🚨 ALARM"/"🚨 persist anomaly" but ALWAYS exits 0 — the wrapper greps for 🚨 and pages
        # even at exit 0 (silent-failure shield, same role as edge-validate-wrapper). Inner
        # SESSION_GRID_TIMEOUT (1500) < the OUTER job_timeout (1800) so the inner self-times-out
        # cleanly → a clean 124 the batch classifies PARTIAL (banks SAVEPOINT chunks, resumes next
        # night). #613: --workers parallelizes the per-winner backtest compute — safe here because
        # the batch pauses ralph-engine so the cores are free; the scorer caps eff at os.cpu_count,
        # --workers 1 stays byte-identical, and the run_one_job process-group reap is the backstop
        # for any ProcessPool workers the inner timeout's python-death leaves behind (same as
        # edge-validate/winner-refresh). No --rescore: the default cohort is the un-scored /
        # stale-vintage fleet, drained oldest-first + resumably.
        session-grid)     echo "SESSION_GRID_WORKERS=${SESSION_GRID_WORKERS:-16} SESSION_GRID_TIMEOUT=${SESSION_GRID_TIMEOUT:-1500} SESSION_GRID_CHUNK_SIZE=${SESSION_GRID_CHUNK_SIZE:-50} bash $SCRIPT_DIR/session-grid-score-wrapper.sh";;
        post-market-audit) echo "bash $SCRIPT_DIR/post-market-audit-wrapper.sh";;
        *)                echo "";;
    esac
}

# Run one job in the BACKGROUND and wait on it, so the SIGTERM/SIGINT trap is not
# deferred behind a 60-min foreground command (PR #536 review CRITICAL). Returns
# the job's exit code (124 on timeout). On a trapped signal, `wait` is interrupted
# and on_signal runs (killing CURRENT_JOB_PID) before this ever returns.
# Reap a job's ENTIRE process group (#548). The job is a `setsid` leader so its
# PGID == PID; `kill -- -PID` signals the whole group. On normal completion the
# group is already empty (the kill -0 probe short-circuits → no-op). On timeout or
# signal it kills orphaned grandchildren — the wrapper's inner `timeout python3` and
# its ProcessPool workers — that `timeout`'s direct-child SIGTERM leaves behind.
# TERM first, then SIGKILL any survivor after JOB_KILL_GRACE seconds.
kill_job_group() {
    local pid="$1" i
    # Numeric guard — never run `kill -- -` on empty/garbage (would target our own
    # group / error). Covers the empty-pid case too.
    [[ "$pid" =~ ^[1-9][0-9]*$ ]] || return 0
    if kill -0 -- "-$pid" 2>/dev/null; then
        # Steady state: the group (PGID==pid) is formed → reap the WHOLE group
        # (wrapper + inner `timeout python3` + ProcessPool grandchildren).
        kill -TERM -- "-$pid" 2>/dev/null || true
        for (( i=0; i<JOB_KILL_GRACE; i++ )); do
            kill -0 -- "-$pid" 2>/dev/null || return 0
            sleep 1
        done
        kill -KILL -- "-$pid" 2>/dev/null || true
    else
        # No group with PGID==pid. Either the job already finished (normal path →
        # the direct-pid probe below also fails → no-op) OR a signal landed in the
        # LAUNCH WINDOW before the child called setsid(2), so it is still a lone
        # process in the batch's OWN group (Forge HIGH). Fall back to a direct-pid
        # kill so a launch-window job can never survive into the engine-restore.
        kill -0 "$pid" 2>/dev/null || return 0
        kill -TERM "$pid" 2>/dev/null || true
        for (( i=0; i<JOB_KILL_GRACE; i++ )); do
            kill -0 "$pid" 2>/dev/null || return 0
            sleep 1
        done
        kill -KILL "$pid" 2>/dev/null || true
    fi
}

run_one_job() {
    local cmd="$1" to="$2" rc=0
    # `setsid` → this job is its OWN process-group leader (PGID == the backgrounded
    # PID), so EVERY descendant (timeout → wrapper bash → inner `timeout python3` →
    # ProcessPool workers) inherits the group and can be reaped as one (#548).
    # `--kill-after` escalates SIGTERM→SIGKILL on timeout's direct child; the
    # post-wait kill_job_group then reaps any grandchild survivors.
    setsid timeout --kill-after="${JOB_KILL_GRACE}" "${to}" bash -c "$cmd" >>"$LOG_FILE" 2>&1 &
    CURRENT_JOB_PID=$!
    wait "$CURRENT_JOB_PID" || rc=$?
    kill_job_group "$CURRENT_JOB_PID"
    CURRENT_JOB_PID=""
    return "$rc"
}

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
main() {
    # Window guard FIRST — a wrong-time catch-up is a clean no-op (no pause, no
    # force-start). Disarm traps so the EXIT trap does not start the engine.
    if ! should_run_now; then
        logline "[guard] not in the post-close run window (weekday & ET>=16:00) — skipping batch (no-op)"
        trap - EXIT INT TERM
        return 0
    fi

    # Preflight the user bus BEFORE any state change. On failure, nothing was
    # paused — disarm + abort (the EXIT trap must not try a doomed restore).
    if ! preflight_user_bus; then
        trap - EXIT INT TERM
        return 2
    fi

    local batch_ts batch_start
    batch_ts="$(ts)"
    batch_start=$(date +%s)

    logline "===== nightly-batch START (jobs: $JOBS) ====="

    pause_engine

    local failures=0
    local partials=0
    local audit_failed=0
    local summary=""
    local key label cmd to rc job_start job_start_iso dur tail

    for key in $JOBS; do
        label="$(job_label "$key")"
        cmd="$(job_command "$key")"
        to="$(job_timeout "$key")"
        if [[ -z "$cmd" ]]; then
            logline "[job:$key] UNKNOWN job key — skipping"
            summary="${summary}%0A❔ ${label} — unknown key (skipped)"
            continue
        fi

        logline "[job:$key] START ($label) timeout=${to}s"
        job_start=$(date +%s)
        job_start_iso="$(ts)"
        rc=0

        # Progress sentinel (#573): for a job that emits one, RESET it to 0 and EXPORT
        # the path so the scorer's python child writes EXACTLY the file we read after a
        # clean rc=124. Reset before launch so a wedge that never banks a chunk leaves a
        # 0 (the python child also resets on start; this covers a child that never starts).
        # Unset first so a non-sentinel job can never inherit a stale path.
        local pf
        pf="$(job_progress_file "$key")"
        unset EDGE_VALIDATE_PROGRESS_FILE
        if [[ "$DRY_RUN" == "1" ]]; then
            logline "[job:$key] DRY_RUN: would run: timeout ${to} ${cmd}"
        else
            if [[ -n "$pf" ]]; then
                mkdir -p "$(dirname "$pf")" 2>/dev/null || true
                echo 0 > "$pf" 2>/dev/null || true
                export EDGE_VALIDATE_PROGRESS_FILE="$pf"
            fi
            # #759: re-assert the engine is paused for THIS job before running it, so a
            # mid-batch engine restart can't make the contention-sensitive jobs (esp. the
            # final post-market-audit) run against the live 12-worker coordinator.
            reassert_engine_paused "$key"
            run_one_job "$cmd" "$to" || rc=$?
        fi

        dur=$(( $(date +%s) - job_start ))
        if [[ "$rc" == "0" ]]; then
            logline "[job:$key] OK (${dur}s)"
            summary="${summary}%0A✅ ${label} (${dur}s)"
        elif job_best_effort "$key"; then
            # #759: a best-effort job (the post-market audit) failed/timed out. Surface
            # LOUDLY but do NOT count toward `failures` (which drives the batch verdict +
            # exit code) — the engine is restored by the trap and the other jobs are fine.
            # A best-effort rc=0 is handled by the OK branch above, so we only reach here on
            # a genuine "audit could not run" (timeout 124 or wrapper rc!=0), never on a
            # clean run with Category-F FINDINGS (the wrapper exits 0 + surfaces its verdict).
            audit_failed=$((audit_failed + 1))
            local be_reason="rc=$rc"
            [[ "$rc" == "124" ]] && be_reason="TIMEOUT after ${to}s cap"
            logline "[job:$key] BEST-EFFORT FAILURE — ${be_reason}; surfaced loudly, batch NOT failed (#759)"
            summary="${summary}%0A🚨 ${label} — ${be_reason} (best-effort: surfaced, batch NOT failed)"
            # AC2: an audit failure must be loudly surfaced via the audit-runs.jsonl
            # result=error row. The wrapper writes its OWN error row when it runs to
            # completion (rc!=0). On a TIMEOUT (rc=124) the wrapper was killed mid-run and
            # wrote NOTHING — so the batch writes the row here so the day's miss is never
            # silently dropped. (Only post-market-audit reaches this with a JSONL contract;
            # gate on the verdict-file location to stay generic if BEST_EFFORT_JOBS grows.)
            if [[ "$rc" == "124" && "$key" == "post-market-audit" && "$DRY_RUN" != "1" ]]; then
                # Only the batch can write the error row on a TIMEOUT — the killed wrapper
                # wrote nothing. Guard against a needless/duplicate row: if a FRESH
                # (today-dated) verdict already exists, the day's fidelity verdict is NOT
                # missing — either the wrapper somehow completed and wrote its OWN error
                # row (the near-nil "audit script itself exits 124" case), or a manual
                # audit produced today's verdict earlier. In both, writing here would
                # duplicate the row / contradict a real verdict, so SKIP. We write only
                # when today's verdict is genuinely absent — exactly AC2's "without
                # silently dropping the day's verdict" (verified by S34 vs S38).
                local vfile vline vtoday
                vfile="$ENGINE_DIR/post_market_audit_verdict.txt"
                vtoday="$(date -u +%Y-%m-%d)"
                vline=""
                [[ -f "$vfile" ]] && vline="$(head -n1 "$vfile" 2>/dev/null || true)"
                if [[ "$vline" == *"date=${vtoday}"* ]]; then
                    logline "[job:$key] timeout, but a today-dated verdict already exists — NOT writing a duplicate error row"
                elif ! bash "$SCRIPT_DIR/log_audit_run.sh" post_market nightly-batch error \
                    "${vtoday}: in-batch audit TIMED OUT after ${to}s cap (best-effort; batch not failed)" \
                    "" "audit timeout rc=124 (${to}s cap)" "$job_start_iso" \
                    >>"$LOG_FILE" 2>&1; then
                    # Double-failure (timeout + JSONL append both fail) — the PMC gate row
                    # is lost. The unconditional 🚨 Telegram below still surfaces the day to
                    # the human, but make the lost gate row greppable in the journal with an
                    # ALARM token (matching the wrapper's own ALARM-token convention).
                    logline "[job:$key] ALARM: could not write timeout audit-runs error row — PMC gate signal lost"
                fi
            fi
            send_telegram "🚨 <b>Post-market audit ${be_reason}</b> — fidelity verdict NOT produced today. Audit is best-effort, so the batch is NOT marked FAILED; re-run manually: <code>bash scripts/post-market-audit-wrapper.sh</code>"
        elif [[ "$rc" == "124" ]]; then
            if job_partial_ok_on_timeout "$key"; then
                # A partial-OK job hit the cap. But a clean 124 alone can't tell a healthy
                # backlog-drain from a WEDGED run (hung/deadlocked/crash-loop before banking
                # anything) — both look identical (#573). If the job emits a progress sentinel,
                # READ it: >0 banked work-units = a real drain → PARTIAL (batch stays clean);
                # 0 (or a missing/garbage sentinel we KNOW we reset to 0 pre-launch) = WEDGED
                # → escalate as a failure (loud 🚨 FINISHED + exit 1). A job with NO sentinel
                # keeps the legacy "any clean 124 = PARTIAL" path (no regression).
                local progress=""
                [[ -n "$pf" ]] && progress="$(head -n1 "$pf" 2>/dev/null || true)"
                if [[ -z "$pf" || ( "$progress" =~ ^[0-9]+$ && "$progress" -gt 0 ) ]]; then
                    partials=$((partials + 1))
                    local banked_note="chunk progress banked"
                    [[ -n "$pf" ]] && banked_note="banked ${progress} units"
                    logline "[job:$key] PARTIAL — timeout after ${to}s (rc=124); backlog-draining, ${banked_note}"
                    summary="${summary}%0A⏳ ${label} — PARTIAL (${to}s cap; backlog-draining, ${banked_note})"
                else
                    # Zero forward progress before the cap → wedged, not draining. This is the
                    # exact case the partial-OK forgiveness must NOT mask (#573).
                    failures=$((failures + 1))
                    logline "[job:$key] WEDGED — timeout after ${to}s (rc=124) with ZERO banked progress; escalating as failure (hung/deadlocked, NOT a healthy drain)"
                    summary="${summary}%0A🚨 ${label} — WEDGED (rc=124, ZERO progress in ${to}s — hung/deadlocked, NOT a healthy drain)"
                fi
            else
                failures=$((failures + 1))
                logline "[job:$key] TIMEOUT after ${to}s (rc=124)"
                summary="${summary}%0A⏱️ ${label} — TIMEOUT (${to}s cap)"
            fi
        else
            failures=$((failures + 1))
            logline "[job:$key] FAILED rc=$rc (${dur}s)"
            summary="${summary}%0A❌ ${label} — FAILED (rc=$rc)"
        fi
    done

    local total_dur=$(( $(date +%s) - batch_start ))

    case " $JOBS " in
        *" post-market-audit "*)
            local verdict_file verdict_line escaped_verdict today_utc
            verdict_file="$ENGINE_DIR/post_market_audit_verdict.txt"
            verdict_line=""
            escaped_verdict=""
            today_utc="$(date -u +%Y-%m-%d)"
            if [[ -f "$verdict_file" ]]; then
                verdict_line=$(head -n 1 "$verdict_file" 2>/dev/null || true)
            fi
            if [[ -n "$verdict_line" && "$verdict_line" == *"date=${today_utc}"* ]]; then
                escaped_verdict=$(printf '%s' "$verdict_line" | html_escape 2>/dev/null || true)
                if [[ -n "$escaped_verdict" ]]; then
                    summary="${summary}%0A${escaped_verdict}"
                    if [[ "$verdict_line" == *"result=FINDINGS"* ]]; then
                        send_telegram "⚠️ <b>Post-market audit findings</b>%0A${escaped_verdict}"
                    fi
                else
                    summary="${summary}%0A❔ audit verdict unavailable"
                    send_telegram "⚠️ <b>Post-market audit verdict unavailable</b> — inspect ${verdict_file}"
                fi
            else
                summary="${summary}%0A❔ audit verdict unavailable"
                send_telegram "⚠️ <b>Post-market audit verdict unavailable</b> — missing or stale ${verdict_file}"
            fi
            ;;
    esac

    # Report the batch result. The restore trap (EXIT) sends the ground-truth
    # engine-restored/DOWN message AFTER this, so we do NOT claim the engine is
    # back here — we just report job outcomes.
    # #759: a best-effort audit miss does NOT make the batch FAILED, but the COMPLETE
    # headline must still flag it so a lost fidelity verdict is never read as fully clean.
    local audit_note=""
    [[ "$audit_failed" -gt 0 ]] && audit_note=" ⚠️ audit best-effort FAILED (see 🚨)"
    if [[ "$failures" -eq 0 ]]; then
        if [[ "$partials" -gt 0 ]]; then
            logline "===== nightly-batch COMPLETE ($partials partial, $audit_failed audit-miss, ${total_dur}s) ====="
            send_telegram "⚠️ <b>Nightly batch DEGRADED</b> (${total_dur}s, ${partials} partial)${audit_note}${summary}"
        else
            logline "===== nightly-batch COMPLETE (all jobs ok, $audit_failed audit-miss, ${total_dur}s) ====="
        fi
    else
        tail=$(tail -n 25 "$LOG_FILE" 2>/dev/null | html_escape)
        [[ -z "$tail" ]] && tail="(log unreadable)"
        logline "===== nightly-batch FINISHED with $failures failure(s) (${total_dur}s) ====="
        send_telegram "🚨 <b>Nightly batch FINISHED with ${failures} failure(s)</b> (${total_dur}s)${summary}%0A%0A<pre>${tail}</pre>"
    fi

    [[ "$failures" -eq 0 ]] || return 1
    return 0
}

# flock: never overlap the next timer fire. Released when fd 9 closes on exit.
exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    logline "SKIPPED: another nightly-batch is already running (lock: $LOCK_FILE)"
    # No state touched yet — disarm the EXIT trap so we do not start an engine the
    # other run is managing.
    trap - EXIT INT TERM
    exit 0
fi

main
exit $?
