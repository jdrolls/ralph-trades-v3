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

envelope='{"affected_scope":{"kind":"unknown"},"alert_event_id":"00000000-0000-4000-8000-000000000001","alert_type":"test","dedup_key":"test:raw-subject","details":{},"detected_at":"2026-08-13T21:00:00Z","host":"ralph-live","mode":"monitoring_only","remediation_class":"unknown","schema_version":1,"severity":"CRITICAL","source":"malformed-source","subject_id":"raw-subject"}'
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
        --subject 'raw subject' --envelope "$envelope" >/dev/null 2>&1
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
grep -Fq 'RALPH_ALERT_ENVELOPE_V1' "$stdin_capture" \
    && grep -Fq '00000000-0000-4000-8000-000000000001' "$stdin_capture" \
    && ok "machine-readable envelope reaches Buzz intact" \
    || bad "machine-readable envelope missing from Buzz message"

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

# The envelope can contain nested structured details. Ensure the body-truncation
# recomposition path never publishes a credential-shaped detail value.
secret_envelope='{"affected_scope":{"kind":"unknown"},"alert_event_id":"00000000-0000-4000-8000-000000000001","alert_type":"test","dedup_key":"test:raw-subject","details":{"token":"prefix\\\"LEAK_AFTER_ESCAPE_123"},"detected_at":"2026-08-13T21:00:00Z","host":"ralph-live","mode":"monitoring_only","remediation_class":"unknown","schema_version":1,"severity":"CRITICAL","source":"test","subject_id":"raw-subject"}'
: > "$stdin_capture"
(
    cd "$temp" || exit 1
    printf '%s' "$long_body" | RALPH_BUZZ_BIN=/bin/sh RALPH_BUZZ_ALERT_ENV="$env_file" \
        RALPH_BUZZ_ALERT_LOG="$log" BUZZ_ARGS="$args" BUZZ_STDIN="$stdin_capture" \
        /bin/sh "$ROOT/scripts/buzz_alert.sh" --source test --envelope "$secret_envelope" >/dev/null 2>&1
) || bad "long body envelope sink failed"
if grep -Fq 'LEAK_AFTER_ESCAPE_123' "$stdin_capture"; then
    bad "long message recomposition leaked escaped envelope secret"
else
    ok "long message recomposition preserves escaped envelope secret scrubbing"
fi

absent_stdout="$temp/absent.stdout"
absent_stderr="$temp/absent.stderr"
: > "$stdin_capture"
rc=0
printf 'ignored' | RALPH_BUZZ_BIN="$temp/buzz" RALPH_BUZZ_ALERT_ENV="$temp/absent.env" \
    RALPH_BUZZ_ALERT_LOG="$log" BUZZ_ARGS="$args" BUZZ_STDIN="$stdin_capture" \
    /bin/sh "$ROOT/scripts/buzz_alert.sh" --source test >"$absent_stdout" 2>"$absent_stderr" || rc=$?
[[ "$rc" -eq 0 && ! -s "$absent_stdout" && ! -s "$absent_stderr" && ! -s "$stdin_capture" ]] \
    && ok "absent config is silent and inert" || bad "absent config was not silent exit-0"

# --- #1539: the sink must not resolve its config from $HOME alone -------------
#
# ralph-live-heartbeat.service runs as User=root and /root/.config/ralph does not
# exist on ralph-live, so the sink hit the absent-config no-op and dropped 235
# alerts in five days while every log stayed clean. These cases model that host:
# a HOME with no config of its own, plus a host-level /etc/ralph fallback.

fake_home="$temp/fakeroot"
etc_dir="$temp/etc-ralph"
mkdir -p "$fake_home" "$etc_dir"
# The host-level file is what provision_buzz_alert_config.sh emits: every path
# absolute, plus the buzz binary, because $HOME/.local/bin/buzz is the same trap.
cat > "$etc_dir/buzz-alerts.env" <<EOF
ALERT_RELAY_URL=https://buzz.example.invalid
ALERT_CHANNEL=9803fda3-a655-404e-a30a-1edd356c79c6
ALERT_KEY_FILE=$key
ALERT_BUZZ_BIN=/bin/sh
ALERT_LOG_FILE=$temp/etc-log/buzz-alert.log
EOF

: > "$stdin_capture"; : > "$args"
rc=0
(
    cd "$temp" || exit 1
    printf 'root-run alert body' | HOME="$fake_home" RALPH_BUZZ_ALERT_ETC="$etc_dir" \
        BUZZ_ARGS="$args" BUZZ_STDIN="$stdin_capture" \
        /bin/sh "$ROOT/scripts/buzz_alert.sh" --source scripts/ralph-live-heartbeat.sh \
        --severity CRITICAL --subject heartbeat >/dev/null 2>&1
) || rc=$?
[[ "$rc" -eq 0 ]] && grep -Fq 'root-run alert body' "$stdin_capture" \
    && ok "host-level /etc config reaches a caller whose HOME has none (#1539)" \
    || bad "host-level /etc fallback did not publish (rc=$rc)"
grep -Fxq 'send' "$args" && ok "ALERT_BUZZ_BIN from config is used when \$HOME/.local/bin/buzz is absent" \
    || bad "config-declared buzz binary was not used"

# Per-user config must keep winning, so the two callers that work today are
# byte-for-byte unaffected by the new fallback.
mkdir -p "$fake_home/.config/ralph"
user_stdin="$temp/user-stdin"
cat > "$fake_home/.config/ralph/buzz-alerts.env" <<EOF
ALERT_RELAY_URL=https://buzz.example.invalid
ALERT_CHANNEL=per-user-channel
ALERT_KEY_FILE=$key
ALERT_BUZZ_BIN=/bin/sh
EOF
: > "$args"
(
    cd "$temp" || exit 1
    printf 'body' | HOME="$fake_home" RALPH_BUZZ_ALERT_ETC="$etc_dir" \
        BUZZ_ARGS="$args" BUZZ_STDIN="$user_stdin" \
        /bin/sh "$ROOT/scripts/buzz_alert.sh" --source test >/dev/null 2>&1
) || bad "per-user config run failed"
grep -Fxq 'per-user-channel' "$args" && ok "per-user config still outranks the /etc fallback" \
    || bad "per-user config was not preferred over /etc"
rm -rf "$fake_home/.config"

# A production caller declares RALPH_BUZZ_ALERT_REQUIRED=1, which turns the
# provisioning gap from a silent exit 0 into a logged failure. The whole reason
# #1539 survived five days is that these two states were indistinguishable.
required_log="$temp/required.log"
required_stdout="$temp/required.stdout"
required_stderr="$temp/required.stderr"
rc=0
printf 'ignored' | HOME="$fake_home" RALPH_BUZZ_ALERT_ETC="$temp/no-such-etc" \
    RALPH_BUZZ_ALERT_REQUIRED=1 RALPH_BUZZ_ALERT_LOG="$required_log" \
    /bin/sh "$ROOT/scripts/buzz_alert.sh" --source test \
    >"$required_stdout" 2>"$required_stderr" || rc=$?
[[ "$rc" -ne 0 ]] && grep -q 'configuration required but absent' "$required_log" \
    && ok "REQUIRED=1 makes an absent config loud" \
    || bad "REQUIRED=1 did not log a failure (rc=$rc)"
# Loud means LOGGED, never cron mail: stdout/stderr must stay empty.
[[ ! -s "$required_stdout" && ! -s "$required_stderr" ]] \
    && ok "REQUIRED=1 failure stays off stdout/stderr" || bad "REQUIRED=1 wrote to stdout/stderr"

# Same class, one step later: a config that exists but points at a missing key
# used to exit 0 in silence too. Provisioning intent is declared by the config's
# existence, so everything after it is a defect and must be logged.
missing_key_env="$temp/missing-key.env"
missing_key_log="$temp/missing-key.log"
cat > "$missing_key_env" <<EOF
ALERT_RELAY_URL=https://buzz.example.invalid
ALERT_CHANNEL=chan
ALERT_KEY_FILE=$temp/does-not-exist.key
EOF
rc=0
printf 'ignored' | RALPH_BUZZ_ALERT_ENV="$missing_key_env" RALPH_BUZZ_ALERT_LOG="$missing_key_log" \
    /bin/sh "$ROOT/scripts/buzz_alert.sh" --source test >/dev/null 2>&1 || rc=$?
[[ "$rc" -ne 0 ]] && grep -q 'key file .* does not exist' "$missing_key_log" \
    && ok "config present but key missing is loud, not a silent exit 0" \
    || bad "missing key file was still silent (rc=$rc)"

# The config's own ALERT_LOG_FILE must win over the $HOME default, so a root-run
# unit's sink diagnostics land where an operator reads them.
: > "$stdin_capture"
rm -rf "$temp/etc-log"
(
    cd "$temp" || exit 1
    printf 'body' | HOME="$fake_home" RALPH_BUZZ_ALERT_ETC="$etc_dir" \
        BUZZ_ARGS="$args" BUZZ_STDIN="$stdin_capture" \
        /bin/sh "$ROOT/scripts/buzz_alert.sh" --source not-a-known-source >/dev/null 2>&1
) || bad "ALERT_LOG_FILE case failed to publish"
[[ -f "$temp/etc-log/buzz-alert.log" ]] \
    && ok "ALERT_LOG_FILE from config redirects sink diagnostics" \
    || bad "ALERT_LOG_FILE was ignored"

# A pytest run must never publish to the production channel (issue #1549). The
# sink is invoked as a real subprocess by notify(), so a test that reaches the
# chokepoint on a box with a provisioned config published for real — 38 times in
# one 96h window from engine/tests/, whose conftest had no sink fixture.
: > "$args"
: > "$stdin_capture"
pytest_log="$temp/pytest-guard.log"
pytest_stderr="$temp/pytest-guard.stderr"
rc=0
(
    cd "$temp" || exit 1
    printf 'body' | PYTEST_CURRENT_TEST='tests/test_x.py::test_y (call)' \
        RALPH_BUZZ_BIN=/bin/sh RALPH_BUZZ_ALERT_ENV="$env_file" \
        RALPH_BUZZ_ALERT_LOG="$pytest_log" BUZZ_ARGS="$args" BUZZ_STDIN="$stdin_capture" \
        /bin/sh "$ROOT/scripts/buzz_alert.sh" --source test --severity CRITICAL \
        --subject 2026-05-19 >/dev/null 2>"$pytest_stderr"
) || rc=$?
if [[ "$rc" -eq 0 && ! -s "$args" ]]; then
    ok "a fully-configured sink refuses to publish under PYTEST_CURRENT_TEST"
else
    bad "pytest run reached the relay (rc=$rc, argv=$(tr '\n' ' ' < "$args"))"
fi
grep -q 'refusing to publish from a pytest run' "$pytest_stderr" \
    && ok "the pytest refusal is announced on stderr, not silent" \
    || bad "pytest refusal was silent"
# ...and NOT into the operator's sink log: that file is where a real dropped
# alert shows up, and one expected line per test would bury it (#1539 from the
# other end). Agents run pytest on ralph-discovery, so this is a live surface.
[[ ! -f "$pytest_log" ]] \
    && ok "the pytest refusal stays out of the operator sink log" \
    || bad "pytest refusal polluted the sink log: $(cat "$pytest_log")"

# The escape hatch keeps the publish path testable for a suite that stubs the
# relay client deliberately.
: > "$args"
rc=0
(
    cd "$temp" || exit 1
    printf 'body' | PYTEST_CURRENT_TEST='tests/test_x.py::test_y (call)' \
        RALPH_BUZZ_ALERT_ALLOW_PYTEST=1 \
        RALPH_BUZZ_BIN=/bin/sh RALPH_BUZZ_ALERT_ENV="$env_file" \
        RALPH_BUZZ_ALERT_LOG="$pytest_log" BUZZ_ARGS="$args" BUZZ_STDIN="$stdin_capture" \
        /bin/sh "$ROOT/scripts/buzz_alert.sh" --source test >/dev/null 2>&1
) || rc=$?
[[ "$rc" -eq 0 ]] && grep -Fxq 'send' "$args" \
    && ok "RALPH_BUZZ_ALERT_ALLOW_PYTEST=1 restores the publish path" \
    || bad "escape hatch did not restore the publish path (rc=$rc)"

# The guard must not swallow an argument contract violation: a caller with no
# --source is still a defect worth failing on, pytest or not.
rc=0
PYTEST_CURRENT_TEST='tests/test_x.py::test_y (call)' RALPH_BUZZ_ALERT_ENV="$env_file" \
    RALPH_BUZZ_ALERT_LOG="$pytest_log" \
    /bin/sh "$ROOT/scripts/buzz_alert.sh" --severity CRITICAL >/dev/null 2>&1 || rc=$?
[[ "$rc" -ne 0 ]] && ok "missing --source still fails under pytest" \
    || bad "pytest guard swallowed a missing --source"

if [[ "$FAILURES" -eq 0 ]]; then
    echo "ALL PASSED — buzz alert sink"
    exit 0
fi
exit 1
