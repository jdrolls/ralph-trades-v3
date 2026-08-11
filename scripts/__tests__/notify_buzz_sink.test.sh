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

run_case 200
[[ "$(grep -c -- '--source' "$buzz_args")" -eq 1 ]] \
    && ok "Buzz sink is invoked exactly once on the happy path" \
    || bad "Buzz sink was invoked $(grep -c -- '--source' "$buzz_args") times — the EXIT trap must be idempotent"

# --- #1539: the Buzz sink must not depend on TELEGRAM configuration -----------
#
# The sink used to sit below three guards that exit early — missing
# notify.endpoint, empty TG_BASE, missing bot token/chat id. So removing the
# Telegram credentials (exactly what the #1446 cutover contemplates) would have
# taken all shell-path alerting to zero while looking like a clean cutover.
# notify.py never had this bug; only the shell chokepoint did.

run_without_telegram() {
    local rc=0
    : > "$telegram"; : > "$buzz_args"; : > "$buzz_body"
    env -u TELEGRAM_BOT_TOKEN -u TELEGRAM_CHAT_ID \
        TELEGRAM_CAPTURE="$telegram" BUZZ_ARGS="$buzz_args" BUZZ_BODY="$buzz_body" \
        PATH="$bin:$PATH" RALPH_NOTIFY_PYTHON="$bin/python3" \
        RALPH_BUZZ_ALERT_BIN="$temp/buzz-sink" \
        /bin/bash "$ROOT/scripts/notify.sh" --type t --subject s --severity CRITICAL --source test \
        --message 'creds-are-gone' "$@" >/dev/null 2>&1 || rc=$?
    CASE_RC="$rc"
}

run_without_telegram --silent-on-missing-creds
[[ "$CASE_RC" -eq 0 ]] && ok "--silent-on-missing-creds still exits 0 without Telegram creds" \
    || bad "missing-creds exit status changed: rc=$CASE_RC"
[[ "$(cat "$buzz_body")" == 'creds-are-gone' ]] \
    && ok "Buzz still publishes when Telegram credentials are absent (#1539/#1446)" \
    || bad "Buzz was skipped when Telegram credentials were absent"

run_without_telegram
[[ "$CASE_RC" -eq 1 ]] && ok "missing creds without the silent flag still exits 1" \
    || bad "missing-creds hard-fail status changed: rc=$CASE_RC"
[[ -s "$buzz_body" ]] && ok "Buzz still publishes on the hard missing-creds path" \
    || bad "Buzz was skipped on the hard missing-creds path"

# The endpoint guard is the earliest exit of the three. Point SCRIPT_DIR's
# notify.endpoint lookup at a copy of the chokepoint that has no endpoint file.
endpoint_dir="$temp/no-endpoint"
mkdir -p "$endpoint_dir"
cp "$ROOT/scripts/notify.sh" "$endpoint_dir/notify.sh"
: > "$telegram"; : > "$buzz_args"; : > "$buzz_body"
rc=0
TELEGRAM_CAPTURE="$telegram" BUZZ_ARGS="$buzz_args" BUZZ_BODY="$buzz_body" \
    PATH="$bin:$PATH" RALPH_NOTIFY_PYTHON="$bin/python3" \
    RALPH_BUZZ_ALERT_BIN="$temp/buzz-sink" TELEGRAM_BOT_TOKEN=token TELEGRAM_CHAT_ID=chat \
    /bin/bash "$endpoint_dir/notify.sh" --type t --subject s --severity CRITICAL --source test \
    --message 'endpoint-missing' >/dev/null 2>&1 || rc=$?
[[ "$rc" -eq 1 ]] && ok "missing notify.endpoint still exits 1" || bad "endpoint-guard status changed: rc=$rc"
[[ "$(cat "$buzz_body")" == 'endpoint-missing' ]] \
    && ok "Buzz still publishes when notify.endpoint is missing (#1539)" \
    || bad "Buzz was skipped when notify.endpoint was missing"
[[ ! -s "$telegram" ]] && ok "no Telegram call is attempted without an endpoint" \
    || bad "Telegram was called despite the missing endpoint"

if [[ "$FAILURES" -eq 0 ]]; then
    echo "ALL PASSED — notify.sh Buzz sink wiring"
    exit 0
fi
exit 1
