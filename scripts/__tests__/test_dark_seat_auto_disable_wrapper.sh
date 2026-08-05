#!/usr/bin/env bash
# Hermetic stub harness for #1243's dark-seat auto-disable wrapper.
# It invokes no database or network service: python3, timeout, flock, and curl are PATH stubs.
set -uo pipefail

# Hermetic: keep the Buzz alert sink inert so running tests never publishes
# to the live #ralph-alerts channel. /dev/null is not a regular file, so the
# sink's config check fails and it exits 0 without touching the relay.
export RALPH_BUZZ_ALERT_ENV=/dev/null
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
WRAPPER="$REPO_ROOT/scripts/dark-seat-auto-disable-wrapper.sh"
PASS=0
ok() { echo "  ✓ $*"; PASS=$((PASS + 1)); }
die() { echo "✗ FAIL: $*" >&2; exit 1; }
[[ -f "$WRAPPER" ]] || die "wrapper not found: $WRAPPER"

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
PROJECT="$WORK/project"
STUB="$WORK/stubbin"
mkdir -p "$PROJECT/scripts" "$PROJECT/engine" "$STUB"
cp "$WRAPPER" "$PROJECT/scripts/dark-seat-auto-disable-wrapper.sh"
# #1310: wrapper delivers via the notify chokepoint.
cp "$REPO_ROOT/scripts/notify.sh" "$REPO_ROOT/scripts/notify.endpoint" "$PROJECT/scripts/"
chmod +x "$PROJECT/scripts/notify.sh"
printf 'TELEGRAM_BOT_TOKEN=token\nTELEGRAM_CHAT_ID=chat\n' > "$PROJECT/engine/.env"

cat > "$STUB/flock" <<'EOF'
#!/usr/bin/env bash
exit 0
EOF
cat > "$STUB/timeout" <<'EOF'
#!/usr/bin/env bash
shift
exec "$@"
EOF
cat > "$STUB/curl" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$CURL_LOG"
exit 0
EOF
chmod +x "$STUB"/*
SYSTEM_PATH="$PATH"

install_venv() {
    mkdir -p "$PROJECT/engine/.venv/bin"
    printf '# fake activate\n' > "$PROJECT/engine/.venv/bin/activate"
}

set_python_stub() {
    local rc="$1" output="$2"
    cat > "$STUB/python3" <<EOF
#!/usr/bin/env bash
cat <<'PYOUT'
${output}
PYOUT
exit ${rc}
EOF
    chmod +x "$STUB/python3"
}

run_wrapper() {
    CURL_LOG="$WORK/curl.log"
    export CURL_LOG
    PATH="$STUB:$SYSTEM_PATH"
    export PATH
    : > "$CURL_LOG"
    bash "$PROJECT/scripts/dark-seat-auto-disable-wrapper.sh"
}

printf '═══ #1243 dark-seat-auto-disable wrapper stub harness ═══\n'

# The missing-venv guard happens before activating or invoking Python and must alert.
set +e
run_wrapper >/dev/null 2>&1
RC=$?
set -e
[[ "$RC" -ne 0 ]] || die "Case1 — missing venv must fail non-zero (got $RC)"
grep -Fq 'ABORTED' "$WORK/curl.log" || die "Case1 — missing venv must send ABORTED Telegram"
grep -Fq 'api.telegram.org/bottoken/sendMessage' "$WORK/curl.log" || die "Case1 — missing venv Telegram was not attempted"
ok "Case1 — missing engine venv aborts loudly and attempts Telegram"

install_venv

# A successful actuator can still emit an alarm; inspect captured curl argv, not stdout.
set_python_stub 0 $'🚨 ALARM: dark-seat-auto-disable DISABLED seat=11 account=PA-1\nSUMMARY: followers_checked=1 candidates=1 disabled=1 skipped_open_position=0'
set +e
run_wrapper >/dev/null 2>&1
RC=$?
set -e
[[ "$RC" -eq 0 ]] || die "Case2 — alarm output with python exit 0 should preserve success (got $RC)"
grep -Fq 'CRITICAL' "$WORK/curl.log" || die "Case2 — ALARM output must attempt critical Telegram"
grep -Fq 'DISABLED seat=11' "$WORK/curl.log" || die "Case2 — Telegram argv must include captured alarm"
ok "Case2 — alarm output attempts Telegram using captured curl argv"

# Gotcha #81: `cmd || EXIT_CODE=$?` must preserve the failed command's status under set -e.
set_python_stub 37 'boom without alarm'
set +e
run_wrapper >/dev/null 2>&1
RC=$?
set -e
[[ "$RC" -eq 37 ]] || die "Case3 — non-zero python rc must propagate under set -e (got $RC)"
grep -Fq 'FAILED' "$WORK/curl.log" || die "Case3 — non-zero python exit must send FAILED Telegram"
ok "Case3 — conditional EXIT_CODE capture propagates non-zero python exit"

set_python_stub 124 'timed out payload'
set +e
run_wrapper >/dev/null 2>&1
RC=$?
set -e
[[ "$RC" -eq 124 ]] || die "Case4 — timeout exit must propagate 124 (got $RC)"
grep -Fq 'TIMED OUT' "$WORK/curl.log" || die "Case4 — exit 124 must take TIMED OUT Telegram branch"
! grep -Fq '> FAILED<' "$WORK/curl.log" || die "Case4 — exit 124 must not take generic FAILED Telegram branch"
ok "Case4 — exit 124 takes TIMED OUT, not generic FAILED"

echo "═══ stub harness PASSED ($PASS checks) ═══"
