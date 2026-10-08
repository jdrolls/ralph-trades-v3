#!/usr/bin/env bash
# issue #1303 — Hermetic coverage for schema-snapshot-refresh.sh's composite
# migrations/drift exit wiring. Stubs every external producer and Telegram; it
# never invokes PostgreSQL, SSH, a live host, or the network.

set -euo pipefail
# Issue #2104: notify.sh defaults to RALPH_TELEGRAM_MODE=off (no Telegram send);
# this harness asserts on Telegram sends, so it runs in `all` mode.
export RALPH_TELEGRAM_MODE=all

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
WRAPPER="$REPO_ROOT/scripts/schema-snapshot-refresh.sh"
PASS=0
WORK_DIR="$(mktemp -d "$REPO_ROOT/scripts/__tests__/.schema_snapshot_wrapper_wiring.XXXXXX")"
STUB_DIR="$WORK_DIR/stubs"
CURL_LOG="$WORK_DIR/curl.log"

ok() { echo "  ✓ $*"; PASS=$((PASS + 1)); }
die() { echo "✗ FAIL: $*" >&2; exit 1; }

trap 'rm -rf "$WORK_DIR"' EXIT

[[ -f "$WRAPPER" ]] || die "schema snapshot wrapper not found: $WRAPPER"
mkdir -p "$STUB_DIR"

cat > "$STUB_DIR/curl" <<'EOF'
#!/usr/bin/env bash
{
    printf 'curl'
    for argument in "$@"; do
        printf '\t%s' "$argument"
    done
    printf '\n'
} >> "${CURL_LOG:?}"
printf '200'
EOF

cat > "$STUB_DIR/bun" <<'EOF'
#!/usr/bin/env bash
exit "${STUB_BUN_EXIT:?}"
EOF

cat > "$STUB_DIR/notify-python" <<'EOF'
#!/usr/bin/env bash
{
    printf 'notify-python'
    for argument in "$@"; do
        printf '\t%s' "$argument"
    done
    printf '\n'
} >> "${CURL_LOG:?}"
exit 0
EOF

cat > "$STUB_DIR/check-migrations" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "${STUB_MIGRATIONS_OUTPUT:-}"
exit "${STUB_MIGRATIONS_EXIT:?}"
EOF

# The wrapper executes BUN_BIN and curl directly, so the isolated stubs must
# be executable.
chmod +x "$STUB_DIR/curl" "$STUB_DIR/bun" "$STUB_DIR/notify-python" "$STUB_DIR/check-migrations"

export PATH="$STUB_DIR:$PATH"
export CURL_LOG
export TELEGRAM_BOT_TOKEN=stub
export TELEGRAM_CHAT_ID=stub
export BUN_BIN="$STUB_DIR/bun"
export MIGRATIONS_CHECK="$STUB_DIR/check-migrations"
export RALPH_NOTIFY_PYTHON="$STUB_DIR/notify-python"

run_case() {
    local label="$1"
    local migrations_exit="$2"
    local bun_exit="$3"
    local expected_exit="$4"
    local expect_migrations_alert="$5"
    local expect_schema_alert="$6"
    local rc=0

    : > "$CURL_LOG"
    export STUB_MIGRATIONS_EXIT="$migrations_exit"
    export STUB_BUN_EXIT="$bun_exit"

    # Gotcha #81: preserve the wrapper's non-zero status under set -e.
    RC=0
    bash "$WRAPPER" >/dev/null 2>&1 || RC=$?
    rc="$RC"

    [[ "$rc" == "$expected_exit" ]] \
        || die "$label: expected wrapper exit $expected_exit, got $rc"

    if [[ "$expect_migrations_alert" == "yes" ]]; then
        grep -Fq 'check_migrations_applied FAILED' "$CURL_LOG" \
            || die "$label: expected check_migrations_applied FAILED Telegram alert"
    else
        ! grep -Fq 'check_migrations_applied FAILED' "$CURL_LOG" \
            || die "$label: unexpected check_migrations_applied FAILED Telegram alert"
    fi

    if [[ "$expect_schema_alert" == "yes" ]]; then
        grep -Fq 'schema-snapshot-refresh FAILED' "$CURL_LOG" \
            || die "$label: expected schema-snapshot-refresh FAILED Telegram alert"
    fi

    if [[ "$label" == case-1* ]]; then
        grep -Fq 'schema-snapshot-refresh STARTING' "$CURL_LOG" \
            || die "$label: expected STARTING heartbeat Telegram alert"
    fi

    ok "$label"
}

run_case 'case-1 clean producers exit cleanly' 0 0 0 no no
run_case 'case-2 anti-masking discriminator: migration exit 1 survives clean drift' 1 0 1 yes no
run_case 'case-3 anti-masking discriminator: migration exit 2 survives clean drift' 2 0 2 yes no
run_case 'case-4 drift exit 1 does not invent a migrations alert' 0 1 1 no no
run_case 'case-5 anti-masking discriminator: both exit 1 retains migrations alert' 1 1 1 yes no
run_case 'case-6 drift tier 3 alerts and preserves its exit code' 0 3 3 no yes
run_case 'case-7 anti-masking discriminator: drift tier 3 wins while migrations alert fires' 1 3 3 yes yes

run_audit_case() {
    local label="$1"
    local audit_output="$2"
    local expect_alert="$3"
    local captured_output
    local rc=0

    : > "$CURL_LOG"
    export STUB_MIGRATIONS_EXIT=0
    export STUB_BUN_EXIT=0
    export STUB_MIGRATIONS_OUTPUT="$audit_output"
    RC=0
    captured_output="$(bash "$WRAPPER" 2>&1)" || RC=$?
    rc="$RC"
    [[ "$rc" == "0" ]] || die "$label: expected wrapper exit 0, got $rc"
    if [[ "$expect_alert" == yes ]]; then
        grep -Fq 'schema_snapshot_undeclared_objects' "$CURL_LOG" \
            || die "$label: expected undeclared-object Telegram type"
        grep -Fq -- $'--severity\tWARNING' "$CURL_LOG" \
            || die "$label: expected WARNING severity"
    else
        ! grep -Fq 'schema_snapshot_undeclared_objects' "$CURL_LOG" \
            || die "$label: unexpected undeclared-object Telegram"
    fi
    ! grep -Fq 'check_migrations_applied FAILED' "$CURL_LOG" \
        || die "$label: green checker must not send hard-failure Telegram"
    [[ "$captured_output" == *"JOURNAL-MARKER"* ]] \
        || die "$label: checker stdout must remain journal-visible: $captured_output"
    ok "$label"
}

run_audit_case 'audit-1 undeclared objects send a WARNING Telegram' $'JOURNAL-MARKER\n⚠ UNDECLARED ON MAIN: table foo\nUNDECLARED-AUDIT: 1 undeclared, 0 acknowledged, 0 stale' yes
run_audit_case 'audit-2 clean inverse audit sends no Telegram' $'JOURNAL-MARKER\nUNDECLARED-AUDIT: 0 undeclared, 0 acknowledged, 0 stale' no
run_audit_case 'audit-3 stale allowlist sends a WARNING Telegram' $'JOURNAL-MARKER\n⚠ STALE ALLOWLIST ROW: table foo — object is not live\nUNDECLARED-AUDIT: 0 undeclared, 1 acknowledged, 1 stale' yes
run_audit_case 'audit-4 skipped inverse audit changes nothing' 'JOURNAL-MARKER' no

# The trailing EXIT_CODE case must only leave through finish(), so a future
# branch cannot restore the clean-drift/migrations-failure masking bug.
if awk '/^case "\$\{EXIT_CODE\}" in/{ in_case=1 } in_case { print }' "$WRAPPER" \
    | grep -Eq '^[[:space:]]*exit[[:space:]]+[01]([[:space:]]|$)'; then
    die 'trailing EXIT_CODE case contains bare exit 0/1; every branch must route through finish'
fi
ok 'trailing EXIT_CODE case routes every exit through finish'

echo "PASS ($PASS assertions)"
