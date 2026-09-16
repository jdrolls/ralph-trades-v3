#!/bin/bash
# System-manager bridge: sync a complete producer tree before triggering #1952.
set -euo pipefail

REPO="${RALPH_PARQUET_SYNC_REPO:-/root/live/ralph-trades-v3}"
SOURCE="${RALPH_PARQUET_SYNC_SOURCE:-ubuntu@100.92.182.40:/home/ubuntu/live/ralph-trades-v3/engine/data/}"
DESTINATION="${RALPH_PARQUET_SYNC_DESTINATION:-$REPO/engine/data/}"
RSYNC="${RALPH_PARQUET_SYNC_RSYNC:-/usr/bin/rsync}"
SYSTEMCTL="${RALPH_PARQUET_SYNC_SYSTEMCTL:-/usr/bin/systemctl}"
SHA256SUM="${RALPH_PARQUET_SYNC_SHA256SUM:-/usr/bin/sha256sum}"
PYTHON="${RALPH_PARQUET_SYNC_PYTHON:-$REPO/engine/.venv/bin/python3}"
FLOCK="${RALPH_PARQUET_SYNC_FLOCK:-/usr/bin/flock}"
SYNC_LOCK="${RALPH_PARQUET_SYNC_LOCK:-/tmp/ralph-parquet-sync.lock}"
MAX_REFRESH_WAIT_SECONDS="${RALPH_PARQUET_SYNC_MAX_REFRESH_WAIT_SECONDS:-54000}"
REFRESH_POLL_SECONDS="${RALPH_PARQUET_SYNC_REFRESH_POLL_SECONDS:-30}"

# This script runs under the system manager, while the refresh belongs to the
# root user manager. Every user-manager operation needs the explicit root bus
# environment; applying it only to `start` makes the preceding state probe fail
# before the bridge can ever reach the consumer.
user_systemctl() {
    /usr/bin/env XDG_RUNTIME_DIR=/run/user/0 \
        DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/0/bus \
        "$SYSTEMCTL" --user "$@"
}

# Never allow an operator override to turn the handoff into an indefinite
# system-unit job. Fifteen hours is longer than the user refresh's 14-hour
# execution deadline plus its 5-minute stop budget.
if ! [[ "$MAX_REFRESH_WAIT_SECONDS" =~ ^[0-9]+$ ]]; then
    echo "parquet-sync: invalid refresh wait '$MAX_REFRESH_WAIT_SECONDS'" >&2
    exit 64
fi
(( MAX_REFRESH_WAIT_SECONDS > 54000 )) && MAX_REFRESH_WAIT_SECONDS=54000
if ! [[ "$REFRESH_POLL_SECONDS" =~ ^[1-9][0-9]*$ ]]; then
    echo "parquet-sync: invalid refresh poll '$REFRESH_POLL_SECONDS'" >&2
    exit 64
fi

wait_for_refresh_idle() {
    local elapsed=0 state="" sleep_for=0 remaining=0
    while :; do
        state="$(user_systemctl show --property=ActiveState --value \
            ralph-discovery-evidence-refresh.service)" || {
            echo "parquet-sync: unable to inspect existing refresh state" >&2
            return 70
        }
        case "$state" in
            inactive|failed|dead|degraded|'' )
                return 0
                ;;
            active|activating|deactivating)
                if (( elapsed >= MAX_REFRESH_WAIT_SECONDS )); then
                    echo "parquet-sync: existing refresh remained '$state' for ${elapsed}s; deferring generation" >&2
                    return 75
                fi
                remaining=$((MAX_REFRESH_WAIT_SECONDS - elapsed))
                sleep_for="$REFRESH_POLL_SECONDS"
                (( sleep_for > remaining )) && sleep_for="$remaining"
                echo "parquet-sync: existing refresh is '$state'; waiting ${sleep_for}s before fresh bridge" >&2
                sleep "$sleep_for"
                elapsed=$((elapsed + sleep_for))
                ;;
            *)
                echo "parquet-sync: unexpected refresh ActiveState='$state'" >&2
                return 70
                ;;
        esac
    done
}

# A timer retry must not rsync over a still-validating generation.  Keep the
# lock for the complete transfer, receipt validation, and consumer bridge.
exec 9>"$SYNC_LOCK"
if ! "$FLOCK" -n 9; then
    echo "parquet-sync: another sync/bridge is active; retrying on the next timer" >&2
    exit 75
fi

if [[ "$SOURCE" != *:/home/ubuntu/live/ralph-trades-v3/engine/data/ ]]; then
    echo "parquet-sync: refusing unexpected source path" >&2
    exit 64
fi
if [[ "$REPO" != /* || "$REPO" == *"/../"* || "$REPO" == */.. \
      || "$DESTINATION" != "$REPO/engine/data/" ]]; then
    echo "parquet-sync: refusing unexpected destination path" >&2
    exit 64
fi

"$RSYNC" -a --partial --timeout=600 \
    -e "ssh -o ConnectTimeout=15 -o StrictHostKeyChecking=accept-new" \
    "$SOURCE" "$DESTINATION"

RECEIPT="$REPO/engine/data/discovery_receipts/latest.json"
CACHE="$REPO/engine/data/nt_exports/cache"
STATE="$REPO/engine/state/discovery_refresh"
MARKER="$STATE/.last-consumed-receipt-file-sha256"

"$PYTHON" "$REPO/scripts/discovery_data_receipt.py" \
    --cache-dir "$CACHE" --validate-receipt "$RECEIPT"
RECEIPT_FILE_HASH="$("$SHA256SUM" "$RECEIPT" | awk '{print $1}')"
if [[ -f "$MARKER" ]] && [[ "$(<"$MARKER")" == "$RECEIPT_FILE_HASH" ]]; then
    echo "parquet-sync: validated receipt already consumed; no consumer trigger"
    exit 0
fi

# `systemctl start` joins an already-running unit and can return success when
# that older run completes. Wait for that run to become inactive first, then
# start the newly synced generation. The marker is written only after this
# fresh invocation completes successfully.
wait_for_refresh_idle

user_systemctl --wait start ralph-discovery-evidence-refresh.service
mkdir -p "$STATE"
TEMP_MARKER="$MARKER.tmp.$$"
printf '%s\n' "$RECEIPT_FILE_HASH" > "$TEMP_MARKER"
chmod 600 "$TEMP_MARKER"
mv -f "$TEMP_MARKER" "$MARKER"
