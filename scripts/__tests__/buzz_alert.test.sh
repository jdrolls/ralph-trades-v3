#!/bin/bash
# Hermetic contract test for the system-runtime-only Buzz alert sink.
set -u

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
FAILURES=0
ok() { echo "  PASS: $1"; }
bad() { echo "  FAIL: $1"; FAILURES=$((FAILURES + 1)); }

temp="$(mktemp -d)"
trap 'rm -rf "$temp"' EXIT
key="$temp/ralph-alerts.key"
env_file="$temp/buzz-alerts.env"
args="$temp/buzz-args"
stdin_capture="$temp/buzz-stdin"
log="$temp/log/buzz.log"

printf '%064d\n' 0 | tr '0' 'a' > "$key"
cat > "$env_file" <<EOF
ALERT_RELAY_URL=https://buzz.example.invalid
ALERT_CHANNEL=9803fda3-a655-404e-a30a-1edd356c79c6
ALERT_KEY_FILE=$key
EOF
# /tmp is mounted noexec in some CI sandboxes. Use /bin/sh as the configured
# binary and its `messages` script argument as the stub, which exercises the
# same argv/stdin contract without requiring an executable temp filesystem.
cat > "$temp/messages" <<'EOF'
printf '%s\n' "$0" "$@" > "$BUZZ_ARGS"
cat > "$BUZZ_STDIN"
EOF

body="$(cat <<'EOF'
authorization: Bearer secret-value
token = another-secret
url=https://user:pass@example.invalid/path
telegram bot12345:AbCdEf_123-xyz
hex aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
TELEGRAM_BOT_TOKEN=uppercasebotsecret
PGPASSWORD=uppercasedbsecret
API_KEY=uppercaseapisecret
Authorization: Bearer MixedCaseSecret
EOF
)"
rc=0
(
    cd "$temp" || exit 1
    printf '%s\n' "$body" | RALPH_BUZZ_BIN=/bin/sh RALPH_BUZZ_ALERT_ENV="$env_file" \
        RALPH_BUZZ_ALERT_LOG="$log" BUZZ_ARGS="$args" BUZZ_STDIN="$stdin_capture" \
        /bin/sh "$ROOT/scripts/buzz_alert.sh" --source malformed-source --severity CRITICAL \
        --subject 'raw subject' >/dev/null 2>&1
) || rc=$?
[[ "$rc" -eq 0 ]] && ok "configured sink succeeds" || bad "configured sink rc=$rc"
grep -Fxq 'messages' "$args" && grep -Fxq 'send' "$args" && grep -Fxq -- '--content' "$args" \
    && ok "buzz receives protocol argv" || bad "buzz protocol argv missing"
if grep -Fq "$body" "$args" || grep -Fq 'secret-value' "$args"; then
    bad "body was passed through argv"
else
    ok "body is not passed through argv"
fi
grep -Fq '**⚙️ malformed-source**' "$stdin_capture" \
    && ok "unknown source uses fallback label" || bad "unknown source fallback missing"
grep -Fq 'authorization=[redacted]' "$stdin_capture" \
    && grep -Fq 'token=[redacted]' "$stdin_capture" \
    && grep -Fq '://[redacted]@' "$stdin_capture" \
    && grep -Fq '[redacted-bot-token]' "$stdin_capture" \
    && grep -Fq '[redacted-hex]' "$stdin_capture" \
    && ok "credential-shaped body values are scrubbed" || bad "credential scrubbing incomplete"
if grep -Eq 'secret-value|another-secret|bot12345:|aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa' "$stdin_capture"; then
    bad "unscrubbed credential reached stdin"
else
    ok "scrubbed body reaches buzz stdin"
fi

# Environment variables are conventionally UPPERCASE, so a case-sensitive
# alternation passed TELEGRAM_BOT_TOKEN= and PGPASSWORD= straight through to
# chat. These are the likeliest secrets in this repo's own command output.
if grep -Eq 'uppercasebotsecret|uppercasedbsecret|uppercaseapisecret|MixedCaseSecret' "$stdin_capture"; then
    bad "uppercase credential env var reached stdin unredacted"
else
    ok "uppercase and mixed-case credentials are scrubbed"
fi

long_body="$(printf '%3600s' '' | tr ' ' x)"
: > "$stdin_capture"
(
    cd "$temp" || exit 1
    printf '%s' "$long_body" | RALPH_BUZZ_BIN=/bin/sh RALPH_BUZZ_ALERT_ENV="$env_file" \
        RALPH_BUZZ_ALERT_LOG="$log" BUZZ_ARGS="$args" BUZZ_STDIN="$stdin_capture" \
        /bin/sh "$ROOT/scripts/buzz_alert.sh" --source test >/dev/null 2>&1
) || bad "long body sink failed"
grep -Fq '…[truncated]' "$stdin_capture" && [[ "$(wc -m < "$stdin_capture")" -le 3500 ]] \
    && ok "message truncates with marker" || bad "message was not truncated within budget"

absent_stdout="$temp/absent.stdout"
absent_stderr="$temp/absent.stderr"
: > "$stdin_capture"
rc=0
printf 'ignored' | RALPH_BUZZ_BIN="$temp/buzz" RALPH_BUZZ_ALERT_ENV="$temp/absent.env" \
    RALPH_BUZZ_ALERT_LOG="$log" BUZZ_ARGS="$args" BUZZ_STDIN="$stdin_capture" \
    /bin/sh "$ROOT/scripts/buzz_alert.sh" --source test >"$absent_stdout" 2>"$absent_stderr" || rc=$?
[[ "$rc" -eq 0 && ! -s "$absent_stdout" && ! -s "$absent_stderr" && ! -s "$stdin_capture" ]] \
    && ok "absent config is silent and inert" || bad "absent config was not silent exit-0"

if [[ "$FAILURES" -eq 0 ]]; then
    echo "ALL PASSED — buzz alert sink"
    exit 0
fi
exit 1
