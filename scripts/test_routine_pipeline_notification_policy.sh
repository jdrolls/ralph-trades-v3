#!/bin/bash
# Issue #800 end-to-end notification policy checks for shell senders that do not
# already have dedicated stub harnesses. curl is intercepted: routine success
# must be silent, while a real command failure must still page.
set -uo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
FAILURES=0
ok() { echo "  PASS: $1"; }
bad() { echo "  FAIL: $1"; FAILURES=$((FAILURES + 1)); }

run_backup() {
    local mode="$1"
    T="$(mktemp -d)"; TG="$T/telegram"; mkdir -p "$T/bin" "$T/repo/scripts/lib" "$T/repo/engine"
    cp "$ROOT/scripts/backup-money-path-tables.sh" "$T/repo/scripts/"
    cp "$ROOT/scripts/sync-money-path-backup-offhost.sh" "$T/repo/scripts/"
    cp "$ROOT/scripts/lib/money-path-backup-tables.sh" "$T/repo/scripts/lib/"
    cp "$ROOT/scripts/notify.sh" "$ROOT/scripts/notify.endpoint" "$T/repo/scripts/"
    chmod +x "$T/repo/scripts/notify.sh"
    printf 'TELEGRAM_BOT_TOKEN=x\nTELEGRAM_CHAT_ID=y\n' > "$T/repo/engine/.env"
    printf '#!/bin/bash\nexit 0\n' > "$T/bin/flock"
    cat > "$T/bin/curl" <<EOF
#!/bin/bash
echo "\$*" >> "$TG"
EOF
    cat > "$T/bin/psql" <<'EOF'
#!/bin/bash
echo 1
EOF
    cat > "$T/bin/schema_dump" <<'EOF'
#!/bin/bash
echo '-- schema-only dump'
echo 'CREATE SCHEMA public;'
EOF
    if [[ "$mode" == setupfail ]]; then
        printf '#!/bin/bash\nexit 12\n' > "$T/bin/mkdir"
    elif [[ "$mode" == success ]]; then
        cat > "$T/bin/pg_dump" <<EOF
#!/bin/bash
# shellcheck source=/dev/null
source "$T/repo/scripts/lib/money-path-backup-tables.sh"
for t in "\${MONEY_PATH_BACKUP_TABLES[@]}"; do
  echo "CREATE TABLE public.\$t (id integer);"
  echo "COPY public.\$t (id) FROM stdin;"
done
echo 'PostgreSQL database dump complete'
EOF
    else
        printf '#!/bin/bash\necho dump-crash >&2\nexit 9\n' > "$T/bin/pg_dump"
    fi
    cat > "$T/bin/gzip" <<'EOF'
#!/bin/bash
cp "${@: -1}" "${@: -1}.gz" && rm -f "${@: -1}"
EOF
    chmod +x "$T/bin/"*
    RC=0
    PATH="$T/bin:$PATH" RALPH_BACKUP_PGHOST=test.invalid \
        RALPH_BACKUP_PSQL="$T/bin/psql" \
        RALPH_BACKUP_DUMP_CMD="$T/bin/pg_dump" \
        RALPH_BACKUP_SCHEMA_DUMP_CMD="$T/bin/schema_dump" \
        bash "$T/repo/scripts/backup-money-path-tables.sh" >/dev/null 2>&1 || RC=$?
}

echo "── backup success ──"
run_backup success
[[ "$RC" == 0 ]] && ok "backup succeeds" || bad "backup rc=$RC"
[[ ! -s "$TG" ]] && ok "backup success is Telegram-silent" || bad "backup success paged"
rm -rf "$T"

echo "── backup failure ──"
run_backup fail
[[ "$RC" == 9 ]] && ok "backup propagates failure" || bad "backup failure rc=$RC"
grep -q 'Money-Path Backup: FAILED' "$TG" && ok "backup failure pages" || bad "backup failure silent"
rm -rf "$T"

echo "── backup early setup failure ──"
run_backup setupfail
[[ "$RC" == 12 ]] && ok "backup propagates setup failure" || bad "backup setup failure rc=$RC"
grep -q 'Money-Path Backup: FAILED' "$TG" && ok "backup setup failure pages via EXIT trap" || bad "backup setup failure silent"
rm -rf "$T"

run_backfill() {
    local mode="$1"
    T="$(mktemp -d)"; TG="$T/telegram"; mkdir -p "$T/bin" "$T/repo/scripts" "$T/repo/engine/.venv/bin"
    cp "$ROOT/scripts/daily-ibkr-backfill.sh" "$T/repo/scripts/"
    cp "$ROOT/scripts/notify.sh" "$ROOT/scripts/notify.endpoint" "$T/repo/scripts/"
    chmod +x "$T/repo/scripts/notify.sh"
    printf 'TELEGRAM_BOT_TOKEN=x\nTELEGRAM_CHAT_ID=y\n' > "$T/repo/engine/.env"
    if [[ "$mode" == setupfail ]]; then
        printf 'return 13\n' > "$T/repo/engine/.venv/bin/activate"
    else
        printf ':\n' > "$T/repo/engine/.venv/bin/activate"
    fi
    printf '# stub\n' > "$T/repo/scripts/ibkr_backfill.py"
    printf '#!/bin/bash\nexit 0\n' > "$T/bin/flock"
    printf '#!/bin/bash\nexit 0\n' > "$T/bin/nc"
    cat > "$T/bin/curl" <<EOF
#!/bin/bash
echo "\$*" >> "$TG"
EOF
    cat > "$T/bin/python3" <<EOF
#!/bin/bash
if [[ "\$1" == "-c" ]]; then echo 0; exit 0; fi
[[ "$mode" == success || "$mode" == setupfail ]] && exit 0
echo backfill-crash >&2
exit 7
EOF
    chmod +x "$T/bin/"*
    RC=0
    PATH="$T/bin:$PATH" bash "$T/repo/scripts/daily-ibkr-backfill.sh" >/dev/null 2>&1 || RC=$?
}

echo "── IBKR backfill success ──"
run_backfill success
[[ "$RC" == 0 ]] && ok "backfill succeeds" || bad "backfill rc=$RC"
[[ ! -s "$TG" ]] && ok "backfill success is Telegram-silent" || bad "backfill success paged"
rm -rf "$T"

echo "── IBKR backfill failure ──"
run_backfill fail
[[ "$RC" == 7 ]] && ok "backfill propagates failure" || bad "backfill failure rc=$RC"
grep -q 'Daily IBKR Backfill: FAILED' "$TG" && ok "backfill failure pages" || bad "backfill failure silent"
rm -rf "$T"

echo "── IBKR backfill early setup failure ──"
run_backfill setupfail
[[ "$RC" == 13 ]] && ok "backfill propagates setup failure" || bad "backfill setup failure rc=$RC"
grep -q 'Daily IBKR Backfill: FAILED' "$TG" && ok "backfill setup failure pages via EXIT trap" || bad "backfill setup failure silent"
rm -rf "$T"

if [[ "$FAILURES" == 0 ]]; then
    echo "ALL PASSED — routine pipeline notification policy"
    exit 0
fi
echo "$FAILURES assertion(s) failed"
exit 1
