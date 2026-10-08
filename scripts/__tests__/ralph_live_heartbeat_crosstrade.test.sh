#!/usr/bin/env bash
# End-to-end stub harness for issue #977's CrossTrade bridge liveness pager.
# Exercises the shipped watchdog with fake systemctl, journalctl, and curl:
# transient failure, threshold alert, alert deduplication, recovery, and the
# invariant that a CrossTrade outage never restarts ralph-live or NinjaTrader.

set -uo pipefail
# Issue #2104: notify.sh defaults to RALPH_TELEGRAM_MODE=off (no Telegram send);
# this harness asserts on Telegram sends, so it runs in `all` mode.
export RALPH_TELEGRAM_MODE=all

ROOT_DIR="$(cd "$(dirname "$0")/../.." && pwd)"
SCRIPT="$ROOT_DIR/scripts/ralph-live-heartbeat.sh"
TMP_DIR=$(mktemp -d)
BIN_DIR="$TMP_DIR/bin"
STATE_DIR="$TMP_DIR/state"
ENV_FILE="$TMP_DIR/engine.env"
TELEGRAM_LOG="$TMP_DIR/telegram.log"
CT_CALL_LOG="$TMP_DIR/crosstrade.log"
SYSTEMCTL_LOG="$TMP_DIR/systemctl.log"
CT_SEQUENCE="$TMP_DIR/ct-sequence"
CT_INDEX_FILE="$TMP_DIR/ct-index"
TELEGRAM_SEQUENCE="$TMP_DIR/telegram-sequence"
TELEGRAM_INDEX_FILE="$TMP_DIR/telegram-index"

cleanup() { rm -rf "$TMP_DIR"; }
trap cleanup EXIT

mkdir -p "$BIN_DIR"
printf '%s\n' \
    'TELEGRAM_BOT_TOKEN=test-token' \
    'TELEGRAM_CHAT_ID=test-chat' \
    'CROSSTRADE_SECRET_KEY=test-crosstrade-secret' > "$ENV_FILE"
printf '%s\n' \
    '408|{"error":"Client not ready to receive requests, disconnected."}' \
    '408|{"error":"Client not ready to receive requests, disconnected."}' \
    '408|{"error":"Client not ready to receive requests, disconnected."}' \
    '200|{"positions":[]}' \
    '200|{"positions":[]}' \
    '200|{"positions":[]}' > "$CT_SEQUENCE"
# Alert delivery fails once, then succeeds on the next watchdog run; the same
# sequence is repeated for recovery. HTTP 500 is a deterministic send failure.
printf '%s\n' 500 200 500 200 > "$TELEGRAM_SEQUENCE"

cat > "$BIN_DIR/systemctl" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$SYSTEMCTL_LOG"
case "$1" in
    is-active) echo active ;;
    is-failed) echo no ;;
    show) echo "2020-01-01 00:00:00 UTC" ;;
    restart) exit 97 ;;
esac
EOF
chmod +x "$BIN_DIR/systemctl"

cat > "$BIN_DIR/journalctl" <<'EOF'
#!/usr/bin/env bash
date -u '+%Y-%m-%d %H:%M:%S UTC executor_heartbeat: strategies=1 loop_age=1s'
EOF
chmod +x "$BIN_DIR/journalctl"

# The deployed watchdog runs on GNU date, but this regression harness also runs
# on BSD-date workstations where `date -d` is unavailable. Keep both timestamps
# equal so the real heartbeat-age branch sees a fresh executor heartbeat.
cat > "$BIN_DIR/date" <<'EOF'
#!/usr/bin/env bash
if [[ "${1:-}" == "-d" && "${*: -1}" == "+%s" ]]; then
    echo 1000
elif [[ "$*" == "+%s" ]]; then
    echo 1000
else
    /bin/date "$@"
fi
EOF
chmod +x "$BIN_DIR/date"

cat > "$BIN_DIR/curl" <<'EOF'
#!/usr/bin/env bash
for arg in "$@"; do
    case "$arg" in
        https://api.telegram.org/*)
            index=$(cat "$TELEGRAM_INDEX_FILE" 2>/dev/null || echo 0)
            index=$((index + 1))
            printf '%s\n' "$index" > "$TELEGRAM_INDEX_FILE"
            status=$(sed -n "${index}p" "$TELEGRAM_SEQUENCE")
            for text_arg in "$@"; do
                case "$text_arg" in text=*) printf '%s|%s\n' "$status" "$(printf '%s' "${text_arg#text=}" | tr '\n' ' ')" >> "$TELEGRAM_LOG" ;; esac
            done
            printf '%s' "$status"
            exit 0
            ;;
        https://app.crosstrade.io/v1/api/positions)
            printf '%s\n' "$*" >> "$CT_CALL_LOG"
            index=$(cat "$CT_INDEX_FILE" 2>/dev/null || echo 0)
            index=$((index + 1))
            printf '%s\n' "$index" > "$CT_INDEX_FILE"
            result=$(sed -n "${index}p" "$CT_SEQUENCE")
            status=${result%%|*}
            body=${result#*|}
            printf '%s\n%s' "$body" "$status"
            exit 0
            ;;
    esac
done
exit 98
EOF
chmod +x "$BIN_DIR/curl"

PASS=0
FAIL=0
assert_eq() {
    local label="$1" expected="$2" actual="$3"
    if [[ "$actual" == "$expected" ]]; then
        echo "PASS: $label"
        PASS=$((PASS + 1))
    else
        echo "FAIL: $label (expected=$expected actual=$actual)"
        FAIL=$((FAIL + 1))
    fi
}

assert_contains() {
    local label="$1" needle="$2" haystack="$3"
    if [[ "$haystack" == *"$needle"* ]]; then
        echo "PASS: $label"
        PASS=$((PASS + 1))
    else
        echo "FAIL: $label (missing: $needle)"
        FAIL=$((FAIL + 1))
    fi
}

assert_path_absent() {
    local label="$1" path="$2"
    if [[ ! -e "$path" ]]; then
        echo "PASS: $label"
        PASS=$((PASS + 1))
    else
        echo "FAIL: $label (path still exists: $path)"
        FAIL=$((FAIL + 1))
    fi
}

assert_path_present() {
    local label="$1" path="$2"
    if [[ -e "$path" ]]; then
        echo "PASS: $label"
        PASS=$((PASS + 1))
    else
        echo "FAIL: $label (missing path: $path)"
        FAIL=$((FAIL + 1))
    fi
}

assert_pager_state_cleared() {
    local label="$1" state_dir="$2"
    if [[ ! -e "$state_dir/consecutive_failures" && ! -e "$state_dir/alerted" ]]; then
        echo "PASS: $label"
        PASS=$((PASS + 1))
    else
        echo "FAIL: $label (pager state remains under $state_dir)"
        FAIL=$((FAIL + 1))
    fi
}

telegram_count() {
    if [[ -f "$TELEGRAM_LOG" ]]; then
        wc -l < "$TELEGRAM_LOG" | tr -d ' '
    else
        printf '0\n'
    fi
}
telegram_message() {
    sed 's/^[^|]*|//' "$TELEGRAM_LOG"
}
run_watchdog() {
    PATH="$BIN_DIR:$PATH" \
    SYSTEMCTL_LOG="$SYSTEMCTL_LOG" \
    TELEGRAM_LOG="$TELEGRAM_LOG" \
    CT_CALL_LOG="$CT_CALL_LOG" \
    CT_INDEX_FILE="$CT_INDEX_FILE" \
    CT_SEQUENCE="$CT_SEQUENCE" \
    TELEGRAM_SEQUENCE="$TELEGRAM_SEQUENCE" \
    TELEGRAM_INDEX_FILE="$TELEGRAM_INDEX_FILE" \
    RALPH_LIVE_HEARTBEAT_ENV_FILE="$ENV_FILE" \
    RALPH_CROSSTRADE_HEARTBEAT_STATE_DIR="$STATE_DIR" \
    bash "$SCRIPT"
}

[[ -f "$SCRIPT" ]] || { echo "FAIL: watchdog not found: $SCRIPT"; exit 1; }

echo "== CrossTrade bridge liveness pager (#977) =="
# shellcheck disable=SC2016 # Expected text is a literal line of the sourced script.
assert_contains "default pager state is persistent under engine state" \
    'CROSSTRADE_STATE_DIR="${RALPH_CROSSTRADE_HEARTBEAT_STATE_DIR:-$ENGINE_DIR/state/ralph-live-heartbeat-crosstrade}"' \
    "$(cat "$SCRIPT")"

# First failure is tolerated as transient and remains silent.
run_watchdog
assert_eq "transient failure is silent" 0 "$(telegram_count)"
assert_eq "transient failure count persisted" 1 "$(cat "$STATE_DIR/consecutive_failures")"

# Second failure crosses the threshold, but a failed Telegram delivery must
# leave the dedup marker absent so the next watchdog run retries the page.
run_watchdog
assert_eq "threshold failure emits one urgent alert" 1 "$(telegram_count)"
assert_path_absent "failed outage alert does not persist dedup marker" "$STATE_DIR/alerted"

run_watchdog
assert_eq "outage alert retries on next watchdog run" 2 "$(telegram_count)"
assert_path_present "successful outage alert persists dedup marker" "$STATE_DIR/alerted"
alert=$(telegram_message)
assert_contains "alert includes HTTP status" "HTTP 408" "$alert"
assert_contains "alert includes bridge detail" "Client not ready to receive requests" "$alert"
assert_contains "alert explicitly states no auto-restart" "No auto-restart was attempted" "$alert"

# A missing CrossTrade key is a no-op: it must neither probe nor mutate an
# already-alerted pager state.
state_before=$(cat "$STATE_DIR/consecutive_failures")
alerted_before=$(cat "$STATE_DIR/alerted")
ct_calls_before=$(cat "$CT_INDEX_FILE")
telegram_before=$(telegram_count)
printf '%s\n' \
    'TELEGRAM_BOT_TOKEN=test-token' \
    'TELEGRAM_CHAT_ID=test-chat' > "$ENV_FILE"
run_watchdog
assert_eq "missing key does not probe CrossTrade" "$ct_calls_before" "$(cat "$CT_INDEX_FILE")"
assert_eq "missing key sends no Telegram" "$telegram_before" "$(telegram_count)"
assert_eq "missing key preserves failure count" "$state_before" "$(cat "$STATE_DIR/consecutive_failures")"
assert_eq "missing key preserves alert marker" "$alerted_before" "$(cat "$STATE_DIR/alerted")"
printf '%s\n' \
    'TELEGRAM_BOT_TOKEN=test-token' \
    'TELEGRAM_CHAT_ID=test-chat' \
    'CROSSTRADE_SECRET_KEY=test-crosstrade-secret' > "$ENV_FILE"

# The first successful /positions call fails to send recovery; state remains
# intact so the next healthy watchdog run retries the recovery notification.
run_watchdog
assert_eq "failed recovery delivery is attempted" 3 "$(telegram_count)"
assert_eq "failed recovery retains failure count" "$state_before" "$(cat "$STATE_DIR/consecutive_failures")"
assert_eq "failed recovery retains alert marker" "$alerted_before" "$(cat "$STATE_DIR/alerted")"

run_watchdog
assert_eq "recovery retries on next watchdog run" 4 "$(telegram_count)"
recovery=$(tail -1 "$TELEGRAM_LOG" | sed 's/^[^|]*|//')
assert_contains "recovery message is explicit" "CrossTrade broker bridge recovered" "$recovery"
assert_pager_state_cleared "recovery clears pager state" "$STATE_DIR"

# Healthy checks following recovery are silent.
run_watchdog
assert_eq "healthy check without prior alert is silent" 4 "$(telegram_count)"
assert_contains "probe uses Bearer secret" "Authorization: Bearer test-crosstrade-secret" "$(cat "$CT_CALL_LOG")"
assert_contains "probe sets maximum timeout" "--max-time 10" "$(cat "$CT_CALL_LOG")"
if grep -q '^restart ' "$SYSTEMCTL_LOG"; then
    echo "FAIL: CrossTrade outage attempted a systemctl restart"
    FAIL=$((FAIL + 1))
else
    echo "PASS: CrossTrade outage never restarts ralph-live or NinjaTrader"
    PASS=$((PASS + 1))
fi

echo "---"
echo "PASS=$PASS FAIL=$FAIL"
[[ "$FAIL" -eq 0 ]]
