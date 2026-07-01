#!/bin/bash
# IBKR Backfill Silent-Failure Watchdog (issue #223)
#
# Fires a SINGLE Telegram alert when the IBKR backfill pipeline has been silent
# for > 3 days. The Sunday backfill wrapper (`sunday-ibkr-backfill.sh`) already
# has the gotcha-#81 fix that emits FAILED Telegrams on python3 non-zero exit,
# but that fix only fires when the wrapper RUNS. If the systemd timer itself
# never fires (host off, DNS broken, timer disabled), there is no signal.
#
# Issue #223: parquet cache went 25 days stale because the cron itself never
# fired and the only operator-visible signal was the chronic
# `G_DATA_QUALITY_DEGRADED` finding in the post-market audit — which the audit
# correctly classifies as a "blind" verdict but doesn't escalate per-day.
#
# Strategy:
#   1. Read the mtime of the newest *_stitched.parquet file in
#      $ENGINE_DIR/data/nt_exports/cache/. A successful Sunday backfill rewrites
#      this directory; silence > 3 days = the pipeline isn't running.
#   2. Dedup via state file at $STATE_DIR/backfill-silent-alerted-at. We touch
#      the state file when we fire; we DELETE it when the cache becomes fresh.
#      Once-per-outage semantics: never fire twice for the same outage.
#   3. If silence has ended (newest parquet < SILENCE_DAYS old), clear state.
#
# Per gotcha #81: initialize EXIT_CODE=0 first, capture python3-style failures
# with `|| EXIT_CODE=$?`, and emit a STARTING Telegram so silence is diagnostic.
# This script has no python3 call, but it's a recovery-operator surface for the
# same family of bug, so we follow the same posture.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENGINE_DIR="${RALPH_ENGINE_DIR:-$SCRIPT_DIR/../engine}"
ENV_FILE="${RALPH_ENV_FILE:-$ENGINE_DIR/.env}"
CACHE_DIR="${RALPH_CACHE_DIR:-$ENGINE_DIR/data/nt_exports/cache}"
STATE_DIR="${RALPH_STATE_DIR:-${HOME}/.ralph-state}"
STATE_FILE="$STATE_DIR/backfill-silent-alerted-at"
SILENCE_DAYS="${RALPH_SILENCE_DAYS:-3}"

EXIT_CODE=0

# Ensure state dir exists. mkdir -p is idempotent and safe.
mkdir -p "$STATE_DIR" || EXIT_CODE=$?
if [[ "$EXIT_CODE" -ne 0 ]]; then
    # If we can't write state, we'd false-fire daily forever. Bail loud — the
    # logged message goes to stderr, which the timer captures.
    echo "FATAL: cannot create state dir $STATE_DIR (exit=$EXIT_CODE)" >&2
    exit "$EXIT_CODE"
fi

# Load Telegram credentials. REQUIRED. PR #229 review (silent-failure-hunter
# CRITICAL #2): a silent watchdog with no alert channel is not a watchdog —
# if creds are missing, we exit non-zero so the systemd unit shows red in
# `list-timers` and the operator notices.
TELEGRAM_BOT_TOKEN=""
TELEGRAM_CHAT_ID=""
if [[ -f "$ENV_FILE" ]]; then
    TELEGRAM_BOT_TOKEN=$(grep '^TELEGRAM_BOT_TOKEN=' "$ENV_FILE" | cut -d= -f2- || true)
    TELEGRAM_CHAT_ID=$(grep '^TELEGRAM_CHAT_ID=' "$ENV_FILE" | cut -d= -f2- || true)
fi
if [[ -z "${TELEGRAM_BOT_TOKEN:-}" || -z "${TELEGRAM_CHAT_ID:-}" ]]; then
    echo "FATAL: Telegram creds missing/empty in $ENV_FILE — refusing to run a silent watchdog" >&2
    exit 1
fi

# send_telegram returns 0 on confirmed HTTP 200 delivery, non-zero otherwise.
# Callers MUST check the return code before consuming the dedup state slot.
# PR #229 review CRITICAL #1: prior version swallowed all curl failures with
# `|| true` and touched the state file regardless, permanently suppressing
# the same outage. Now: delivery success gates the state-file write, and
# any failure is logged to stderr (journald) so an external watchdog-of-the-
# watchdog can grep `watchdog ERROR`.
send_telegram() {
    local msg="$1"
    local http_code
    http_code=$(curl -s -o /dev/null -w '%{http_code}' -X POST \
        "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
        -d chat_id="$TELEGRAM_CHAT_ID" \
        -d parse_mode="HTML" \
        --data-urlencode "text=${msg}" \
        --max-time 30 2>/dev/null) || {
        echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') watchdog ERROR: curl exit=$? — alert NOT delivered" >&2
        return 1
    }
    if [[ "$http_code" != "200" ]]; then
        echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') watchdog ERROR: Telegram HTTP $http_code — alert NOT delivered" >&2
        return 1
    fi
    return 0
}

NOW_EPOCH=$(date +%s)
SILENCE_EPOCH=$((NOW_EPOCH - SILENCE_DAYS * 86400))

# --------------------------------------------------------------------------
# 1. Determine the freshest signal that the backfill ran successfully.
# --------------------------------------------------------------------------
# Primary signal: mtime of the newest *_stitched.parquet. Per
# `engine/data/nt_exports/cache/` semantics, a successful ibkr_backfill.py run
# rewrites these files. If the newest one is > SILENCE_DAYS old, the pipeline
# is silent.
NEWEST_MTIME=0
if [[ -d "$CACHE_DIR" ]]; then
    # macOS uses `stat -f %m`; Linux uses `stat -c %Y`. Try both.
    for PARQUET_FILE in "$CACHE_DIR"/*_stitched.parquet; do
        [[ -f "$PARQUET_FILE" ]] || continue
        FILE_MTIME=$(stat -c %Y "$PARQUET_FILE" 2>/dev/null || stat -f %m "$PARQUET_FILE" 2>/dev/null || echo "0")
        FILE_MTIME="${FILE_MTIME:-0}"
        if (( FILE_MTIME > NEWEST_MTIME )); then
            NEWEST_MTIME=$FILE_MTIME
        fi
    done
fi

# Secondary signal (fallback): mtime of the backfill log. A successful run
# appends to ibkr_backfill.log; even a failure run touches it. If the cache
# directory is missing entirely (fresh checkout, disk loss) but the log is
# present and recent, treat the log as the freshness signal.
BACKFILL_LOG="$ENGINE_DIR/ibkr_backfill.log"
LOG_MTIME=0
if [[ -f "$BACKFILL_LOG" ]]; then
    LOG_MTIME=$(stat -c %Y "$BACKFILL_LOG" 2>/dev/null || stat -f %m "$BACKFILL_LOG" 2>/dev/null || echo "0")
    LOG_MTIME="${LOG_MTIME:-0}"
fi

# Pick the freshest of the two signals.
if (( LOG_MTIME > NEWEST_MTIME )); then
    NEWEST_MTIME=$LOG_MTIME
fi

# --------------------------------------------------------------------------
# 2. Compare against silence threshold.
# --------------------------------------------------------------------------
if [[ "$NEWEST_MTIME" -eq 0 ]]; then
    # No cache, no log — first-run on a fresh host. Don't false-fire; just log.
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') watchdog: no parquet cache and no backfill log; nothing to compare. Skipping."
    exit 0
fi

AGE_SECONDS=$((NOW_EPOCH - NEWEST_MTIME))
AGE_DAYS=$((AGE_SECONDS / 86400))

# --------------------------------------------------------------------------
# 3. State-aware fire/clear.
# --------------------------------------------------------------------------
# Fire ONCE per outage. We fire when:
#   - silence > SILENCE_DAYS, AND
#   - state file does not exist OR state file mtime predates the silence start
#     (i.e. this is a new outage, not the same one we already alerted on).
#
# Clear state when freshness returns (silence has ended).

if (( NEWEST_MTIME < SILENCE_EPOCH )); then
    # We are in an outage. Has it already been alerted?
    # PR #229 review CRITICAL #3: dedup is keyed on the state-file CONTENT
    # (NEWEST_MTIME observed at fire time), NOT its filesystem mtime. mtime
    # comparison is wrong under NTP skew, manual `touch`, and partial
    # recovery. Content-keyed dedup is immune to all three.
    SHOULD_FIRE=true
    if [[ -f "$STATE_FILE" ]]; then
        ALERTED_FOR_MTIME=$(cat "$STATE_FILE" 2>/dev/null || echo "0")
        ALERTED_FOR_MTIME="${ALERTED_FOR_MTIME:-0}"
        # Same outage if the freshest signal hasn't moved since we last
        # alerted. If a backfill recovers even one parquet, NEWEST_MTIME
        # advances and we'll re-evaluate on the next run.
        if [[ "$ALERTED_FOR_MTIME" == "$NEWEST_MTIME" ]]; then
            SHOULD_FIRE=false
        fi
    fi

    if [[ "$SHOULD_FIRE" == "true" ]]; then
        MSG="🚨 <b>IBKR Backfill Silent for ${AGE_DAYS}d</b>%0A%0A"
        MSG="${MSG}Newest parquet/log: $(date -u -d "@$NEWEST_MTIME" '+%Y-%m-%d %H:%M UTC' 2>/dev/null || date -u -r "$NEWEST_MTIME" '+%Y-%m-%d %H:%M UTC' 2>/dev/null || echo unknown)%0A"
        MSG="${MSG}Threshold: ${SILENCE_DAYS}d%0A%0A"
        MSG="${MSG}Likely cause: sunday-ibkr-backfill.timer never fired OR Sunday backfill aborting before parquet write.%0A%0A"
        MSG="${MSG}Recovery:%0A"
        MSG="${MSG}<code>ssh ralph-live</code>%0A"
        MSG="${MSG}<code>cd ~/live/ralph-trades-v3/engine</code>%0A"
        MSG="${MSG}<code>source .venv/bin/activate</code>%0A"
        MSG="${MSG}<code>python3 ../scripts/ibkr_backfill.py --days 90</code>%0A%0A"
        MSG="${MSG}This alert will not repeat until the cache becomes fresh again."
        # PR #229 review CRITICAL #1: only consume the dedup slot if the
        # alert actually reached Telegram. A failed delivery leaves the
        # state file unchanged so the NEXT watchdog tick retries.
        if send_telegram "$MSG"; then
            echo "$NEWEST_MTIME" > "$STATE_FILE"
            echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') watchdog FIRED: backfill silent ${AGE_DAYS}d (newest mtime $NEWEST_MTIME, alerted_for written to state file)"
        else
            echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') watchdog FIRE-FAILED: alert delivery failed; state file unchanged so next run will retry." >&2
        fi
    else
        echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') watchdog: silent ${AGE_DAYS}d but already alerted for mtime $NEWEST_MTIME (state file matches). Suppressing."
    fi
else
    # Cache is fresh. If we previously alerted, clear the state file so the
    # next outage (whenever it comes) fires a fresh alert.
    if [[ -f "$STATE_FILE" ]]; then
        rm -f "$STATE_FILE" || true
        echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') watchdog: cache fresh (age ${AGE_DAYS}d); cleared state file."
    else
        echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') watchdog: cache fresh (age ${AGE_DAYS}d). OK."
    fi
fi

exit 0
