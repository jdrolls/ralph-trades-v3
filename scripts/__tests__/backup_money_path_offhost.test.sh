#!/usr/bin/env bash
# issue #1707 — off-host sync: REQUIRED=1 fails loud; REQUIRED=0 skips; stub scp copies.
set -uo pipefail
# Issue #2104: notify.sh defaults to RALPH_TELEGRAM_MODE=off (no Telegram send);
# this harness asserts on Telegram sends, so it runs in `all` mode.
export RALPH_TELEGRAM_MODE=all

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
TARGET="$ROOT/scripts/sync-money-path-backup-offhost.sh"
[[ -f "$TARGET" ]] || { echo "FAIL: missing $TARGET"; exit 1; }

FAILURES=0
ok() { echo "  PASS: $1"; }
bad() { echo "  FAIL: $1"; FAILURES=$((FAILURES + 1)); }

setup_sync() {
    T="$(mktemp -d)"; TG="$T/telegram"; : > "$TG"
    mkdir -p "$T/bin" "$T/repo/scripts" "$T/repo/engine" "$T/repo/backups/money-path" "$T/offhost"
    cp "$TARGET" "$T/repo/scripts/"
    cp "$ROOT/scripts/notify.sh" "$ROOT/scripts/notify.endpoint" "$T/repo/scripts/"
    chmod +x "$T/repo/scripts/notify.sh" "$T/repo/scripts/sync-money-path-backup-offhost.sh"
    printf 'TELEGRAM_BOT_TOKEN=x\nTELEGRAM_CHAT_ID=y\n' > "$T/repo/engine/.env"
    cat > "$T/bin/curl" <<EOF
#!/bin/bash
echo "\$*" >> "$TG"
EOF
    cat > "$T/bin/scp" <<EOF
#!/bin/bash
dest="$T/offhost"
mkdir -p "\$dest"
for a in "\$@"; do
    [[ "\$a" == -* ]] && continue
    [[ "\$a" == *:* ]] && continue
    [[ -f "\$a" ]] && cp "\$a" "\$dest/"
done
exit 0
EOF
    cat > "$T/bin/ssh" <<'EOF'
#!/bin/bash
exit 0
EOF
    chmod +x "$T/bin/"*
    STAMP="20260101_000000"
    DUMP="$T/repo/backups/money-path/ralph_moneypath_${STAMP}.sql.gz"
    printf 'dump' > "$DUMP"
    printf 'schema' > "$T/repo/backups/money-path/ralph_moneypath_${STAMP}.schema.sql.gz"
    printf '{"tables":{}}' > "$T/repo/backups/money-path/ralph_moneypath_${STAMP}.manifest.json"
}

run_sync() {
    RC=0
    PATH="$T/bin:$PATH" \
        RALPH_BACKUP_DIR="$T/repo/backups/money-path" \
        RALPH_BACKUP_SCP="$T/bin/scp" \
        RALPH_BACKUP_SSH="$T/bin/ssh" \
        RALPH_BACKUP_OFFHOST_REQUIRED="${RALPH_BACKUP_OFFHOST_REQUIRED:-}" \
        RALPH_BACKUP_OFFHOST_HOST="${RALPH_BACKUP_OFFHOST_HOST:-}" \
        RALPH_BACKUP_OFFHOST_USER="${RALPH_BACKUP_OFFHOST_USER:-root}" \
        RALPH_BACKUP_OFFHOST_PATH="${RALPH_BACKUP_OFFHOST_PATH:-/root/ralph-backups/money-path}" \
        bash "$T/repo/scripts/sync-money-path-backup-offhost.sh" --dump "$DUMP" \
        >"$T/out" 2>"$T/err" || RC=$?
}

echo "── REQUIRED=1 with no host ──"
setup_sync
RALPH_BACKUP_OFFHOST_REQUIRED=1 RALPH_BACKUP_OFFHOST_HOST= run_sync
[[ "$RC" -ne 0 ]] && ok "REQUIRED=1 no host fails" || bad "REQUIRED=1 no host rc=$RC err=$(cat "$T/err")"
grep -q 'Money-Path Off-Host Sync: FAILED' "$TG" && ok "REQUIRED=1 no host pages" || bad "REQUIRED=1 no host silent: $(cat "$TG")"
rm -rf "$T"

echo "── REQUIRED=0 with no host ──"
setup_sync
RALPH_BACKUP_OFFHOST_REQUIRED=0 RALPH_BACKUP_OFFHOST_HOST= run_sync
[[ "$RC" -eq 0 ]] && ok "REQUIRED=0 no host skips" || bad "REQUIRED=0 no host rc=$RC err=$(cat "$T/err")"
grep -q SKIPPED "$T/out" && ok "REQUIRED=0 prints SKIPPED" || bad "REQUIRED=0 missing SKIPPED: $(cat "$T/out")$(cat "$T/err")"
[[ ! -s "$TG" ]] && ok "REQUIRED=0 skip is Telegram-silent" || bad "REQUIRED=0 skip paged: $(cat "$TG")"
rm -rf "$T"

echo "── stub scp copies dump+schema+manifest ──"
setup_sync
RALPH_BACKUP_OFFHOST_REQUIRED=1 RALPH_BACKUP_OFFHOST_HOST=stubhost \
    RALPH_BACKUP_OFFHOST_USER=root RALPH_BACKUP_OFFHOST_PATH=/root/ralph-backups/money-path \
    run_sync
[[ "$RC" -eq 0 ]] && ok "stub scp exit 0" || bad "stub scp rc=$RC err=$(cat "$T/err")"
[[ -f "$T/offhost/ralph_moneypath_20260101_000000.sql.gz" ]] && ok "copied dump" || bad "dump not copied"
[[ -f "$T/offhost/ralph_moneypath_20260101_000000.schema.sql.gz" ]] && ok "copied schema" || bad "schema not copied"
[[ -f "$T/offhost/ralph_moneypath_20260101_000000.manifest.json" ]] && ok "copied manifest" || bad "manifest not copied"
[[ -f "$T/repo/backups/money-path/ralph_moneypath_20260101_000000.offhost" ]] && ok "wrote off-host marker" || bad "marker missing"
rm -rf "$T"

if [[ "$FAILURES" == 0 ]]; then
    echo "ALL PASSED — backup_money_path_offhost"
    exit 0
fi
echo "$FAILURES assertion(s) failed"
exit 1
