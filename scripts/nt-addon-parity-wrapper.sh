#!/bin/bash
# nt-addon-parity-wrapper.sh — daily NinjaScript deploy-drift pager (#1534).
#
# Runs on ralph-live, which is the only box that both reaches nt-windows over ssh
# and holds a checkout to compare against. READ-ONLY and alert-only: it never
# copies a file to the box and never recompiles anything — a NinjaTrader
# recompile needs an NT restart, therefore a market-closed window and a human
# (#1360). The wrapper's whole job is to make the drift *say something*.
#
# Alerts go through scripts/notify.sh, never a fresh api.telegram.org curl
# (gotchas #104-105: INFO/DIGEST map to DeliveryAction.BATCH and there is no
# batch drain, so anything that must reach a phone is WARNING or above). Both
# drift and an operational failure alert at WARNING: a detector that cannot
# reach the box did not run, and silence there is precisely the failure mode
# this job exists to end. CRITICAL is deliberately unused — a stale addon is a
# weeks-scale problem, and paging at CRITICAL daily would train the pager away.
#
# The checker is stdlib-only Python, so the system python3 a systemd shell-out
# inherits is sufficient — no engine venv dependency (gotcha #104).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(dirname "$SCRIPT_DIR")"
ENV_FILE="$REPO_DIR/engine/.env"
LOG_FILE="${NT_ADDON_PARITY_LOG:-$HOME/logs/ralph-nt-addon-parity.log}"
LOCK_FILE="${NT_ADDON_PARITY_LOCK:-/tmp/ralph-nt-addon-parity.lock}"
RUN_TIMEOUT="${NT_ADDON_PARITY_TIMEOUT:-180}"
NT_HOST="${NT_ADDON_PARITY_HOST:-nt-windows}"
REF="${NT_ADDON_PARITY_REF:-origin/main}"
PYTHON_BIN="${NT_ADDON_PARITY_PYTHON:-python3}"

mkdir -p "$(dirname "$LOG_FILE")"

# The lock is TESTED below, after send_telegram exists — losing it means the
# comparison did not happen, which has to page rather than exit 0 quietly.
exec 9>"$LOCK_FILE"

TELEGRAM_BOT_TOKEN=""
TELEGRAM_CHAT_ID=""
if [[ -f "$ENV_FILE" ]]; then
    TELEGRAM_BOT_TOKEN=$(grep '^TELEGRAM_BOT_TOKEN=' "$ENV_FILE" | cut -d= -f2- || true)
    TELEGRAM_CHAT_ID=$(grep '^TELEGRAM_CHAT_ID=' "$ENV_FILE" | cut -d= -f2- || true)
fi

# A delivery failure must not take down the job — that is the house rule for
# every notify caller, and a Telegram outage crashing the drift check would be
# strictly worse than a missed message. But "must not crash" is not "must leave
# no trace": swallowed silently, a broken notifier turns this job into the very
# thing it was built to replace — a check that runs, finds drift, and says
# nothing. So the exit status is captured and a failure is written to the log
# AND to stderr, which the systemd unit routes to the journal.
send_telegram() {
    local msg="$1" alert_type="${2:-nt_addon_parity}" severity="${3:-WARNING}"
    local notify_rc=0
    TELEGRAM_BOT_TOKEN="$TELEGRAM_BOT_TOKEN" TELEGRAM_CHAT_ID="$TELEGRAM_CHAT_ID" \
        "$SCRIPT_DIR/notify.sh" --type "$alert_type" --subject nt_addon_parity --severity "$severity" \
        --source "scripts/nt-addon-parity-wrapper.sh" --message "$msg" \
        --parse-mode HTML --timeout 15 --silent-on-missing-creds > /dev/null 2>&1 || notify_rc=$?
    if [[ "$notify_rc" -ne 0 ]]; then
        local line
        line="$(date -u '+%Y-%m-%dT%H:%M:%SZ') ERROR: notify.sh exited ${notify_rc} for ${alert_type} (${severity}) — the alert was NOT delivered; nt-windows drift state was computed but never announced"
        echo "$line" >> "$LOG_FILE"
        echo "$line" >&2
    fi
    return 0
}

html_escape() { printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'; }

# notify.sh is invoked with --silent-on-missing-creds, which EXITS 0 when a
# credential is absent (scripts/notify.sh: `[[ $SILENT_ON_MISSING_CREDS == 1 ]]
# && exit 0`). That keeps stub harnesses and credential-less dev boxes quiet,
# but on a production box it means every page this job raises would be dropped
# with a success status — undetectable by the delivery check in send_telegram,
# because there was no failure to detect. Say so once, up front, where it is
# still true whether or not drift is later found.
if [[ -z "$TELEGRAM_BOT_TOKEN" || -z "$TELEGRAM_CHAT_ID" ]]; then
    CREDS_LINE="$(date -u '+%Y-%m-%dT%H:%M:%SZ') ERROR: TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID missing from ${ENV_FILE} — notify.sh will drop every alert this run raises and still exit 0; drift found below will NOT reach a phone"
    echo "$CREDS_LINE" >> "$LOG_FILE"
    echo "$CREDS_LINE" >&2
fi

# Losing the lock is NOT a successful run. A stuck or orphaned instance holding
# it would make every subsequent daily run exit 0 in silence — a green timer
# that never compared anything, which is precisely the shape #1534 exists to
# end. Overlap is near-impossible by construction (daily cadence, 180s internal
# timeout, 600s TimeoutStartSec), so contention means something is wedged.
if ! flock -n 9; then
    LOCK_MSG="$(date -u '+%Y-%m-%dT%H:%M:%SZ') SKIPPED: another instance holds ${LOCK_FILE} — this run compared nothing"
    echo "$LOCK_MSG" >> "$LOG_FILE"
    echo "$LOCK_MSG" >&2
    send_telegram "⚠️ <b>NT Addon Parity (#1534): DID NOT RUN</b>
Another instance still holds <code>${LOCK_FILE}</code> on $(hostname), so nt-windows was never compared. A daily job should never overlap itself — suspect a wedged or orphaned run.
Deployed NinjaScript state is UNKNOWN, not proven clean.
Time: $(date -u '+%Y-%m-%dT%H:%M:%SZ')" nt_addon_parity_lock_contention WARNING
    exit 2
fi

START_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
echo "$START_TS Starting NT addon parity check (host=$NT_HOST ref=$REF timeout=${RUN_TIMEOUT}s)..." >> "$LOG_FILE"

if ! command -v "$PYTHON_BIN" > /dev/null 2>&1; then
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') ERROR: $PYTHON_BIN not found — aborting" >> "$LOG_FILE"
    send_telegram "⚠️ <b>NT Addon Parity (#1534): ABORTED</b>
${PYTHON_BIN} not found on $(hostname) — the NinjaScript drift check did not run." nt_addon_parity_aborted WARNING
    exit 2
fi

# Refresh the comparison baseline. The check asserts the box matches what was
# MERGED, so a stale origin/main would quietly compare against yesterday's tip.
#
# A fetch failure is NOT recoverable by falling through to the local ref. The
# checker's own ref resolution only catches an *unresolvable* ref; a stale
# remote-tracking ref resolves perfectly, so the comparison silently runs
# against an old baseline and a box that matches THAT reports parity. That is
# this issue's own failure mode — a green signal asserting a state nobody
# verified — reintroduced one layer up. So the refresh outcome is recorded and,
# below, an unrefreshed baseline is never allowed to report clean.
#
# The refspec is written out in full rather than relying on `fetch origin main`.
# That short form does update refs/remotes/origin/main in practice — verified
# here (git 2.54) and on ralph-live, where it moved the ref 36a9b53 → 3cbf406
# during this change's own testing — but only as an *opportunistic* update that
# depends on remote.origin.fetch being configured. A remote wired by hand
# without that refspec would update FETCH_HEAD alone and leave origin/main
# exactly as stale as a failed fetch, with FETCH_OK=1 papering over it. Naming
# the destination ref costs nothing and removes the dependency.
FETCH_OK=1
if ! git -C "$REPO_DIR" fetch origin +refs/heads/main:refs/remotes/origin/main -q 2>> "$LOG_FILE"; then
    FETCH_OK=0
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') ERROR: git fetch origin main failed — the comparison baseline could not be refreshed" >> "$LOG_FILE"
fi
# Record which commit the run actually compared against, so a stale baseline is
# auditable after the fact instead of being inferred from the absence of a fetch.
BASELINE_SHA="$(git -C "$REPO_DIR" rev-parse --short "$REF" 2>/dev/null || echo unresolved)"

RUN_OUT="$(mktemp)"
RAN=0
trap 'rc=$?; rm -f "$RUN_OUT"; if [ "$RAN" -eq 0 ] && [ "$rc" -ne 0 ]; then send_telegram "⚠️ <b>NT Addon Parity (#1534): ABORTED before run</b>
Wrapper aborted (rc=${rc}) before the checker executed. Host: $(hostname)" nt_addon_parity_aborted WARNING; fi' EXIT

EXIT_CODE=0
# Gotcha #81: under `set -e` a bare `cmd; rc=$?` never reaches the capture line.
timeout "$RUN_TIMEOUT" "$PYTHON_BIN" -u "$SCRIPT_DIR/nt_addon_parity.py" \
    --nt-host "$NT_HOST" --repo-dir "$REPO_DIR" --ref "$REF" "$@" > "$RUN_OUT" 2>&1 || EXIT_CODE=$?
RAN=1
cat "$RUN_OUT" >> "$LOG_FILE" 2>/dev/null || true

END_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
SUMMARY="$(grep -E '^SUMMARY:' "$RUN_OUT" || true)"
[[ -z "$SUMMARY" ]] && SUMMARY="(no summary line — see $LOG_FILE)"
DRIFT_LINES="$(grep -E '^DRIFT: ' "$RUN_OUT" || true)"

if [[ "$EXIT_CODE" -eq 1 && -n "$DRIFT_LINES" ]]; then
    # One aggregated delivery naming every drifted file and its deployed
    # ADDON_VERSION — the version string is unreadable outside the NT GUI, so
    # this alert is the only machine-readable place it appears.
    send_telegram "⚠️ <b>NT Addon Parity (#1534): DRIFT</b>
Deployed NinjaScript on ${NT_HOST} does not match ${REF} (${BASELINE_SHA}).
<b>${SUMMARY}</b>
<pre>$(html_escape "$DRIFT_LINES")</pre>
Remediation is manual: recompile in NinjaTrader during a market-closed window (#1360).
Time: ${END_TS} · Host: $(hostname)" nt_addon_parity_drift WARNING
    echo "$END_TS NT addon parity DRIFT. ${SUMMARY}" >> "$LOG_FILE"
elif [[ "$EXIT_CODE" -eq 0 && "$FETCH_OK" -eq 0 ]]; then
    # Apparent parity against a baseline we could not refresh is not parity — it
    # is an unverified claim. Report it as an operational failure, never as OK.
    send_telegram "⚠️ <b>NT Addon Parity (#1534): BASELINE NOT REFRESHED</b>
The deployed NinjaScript on ${NT_HOST} matched <code>${REF}</code> (${BASELINE_SHA}), but <b>git fetch origin main failed</b>, so that ref may be stale and this apparent parity is UNVERIFIED — not proven clean.
<b>${SUMMARY}</b>
Fix the fetch (ssh deploy key / network) and re-run; until then treat nt-windows deploy state as UNKNOWN.
Time: ${END_TS} · Host: $(hostname)" nt_addon_parity_stale_baseline WARNING
    echo "$END_TS NT addon parity UNVERIFIED (fetch failed, baseline ${BASELINE_SHA}). ${SUMMARY}" >> "$LOG_FILE"
    EXIT_CODE=2
elif [[ "$EXIT_CODE" -eq 0 ]]; then
    echo "$END_TS NT addon parity OK against ${REF} (${BASELINE_SHA}). ${SUMMARY}" >> "$LOG_FILE"
else
    LOG_TAIL="$(html_escape "$(tail -n 20 "$RUN_OUT" 2>/dev/null || echo '(unable to read run output)')")"
    if [[ "$EXIT_CODE" -eq 124 ]]; then
        send_telegram "⚠️ <b>NT Addon Parity (#1534): TIMED OUT</b>
Exit 124 after the ${RUN_TIMEOUT}s budget (started ${START_TS}) — the drift check did not complete.
<pre>${LOG_TAIL}</pre>" nt_addon_parity_timeout WARNING
    else
        send_telegram "⚠️ <b>NT Addon Parity (#1534): FAILED</b>
The drift check did not run (exit ${EXIT_CODE}) — deployed NinjaScript state is UNKNOWN, not proven clean.
Started: ${START_TS}
Finished: ${END_TS}
<pre>${LOG_TAIL}</pre>" nt_addon_parity_failed WARNING
    fi
    echo "$END_TS NT addon parity FAILED with exit code $EXIT_CODE" >> "$LOG_FILE"
fi

exit "$EXIT_CODE"
