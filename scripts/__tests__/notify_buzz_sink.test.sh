#!/bin/bash
# Buzz must be secondary: preserve Telegram argv/exit behavior while invoking it.
set -u

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
FAILURES=0
ok() { echo "  PASS: $1"; }
bad() { echo "  FAIL: $1"; FAILURES=$((FAILURES + 1)); }

temp="$(mktemp -d)"
trap 'rm -rf "$temp"' EXIT
bin="$temp/bin"
telegram="$temp/telegram"
buzz_args="$temp/buzz-args"
buzz_body="$temp/buzz-body"
mkdir -p "$bin"

cat > "$bin/curl" <<'EOF'
#!/bin/bash
printf '%s\n' "$*" >> "$TELEGRAM_CAPTURE"
printf '%s' "${CURL_STATUS:-200}"
EOF
cat > "$bin/python3" <<'EOF'
#!/bin/sh
exit 0
EOF
cat > "$temp/buzz-sink" <<'EOF'
#!/bin/sh
printf '%s\n' "$@" >> "$BUZZ_ARGS"
cat > "$BUZZ_BODY"
EOF
chmod +x "$bin/curl" "$bin/python3" "$temp/buzz-sink"

run_case() {
    local status="$1" rc=0 output
    : > "$telegram"; : > "$buzz_args"; : > "$buzz_body"
    output="$(TELEGRAM_CAPTURE="$telegram" BUZZ_ARGS="$buzz_args" BUZZ_BODY="$buzz_body" \
        CURL_STATUS="$status" PATH="$bin:$PATH" RALPH_NOTIFY_PYTHON="$bin/python3" \
        RALPH_BUZZ_ALERT_BIN="$temp/buzz-sink" TELEGRAM_BOT_TOKEN=token TELEGRAM_CHAT_ID=chat \
        /bin/bash "$ROOT/scripts/notify.sh" --type t --subject s --severity CRITICAL --source test \
        --message 'first%0Asecond' --print-http-code 2>/dev/null)" || rc=$?
    CASE_RC="$rc"
    CASE_OUTPUT="$output"
}

run_case 200
[[ "$CASE_RC" -eq 0 && "$CASE_OUTPUT" == 200 ]] && ok "Telegram success exit and stdout preserved" \
    || bad "Telegram success changed: rc=$CASE_RC output=$CASE_OUTPUT"
grep -Fq $'text=first\nsecond' "$telegram" && ok "Telegram receives existing expanded message argv" \
    || bad "Telegram argv changed"
grep -Fxq -- '--source' "$buzz_args" && grep -Fxq test "$buzz_args" \
    && grep -Fxq -- '--severity' "$buzz_args" && grep -Fxq CRITICAL "$buzz_args" \
    && grep -Fxq -- '--subject' "$buzz_args" && grep -Fxq s "$buzz_args" \
    && [[ "$(cat "$buzz_body")" == $'first\nsecond' ]] \
    && ok "Buzz sink is invoked with metadata and stdin body" || bad "Buzz sink invocation missing"

run_case 500
[[ "$CASE_RC" -eq 1 && "$CASE_OUTPUT" == 500 ]] && ok "Telegram HTTP failure exit and stdout preserved" \
    || bad "Telegram failure changed: rc=$CASE_RC output=$CASE_OUTPUT"
[[ -s "$buzz_args" ]] && ok "Buzz remains attempted after Telegram failure" \
    || bad "Buzz was not attempted after Telegram failure"

if [[ "$FAILURES" -eq 0 ]]; then
    echo "ALL PASSED — notify.sh Buzz sink wiring"
    exit 0
fi
exit 1
