#!/bin/bash
# edge-validate-wrapper.sh — P1 cron wrapper for scripts/edge_validate.py (issue #497)
#
# Wires the Edge-Validated Engine (#486, PRD §8.1) onto a daily timer so winners
# actually reach `winners.edge_status='edge_validated'`. Until this runs, the P5
# cutover (#488) is a confirmed no-op: `refresh_bench promote` / auto-bump find
# nothing eligible (dora 2026-06-06: eligible=0, waiting=0).
#
# Scheduled via systemd: ralph-edge-validate.timer (Mon..Fri 23:45 UTC) — after
# the daily IBKR backfill (22:30 UTC) so the OOS re-score sees fresh bars.
#
# DESIGN (PRD §9.1): edge_validate.py is a standalone, fail-SAFE script — a
# missing/uncomputable/NaT mark, a backtest error, or a NULL discovery boundary
# DEFERS (winner stays 'discovered'); it never passes on bad data. It is
# backtest-only and consumes NO sim seat, so it is safe to fan out daily.
# This wrapper does NOT fold it into refresh_winner_scores.py (the heavy weekend
# orchestrator) — that consolidation is a deferred PRD §9.1 follow-up; a
# dedicated timer keeps the gating producer decoupled and independently
# observable.
#
# HARDENING (matches scripts/daily-ibkr-backfill.sh canonical pattern):
#   - gotcha #81: EXIT_CODE=0 + `|| EXIT_CODE=$?` (NEVER `set -e` + EXIT_CODE=$?,
#     which aborts before the failure-Telegram block — silent-failure bug class).
#   - Routine lifecycle states stay in the log; failures/systemic alarms page.
#   - Alarm escalation: edge_validate prints a "🚨 WARNING" systemic-break line
#     (many winners deferring on ERROR/uncomputable marks) but returns exit 0.
#     The whole point of running it is to surface that — so this wrapper greps
#     the run output for the alarm marker and pages on it EVEN when exit==0.
#   - lockfile (flock) so an overrunning run never overlaps the next timer fire.
#   - HTML-escaped log tail in the FAILED Telegram (Python tracebacks contain
#     `<`/`>`/`&` which break parse_mode=HTML and would silently 400).

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENGINE_DIR="$(dirname "$SCRIPT_DIR")/engine"
ENV_FILE="$ENGINE_DIR/.env"
LOG_FILE="${EDGE_VALIDATE_LOG_FILE:-$ENGINE_DIR/edge_validate.log}"
LOCK_FILE="${EDGE_VALIDATE_LOCK_FILE:-/tmp/ralph-edge-validate.lock}"
# Internal timeout (s). systemd TimeoutStartSec is the outer cap; this inner
# timeout yields a clean 124 we can name in the alert. First drain over the
# 'discovered' backlog can be long; steady-state is small (only newly-discovered
# winners — validated/rejected rows are skipped by the default status filter).
RUN_TIMEOUT="${EDGE_VALIDATE_TIMEOUT:-7200}"

# #1473 (epic #1469): the FREEZE LIST is now {edge_validated, edge_rejected_final}.
# 'edge_rejected' is NO LONGER frozen — the nightly drain also admits rejected
# winners whose one-shot appeal window has arrived (>=90d post-discovery, oldest
# first, bounded by --appeal-batch-size) and re-scores them at a STRICTER bar
# (CI 0.975). Pass => edge_validated; fail => edge_rejected_final, which IS
# terminal and re-scored by no mode, including the all-statuses sweep below.
# Overturn rate (appeals passed/decided) is surfaced in the SUMMARY grep and pages
# via the KILL-SWITCH branch when a sustained rate exceeds 40%.
#
# #729: optional ALL-STATUSES weekly re-score mode. The nightly P1 drain
# (ralph-edge-validate.timer, Mon-Fri) re-scores 'discovered' plus due appeals;
# frozen verdicts (edge_validated/edge_rejected_final) are never re-checked as OOS
# data evolves — a decayed edge stays a stale 'edge_validated' pass on the
# promotion-feed side.
# EDGE_VALIDATE_INCLUDE_ALL=1 appends --include-all-statuses so a SEPARATE weekly
# timer (ralph-edge-validate-all.timer, Sunday — own lock/log/sentinel) re-scores
# ALL non-archived winners. _load_winners orders by apex_potential_score DESC
# (populated across every status), so the highest-apex / promotion-relevant winners
# are re-checked FIRST and a timeout starves only the least-relevant low-apex tail.
# Re-scoring edge_status is safe for live money: it gates promotion ELIGIBILITY,
# not already-live seats (those are the L3 monitor's job, #725), and the verdict
# write already nulls edge_validated_at on a flip back to rejected. Default 0 → no
# extra arg → the nightly path is byte-identical.
EXTRA_ARGS=()
if [[ "${EDGE_VALIDATE_INCLUDE_ALL:-0}" == "1" ]]; then
    EXTRA_ARGS+=(--include-all-statuses)
fi
# Operator-facing label + scope noun, overridable so the weekly run's Telegram
# alerts are distinguishable from the nightly P1 run's (default = nightly identity,
# so existing alert text is byte-identical).
LABEL="${EDGE_VALIDATE_LABEL:-Edge-Validate (P1)}"
SCOPE_DESC="${EDGE_VALIDATE_SCOPE_DESC:-'discovered' backlog}"

# Per-run progress sentinel (#573). edge_validate.py writes the count of winners
# whose verdict it has COMMITTED this run here, incrementally; the file survives the
# inner `timeout`'s SIGKILL. A clean rc=124 with count>0 is a healthy backlog-drain;
# count==0 is a WEDGED run (hung/deadlocked before banking anything). nightly-batch
# reads this to classify the batch (PARTIAL vs escalate); standalone runs surface it
# in the TIMED OUT alert below. Exported so the python child inherits it; nightly-batch
# exports its OWN path which this `:-` honors (single canonical default otherwise).
export EDGE_VALIDATE_PROGRESS_FILE="${EDGE_VALIDATE_PROGRESS_FILE:-$ENGINE_DIR/.edge_validate_progress}"

# Prevent concurrent runs. Lock released automatically when fd 9 closes on exit.
exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') SKIPPED: another instance is already running (lock: $LOCK_FILE)" >> "$LOG_FILE"
    exit 0
fi

# Load Telegram creds from engine .env so a manual run from any shell still
# pages (EnvironmentFile in the unit covers the timer path).
TELEGRAM_BOT_TOKEN=""
TELEGRAM_CHAT_ID=""
if [[ -f "$ENV_FILE" ]]; then
    TELEGRAM_BOT_TOKEN=$(grep '^TELEGRAM_BOT_TOKEN=' "$ENV_FILE" | cut -d= -f2- || true)
    TELEGRAM_CHAT_ID=$(grep '^TELEGRAM_CHAT_ID=' "$ENV_FILE" | cut -d= -f2- || true)
fi

send_telegram() {
    local msg="$1" alert_type="${2:-edge_validate}" severity="${3:-WARNING}"
    TELEGRAM_BOT_TOKEN="$TELEGRAM_BOT_TOKEN" TELEGRAM_CHAT_ID="$TELEGRAM_CHAT_ID" \
        "$SCRIPT_DIR/notify.sh" --type "$alert_type" --subject - --severity "$severity" \
        --source scripts/edge-validate-wrapper.sh --message "$msg" --parse-mode HTML \
        --timeout 15 --silent-on-missing-creds > /dev/null 2>&1 || true
}

# #1496 delivery receipt: the mass-rejection page is the one alarm designed for a
# cohort-wide verdict event, and on 2026-08-07 the operator's first question was
# "did it even fire?". Record the answer in the log rather than inferring it from
# alert_fires later. notify.sh already writes the append-only alert_fires audit row
# (#1310); this is the wrapper-side receipt that says whether the send returned 0.
send_telegram_receipted() {
    local msg="$1" alert_type="$2" severity="$3" rc=0
    TELEGRAM_BOT_TOKEN="$TELEGRAM_BOT_TOKEN" TELEGRAM_CHAT_ID="$TELEGRAM_CHAT_ID" \
        "$SCRIPT_DIR/notify.sh" --type "$alert_type" --subject - --severity "$severity" \
        --source scripts/edge-validate-wrapper.sh --message "$msg" --parse-mode HTML \
        --timeout 15 --silent-on-missing-creds > /dev/null 2>&1 || rc=$?
    # Both log writes are `|| true`. Under `set -e` a failing simple command inside an if-body
    # aborts the SHELL immediately — the `return 0` below would never run, and this function is
    # invoked one block above the independent #1473 kill-switch page, so an unwritable log could
    # swallow that alert (cross-vendor review round 3, MAJOR). A receipt is diagnostics; it must
    # never be able to cost a page.
    if [ "$rc" -eq 0 ]; then
        echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') ALERT-RECEIPT ok type=${alert_type}" >> "$LOG_FILE" || true
    else
        echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') 🚨 ALERT-RECEIPT FAILED type=${alert_type} rc=${rc} — the tripwire fired but the page did NOT deliver" >> "$LOG_FILE" || true
    fi
    return 0
}

html_escape() {
    # Order matters: ampersand first.
    printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'
}

START_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"

echo "$START_TS Starting edge-validate OOS re-score (timeout ${RUN_TIMEOUT}s)..." >> "$LOG_FILE"

if [[ ! -x "$ENGINE_DIR/.venv/bin/python3" && ! -f "$ENGINE_DIR/.venv/bin/activate" ]]; then
    MSG="❌ <b>${LABEL}: ABORTED</b>
engine venv not found at ${ENGINE_DIR}/.venv — cannot run edge_validate.py.
Fix the venv and re-run: <code>scripts/edge-validate-wrapper.sh</code>"
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') ERROR: engine venv missing — aborting" >> "$LOG_FILE"
    send_telegram "$MSG" edge_validate_aborted CRITICAL
    exit 1
fi

cd "$ENGINE_DIR"
# shellcheck disable=SC1091
source .venv/bin/activate

# Capture run output to a temp file so we can (a) append to the shared log,
# (b) grep for the systemic-break alarm, (c) extract the SUMMARY counts for the
# terminal handling. No pipe → no PIPESTATUS fragility; `|| EXIT_CODE=$?` is
# the gotcha #81 fix.
RUN_OUT="$(mktemp)"
trap 'rm -f "$RUN_OUT"' EXIT

# #573: pre-reset the sentinel to 0 BEFORE launching python. edge_validate.py also
# resets at the top of main(), but a standalone run that WEDGES in import / _load_winners
# / bar-preload — before main() reaches its reset — would otherwise leave a STALE
# prior-run count on disk and the 124 branch below would read it as a false "healthy
# drain" (Forge MEDIUM). The cron path is already covered (nightly-batch pre-resets +
# exports), but a standalone wrapper run must self-cover. Nonfatal under `set -e`.
echo 0 > "$EDGE_VALIDATE_PROGRESS_FILE" 2>/dev/null || true

EXIT_CODE=0
timeout "$RUN_TIMEOUT" python3 -u "$SCRIPT_DIR/edge_validate.py" --workers "${EDGE_VALIDATE_WORKERS:-1}" ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"} > "$RUN_OUT" 2>&1 || EXIT_CODE=$?
# Non-fatal: an unwritable log dir must NOT abort under `set -e` before the
# result Telegram fires — losing the COMPLETED/FAILED signal is the exact
# silent-failure mode this wrapper exists to prevent.
cat "$RUN_OUT" >> "$LOG_FILE" 2>/dev/null || true

END_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"

# Minimal §9.6 funnel surface — the SUMMARY counts the scorer prints.
# #1473 adds the appeal funnel + overturn rate to this surface, so selectivity
# (how many rejections the stricter-bar re-test overturned) rides the same block.
SUMMARY="$(grep -E 'edge_validated :|edge_rejected  :|edge_rejected_final:|discovered/defer:|errors |appeals decided:|overturn rate' "$RUN_OUT" || true)"
[[ -z "$SUMMARY" ]] && SUMMARY="(no summary line — see log)"

# Systemic-break alarm (edge_validate prints "🚨 WARNING ..." but exits 0).
ALARM="$(grep -F '🚨 WARNING' "$RUN_OUT" || true)"

# #1472: cohort mass-rejection tripwire. edge_validate prints a "🚨 MASS-REJECTION" block
# (marker line + one prefixed line per discovery cohort) and still exits 0 — a run where
# >80% of DECIDED verdicts are rejections over >=100 decided winners is a cohort/window
# event, not N independent strategy verdicts (epic #1469: 98-99.8% rejection across three
# consecutive cohorts went unnoticed for weeks). Every line of the block carries the
# marker, so one grep captures the whole breakdown regardless of ordering. The token is
# deliberately distinct from '🚨 WARNING' so this WARNING-severity page never collides
# with the CRITICAL systemic-break alert above (a run can legitimately trip both).
MASS_REJECT="$(grep -F '🚨 MASS-REJECTION' "$RUN_OUT" || true)"

# #1473 kill-switch: a SUSTAINED appeal overturn rate above 40% means L1 is
# rejecting real edges at scale — its thresholds must be re-derived and the
# remove-the-gate question reopens with data. The scorer prints this and exits 0
# (it is a policy signal, not a run failure), so — exactly like the systemic-break
# alarm above — this wrapper is what makes it reach a phone.
KILL_SWITCH="$(grep -F '🚨 KILL-SWITCH' "$RUN_OUT" || true)"

if [ "$EXIT_CODE" -eq 0 ]; then
    echo "$END_TS Edge-validate completed (exit 0)" >> "$LOG_FILE"
    if [[ -n "$ALARM" ]]; then
        # Producer/consumer signal-emission: surface the alarm even on success.
        send_telegram "🚨 <b>${LABEL}: SYSTEMIC-BREAK ALARM</b>
Run exited 0 but flagged a systemic error-defer rate — suspect a config/loader/data break, NOT benign 'no OOS data yet'.
<pre>$(html_escape "$ALARM")</pre>
$(html_escape "$SUMMARY")" edge_validate_systemic_break CRITICAL
    else
        : # Clean completion is log-only; systemic-break remains loud above.
    fi
    # NOTE: the kill-switch page is NOT in this else-branch — it is an independent
    # condition, emitted below regardless of exit code, so a run that trips BOTH
    # sends both alerts and a late-failing run still reports a tripped switch.
else
    echo "$END_TS Edge-validate FAILED with exit code $EXIT_CODE" >> "$LOG_FILE"
    {
        echo "ralph-edge-validate FAILED exit=$EXIT_CODE at $END_TS (started $START_TS)"
        echo "--- last 20 lines of run output ---"
        tail -n 20 "$RUN_OUT" 2>/dev/null || echo "(unable to read run output)"
    } >&2
    LOG_TAIL="$(html_escape "$(tail -n 20 "$RUN_OUT" 2>/dev/null || echo '(unable to read run output)')")"
    if [ "$EXIT_CODE" -eq 124 ]; then
        # #573: read the committed-winner count the scorer banked before the kill.
        # >0 = a healthy backlog-drain; 0 (or no sentinel) = a WEDGED run (hung /
        # deadlocked before banking anything) — surface the distinction loudly.
        PROGRESS="$(head -n1 "$EDGE_VALIDATE_PROGRESS_FILE" 2>/dev/null || true)"
        [[ "$PROGRESS" =~ ^[0-9]+$ ]] || PROGRESS=0
        if [ "$PROGRESS" -gt 0 ]; then
            PROGRESS_LINE="Banked ${PROGRESS} winner verdict(s) this run — healthy backlog-drain; the next run resumes the ${SCOPE_DESC}."
        else
            PROGRESS_LINE="🚨 ZERO winners banked before the cap — suspect a WEDGED run (hung/deadlocked/crash-loop), NOT a normal drain. Investigate before assuming progress."
        fi
        send_telegram "❌ <b>${LABEL}: TIMED OUT</b>
Exit 124 after the ${RUN_TIMEOUT}s budget (started ${START_TS}).
${PROGRESS_LINE}
Per-winner re-score is idempotent — the next run resumes the ${SCOPE_DESC}.
Raise <code>EDGE_VALIDATE_TIMEOUT</code> if this recurs.
<pre>${LOG_TAIL}</pre>"
    else
        send_telegram "❌ <b>${LABEL}: FAILED</b>
Started: ${START_TS}
Finished: ${END_TS}
Exit code: ${EXIT_CODE}
Log: ${LOG_FILE}

<b>Last 20 log lines:</b>
<pre>${LOG_TAIL}</pre>"
    fi
fi

# #1496: independent of exit code, like the kill-switch below. The old exit-0-only
# placement silently dropped this tripwire when a timed-out run banked 100+ rejections
# before the cap; edge_validate emits it early precisely so it survives rc=124.
if [[ -n "$MASS_REJECT" ]]; then
    # Routed through notify.sh (the alert chokepoint + alert_fires audit row, #1310).
    # WARNING, not INFO: INFO/DIGEST batch with no drain. Use the receipted variant
    # because this is the cohort-wide alarm whose actual delivery must be explicit.
    send_telegram_receipted "🚨 <b>${LABEL}: COHORT MASS-REJECTION</b>
This run's decided verdicts are overwhelmingly rejections — suspect a hostile OOS window or a fill-model version change, NOT that many independent strategies each went bad (epic #1469).
<pre>$(html_escape "$MASS_REJECT")</pre>
$(html_escape "$SUMMARY")" edge_validate_mass_rejection WARNING
fi

# #1473 kill-switch page — independent of exit code and of the systemic-break
# alarm. WARNING-and-above is required to reach a phone at all (INFO/DIGEST map to
# BATCH and there is no batch drain), and this is a threshold breach on the gate
# that decides which edges may ever go live, so it pages CRITICAL.
if [[ -n "$KILL_SWITCH" ]]; then
    send_telegram "🚨 <b>${LABEL}: APPEAL OVERTURN KILL-SWITCH</b>
Sustained L1 appeal overturn rate exceeded the 40% criterion — L1 is rejecting real edges at scale.
Re-derive the L1 thresholds and reopen the remove-the-gate question WITH this data (issue #1473).
<pre>$(html_escape "$KILL_SWITCH")</pre>
$(html_escape "$SUMMARY")
Query: <code>SELECT * FROM edge_appeal_overturn_rate;</code>" edge_validate_overturn_kill_switch CRITICAL
fi

exit "$EXIT_CODE"
