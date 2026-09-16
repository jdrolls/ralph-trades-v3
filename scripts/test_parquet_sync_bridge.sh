#!/bin/bash
# Hermetic regression test for the #1952 sync-to-user-service handoff.
set -uo pipefail

ROOT="$(mktemp -d)"
trap 'rm -rf "$ROOT"' EXIT
BIN="$ROOT/bin"
REPO="$ROOT/repo"
mkdir -p "$BIN" "$REPO/engine/data/discovery_receipts" "$REPO/engine/data/nt_exports/cache"
touch "$REPO/engine/data/discovery_receipts/latest.json"
TRANSCRIPT="$ROOT/transcript"

cat > "$BIN/rsync" <<'EOF'
#!/bin/bash
exit 0
EOF
cat > "$BIN/flock" <<'EOF'
#!/bin/bash
exit 0
EOF
cat > "$BIN/sha256sum" <<'EOF'
#!/bin/bash
echo "receipt-hash  $1"
EOF
cat > "$BIN/python3" <<'EOF'
#!/bin/bash
exit 0
EOF
cat > "$BIN/systemctl" <<'EOF'
#!/bin/bash
set -u
[[ "${XDG_RUNTIME_DIR:-}" == /run/user/0 ]] || {
    echo "missing root user-manager runtime directory" >&2
    exit 1
}
[[ "${DBUS_SESSION_BUS_ADDRESS:-}" == unix:path=/run/user/0/bus ]] || {
    echo "missing root user-manager bus address" >&2
    exit 1
}
case " $* " in
    *" show "*)
        count_file="${SYSTEMCTL_COUNT_FILE:?}"
        count=0
        [[ -f "$count_file" ]] && count=$(<"$count_file")
        count=$((count + 1))
        printf '%s\n' "$count" > "$count_file"
        if [[ "$count" -eq 1 ]]; then
            echo active
        else
            echo inactive
        fi
        ;;
    *" start "*)
        echo start >> "${SYSTEMCTL_TRANSCRIPT:?}"
        ;;
    *)
        echo "unexpected systemctl call: $*" >&2
        exit 1
        ;;
esac
EOF
chmod +x "$BIN"/*

SYSTEMCTL_COUNT_FILE="$ROOT/systemctl-count"
SYSTEMCTL_TRANSCRIPT="$TRANSCRIPT"
export SYSTEMCTL_COUNT_FILE SYSTEMCTL_TRANSCRIPT
RALPH_PARQUET_SYNC_REPO="$REPO" \
RALPH_PARQUET_SYNC_SOURCE='ubuntu@100.92.182.40:/home/ubuntu/live/ralph-trades-v3/engine/data/' \
RALPH_PARQUET_SYNC_DESTINATION="$REPO/engine/data/" \
RALPH_PARQUET_SYNC_RSYNC="$BIN/rsync" \
RALPH_PARQUET_SYNC_FLOCK="$BIN/flock" \
RALPH_PARQUET_SYNC_SYSTEMCTL="$BIN/systemctl" \
RALPH_PARQUET_SYNC_SHA256SUM="$BIN/sha256sum" \
RALPH_PARQUET_SYNC_PYTHON="$BIN/python3" \
RALPH_PARQUET_SYNC_LOCK="$ROOT/sync.lock" \
RALPH_PARQUET_SYNC_REFRESH_POLL_SECONDS=1 \
  bash "$(dirname "$0")/parquet-sync.sh"

if [[ "$(<"$TRANSCRIPT")" != start ]]; then
    echo "FAIL: fresh user refresh was not started after prior run became inactive" >&2
    exit 1
fi
if [[ "$(<"$SYSTEMCTL_COUNT_FILE")" -lt 2 ]]; then
    echo "FAIL: bridge did not poll the existing refresh state" >&2
    exit 1
fi
if [[ "$(<"$REPO/engine/state/discovery_refresh/.last-consumed-receipt-file-sha256")" != receipt-hash ]]; then
    echo "FAIL: receipt consumption marker was not written after fresh completion" >&2
    exit 1
fi
echo "PASS: sync waited for prior refresh, started fresh generation, then marked consumed"
