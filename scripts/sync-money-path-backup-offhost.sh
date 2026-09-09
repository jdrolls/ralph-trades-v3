#!/usr/bin/env bash
# Copy the latest money-path dump + schema + manifest off-host (#1707).
#
# Never deletes remote files except ralph_moneypath_* older than RETENTION_DAYS.
# Host unset + REQUIRED=0 → SKIPPED (exit 0). Host unset + REQUIRED=1 → fail loud.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$SCRIPT_DIR/.."
ENGINE_DIR="$REPO_DIR/engine"
ENV_FILE="$ENGINE_DIR/.env"
BACKUP_DIR="${RALPH_BACKUP_DIR:-$REPO_DIR/backups/money-path}"

DUMP_FILE=""
while [[ $# -gt 0 ]]; do
    case "$1" in
        --dump) DUMP_FILE="${2:-}"; shift 2 ;;
        -h|--help)
            echo "Usage: $0 [--dump FILE.sql.gz]" >&2
            exit 0
            ;;
        *) echo "Usage: $0 [--dump FILE.sql.gz]" >&2; exit 2 ;;
    esac
done

OFFHOST_HOST="${RALPH_BACKUP_OFFHOST_HOST:-}"
OFFHOST_PATH="${RALPH_BACKUP_OFFHOST_PATH:-/root/ralph-backups/money-path}"
OFFHOST_USER="${RALPH_BACKUP_OFFHOST_USER:-root}"
OFFHOST_KEY="${RALPH_BACKUP_OFFHOST_SSH_KEY:-}"
REQUIRED="${RALPH_BACKUP_OFFHOST_REQUIRED:-0}"
RETENTION_DAYS="${RALPH_BACKUP_RETENTION_DAYS:-30}"
if ! [[ "$RETENTION_DAYS" =~ ^[0-9]+$ ]]; then RETENTION_DAYS=30; fi

SCP_BIN="${RALPH_BACKUP_SCP:-scp}"
SSH_BIN="${RALPH_BACKUP_SSH:-ssh}"
RSYNC_BIN="${RALPH_BACKUP_RSYNC:-}"

TELEGRAM_BOT_TOKEN="${TELEGRAM_BOT_TOKEN:-}"
TELEGRAM_CHAT_ID="${TELEGRAM_CHAT_ID:-}"
if [[ -f "$ENV_FILE" ]]; then
    [[ -n "$TELEGRAM_BOT_TOKEN" ]] || TELEGRAM_BOT_TOKEN=$(grep '^TELEGRAM_BOT_TOKEN=' "$ENV_FILE" | cut -d= -f2- || true)
    [[ -n "$TELEGRAM_CHAT_ID" ]] || TELEGRAM_CHAT_ID=$(grep '^TELEGRAM_CHAT_ID=' "$ENV_FILE" | cut -d= -f2- || true)
fi

send_telegram() {
    local msg="$1"
    TELEGRAM_BOT_TOKEN="$TELEGRAM_BOT_TOKEN" TELEGRAM_CHAT_ID="$TELEGRAM_CHAT_ID" \
        "$SCRIPT_DIR/notify.sh" --type money_path_backup_offhost_failed --subject money_path_offhost --severity CRITICAL \
        --source "scripts/sync-money-path-backup-offhost.sh" --message "$msg" \
        --parse-mode HTML --timeout 15 --silent-on-missing-creds > /dev/null 2>&1 || true
}

fail_loud() {
    echo "ERROR: $*" >&2
    send_telegram "❌ <b>Money-Path Off-Host Sync: FAILED</b>
$*
Host: $(hostname)"
    exit 1
}

if [[ -z "$OFFHOST_HOST" ]]; then
    if [[ "$REQUIRED" == "1" ]]; then
        fail_loud "RALPH_BACKUP_OFFHOST_HOST is unset but RALPH_BACKUP_OFFHOST_REQUIRED=1"
    fi
    echo "SKIPPED: RALPH_BACKUP_OFFHOST_HOST unset (REQUIRED=0)"
    exit 0
fi

latest_data_dump() {
    local f
    # Exclude *.schema.sql.gz — that name also matches *.sql.gz.
    ls -1t "$BACKUP_DIR"/ralph_moneypath_*.sql.gz 2>/dev/null | while read -r f; do
        [[ "$f" == *.schema.sql.gz ]] && continue
        printf '%s\n' "$f"
        break
    done
}

if [[ -z "$DUMP_FILE" ]]; then
    DUMP_FILE="$(latest_data_dump || true)"
fi
[[ -n "$DUMP_FILE" && -f "$DUMP_FILE" ]] || fail_loud "no money-path dump to copy (looked in $BACKUP_DIR)"

STAMP_BASE="$(basename "$DUMP_FILE")"
STAMP_BASE="${STAMP_BASE%.sql.gz}"
SCHEMA_FILE="$(dirname "$DUMP_FILE")/${STAMP_BASE}.schema.sql.gz"
MANIFEST_FILE="$(dirname "$DUMP_FILE")/${STAMP_BASE}.manifest.json"
MARKER_FILE="$(dirname "$DUMP_FILE")/${STAMP_BASE}.offhost"

COPY_FILES=("$DUMP_FILE")
[[ -f "$SCHEMA_FILE" ]] && COPY_FILES+=("$SCHEMA_FILE")
[[ -f "$MANIFEST_FILE" ]] && COPY_FILES+=("$MANIFEST_FILE")

SSH_OPTS=()
if [[ -n "$OFFHOST_KEY" ]]; then
    SSH_OPTS+=(-i "$OFFHOST_KEY" -o IdentitiesOnly=yes)
fi
SSH_OPTS+=(-o BatchMode=yes)

REMOTE="${OFFHOST_USER}@${OFFHOST_HOST}:${OFFHOST_PATH}/"

EXIT_CODE=0
if [[ -n "$RSYNC_BIN" ]]; then
    RSH="$SSH_BIN"
    if [[ ${#SSH_OPTS[@]} -gt 0 ]]; then
        RSH="$SSH_BIN ${SSH_OPTS[*]}"
    fi
    "$RSYNC_BIN" -e "$RSH" "${COPY_FILES[@]}" "$REMOTE" || EXIT_CODE=$?
else
    "$SCP_BIN" "${SSH_OPTS[@]}" "${COPY_FILES[@]}" "$REMOTE" || EXIT_CODE=$?
fi

if [[ "$EXIT_CODE" -ne 0 ]]; then
    if [[ "$REQUIRED" == "1" ]]; then
        fail_loud "scp/rsync to ${OFFHOST_USER}@${OFFHOST_HOST}:${OFFHOST_PATH} failed (exit $EXIT_CODE)"
    fi
    echo "WARN: off-host copy failed (exit $EXIT_CODE); REQUIRED=0 so this is not fatal" >&2
    exit "$EXIT_CODE"
fi

# Remote retention — our prefix only.
PRUNE_CMD="find $(printf '%q' "$OFFHOST_PATH") -maxdepth 1 -name 'ralph_moneypath_*' -type f -mtime +${RETENTION_DAYS} -delete"
"$SSH_BIN" "${SSH_OPTS[@]}" "${OFFHOST_USER}@${OFFHOST_HOST}" "$PRUNE_CMD" >/dev/null 2>&1 || true

{
    echo "host=${OFFHOST_HOST}"
    echo "user=${OFFHOST_USER}"
    echo "path=${OFFHOST_PATH}"
    echo "copied_at=$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
    echo "files=${COPY_FILES[*]}"
} > "$MARKER_FILE"

echo "COPIED ${#COPY_FILES[@]} file(s) to ${OFFHOST_USER}@${OFFHOST_HOST}:${OFFHOST_PATH}"
exit 0
