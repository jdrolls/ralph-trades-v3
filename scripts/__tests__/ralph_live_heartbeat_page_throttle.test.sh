#!/usr/bin/env bash
# End-to-end stub harness for issue #1567's executor-watchdog page throttle.
#
# Replays the 2026-08-07 incident against the SHIPPED watchdog with fake
# systemctl / journalctl / date / curl: ralph-live crash-looped for 8h34m and
# the watchdog delivered 233 identical CRITICAL Telegrams, one per 2-minute
# timer tick, because send_telegram() had no dedup state (while the CrossTrade
# pager beside it in the same file has had one since #977).
#
# The load-bearing assertions are the two that keep the fix honest:
#   * a stuck condition pages ONCE per cooldown, not once per tick, and
#   * suppressing a PAGE never suppresses a RESTART.
# Every failure path (condition change, cooldown expiry, undelivered page,
# unusable state dir) must fail OPEN and page — per epic #1309's design note
# that a dropped alert hides a real failure.

set -uo pipefail
# Issue #2104: notify.sh defaults to RALPH_TELEGRAM_MODE=off (no Telegram send);
# this harness asserts on Telegram sends, so it runs in `all` mode.
export RALPH_TELEGRAM_MODE=all

ROOT_DIR="$(cd "$(dirname "$0")/../.." && pwd)"
SCRIPT="$ROOT_DIR/scripts/ralph-live-heartbeat.sh"
TMP_DIR=$(mktemp -d)
BIN_DIR="$TMP_DIR/bin"
STATE_DIR="$TMP_DIR/pager-state"
CT_STATE_DIR="$TMP_DIR/crosstrade-state"
ENV_FILE="$TMP_DIR/engine.env"
TELEGRAM_LOG="$TMP_DIR/telegram.log"
SYSTEMCTL_LOG="$TMP_DIR/systemctl.log"
EPOCH_FILE="$TMP_DIR/epoch"
RESTART_RESULT_FILE="$TMP_DIR/restart-result"
TELEGRAM_STATUS_FILE="$TMP_DIR/telegram-status"

cleanup() { rm -rf "$TMP_DIR"; }
trap cleanup EXIT

mkdir -p "$BIN_DIR"
# No CROSSTRADE_SECRET_KEY: the bridge pager deterministically skips, so every
# Telegram this harness counts belongs to the executor watchdog under test.
printf '%s\n' \
    'TELEGRAM_BOT_TOKEN=test-token' \
    'TELEGRAM_CHAT_ID=test-chat' > "$ENV_FILE"
printf '%s\n' 1000000 > "$EPOCH_FILE"
printf '%s\n' 0 > "$RESTART_RESULT_FILE"
printf '%s\n' 200 > "$TELEGRAM_STATUS_FILE"

cat > "$BIN_DIR/systemctl" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$SYSTEMCTL_LOG"
case "$1" in
    is-active) echo inactive ;;
    is-failed) echo failed ;;
    show)      echo "2020-01-01 00:00:00 UTC" ;;
    restart)   exit "$(cat "$RESTART_RESULT_FILE")" ;;
esac
EOF
chmod +x "$BIN_DIR/systemctl"

cat > "$BIN_DIR/journalctl" <<'EOF'
#!/usr/bin/env bash
exit 0
EOF
chmod +x "$BIN_DIR/journalctl"

# Controllable clock. `+%s` (and `date -d ... +%s`) read the fake epoch so the
# cooldown is testable; `+%u` / `+%H%M` are pinned to a Tuesday noon CT so
# in_market_session() is deterministic instead of depending on when CI runs.
# Everything else falls through to the real date.
cat > "$BIN_DIR/date" <<'EOF'
#!/usr/bin/env bash
now=$(cat "$EPOCH_FILE" 2>/dev/null || echo 1000000)
if [[ "$*" == "+%s" ]]; then
    echo "$now"
elif [[ "${1:-}" == "-d" && "${*: -1}" == "+%s" ]]; then
    echo "$now"
elif [[ "$*" == "+%u" ]]; then
    echo 2
elif [[ "$*" == "+%H%M" ]]; then
    echo 1200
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
            status=$(cat "$TELEGRAM_STATUS_FILE" 2>/dev/null || echo 200)
            printf '%s\n' "$status" >> "$TELEGRAM_LOG"
            printf '%s' "$status"
            exit 0
            ;;
    esac
done
exit 0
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

telegram_count() {
    if [[ -f "$TELEGRAM_LOG" ]]; then
        wc -l < "$TELEGRAM_LOG" | tr -d ' '
    else
        printf '0\n'
    fi
}
restart_count() {
    # grep -c exits 1 on zero matches while still printing "0" — capture the
    # count rather than chaining `|| printf 0`, which would emit it twice.
    local n
    n=$(grep -c '^restart ' "$SYSTEMCTL_LOG" 2>/dev/null)
    printf '%s\n' "${n:-0}"
}
advance_clock() {
    printf '%s\n' "$(( $(cat "$EPOCH_FILE") + $1 ))" > "$EPOCH_FILE"
}
run_watchdog() {
    PATH="$BIN_DIR:$PATH" \
    SYSTEMCTL_LOG="$SYSTEMCTL_LOG" \
    TELEGRAM_LOG="$TELEGRAM_LOG" \
    TELEGRAM_STATUS_FILE="$TELEGRAM_STATUS_FILE" \
    RESTART_RESULT_FILE="$RESTART_RESULT_FILE" \
    EPOCH_FILE="$EPOCH_FILE" \
    RALPH_LIVE_HEARTBEAT_ENV_FILE="$ENV_FILE" \
    RALPH_CROSSTRADE_HEARTBEAT_STATE_DIR="$CT_STATE_DIR" \
    RALPH_LIVE_HEARTBEAT_PAGER_STATE_DIR="${PAGER_STATE_OVERRIDE:-$STATE_DIR}" \
    RALPH_LIVE_HEARTBEAT_PAGE_COOLDOWN_SEC="${COOLDOWN_OVERRIDE:-1800}" \
    bash "$SCRIPT"
}
# One 2-minute timer tick, matching ralph-live-heartbeat.timer's real period.
tick() { run_watchdog >/dev/null 2>&1; advance_clock 120; }

[[ -f "$SCRIPT" ]] || { echo "FAIL: watchdog not found: $SCRIPT"; exit 1; }

echo "== 2026-08-07 incident replay: stuck condition, 10 consecutive ticks =="
for _ in $(seq 1 10); do tick; done
assert_eq "10 ticks of one stuck condition deliver ONE page (was 1-per-tick)" 1 "$(telegram_count)"
assert_eq "suppressing pages does NOT suppress recovery: all 10 restarts attempted" 10 "$(restart_count)"

echo "== fail-open: an ongoing outage re-pages once the cooldown expires =="
# 10 ticks consumed 1200s of the 1800s cooldown; step past it.
advance_clock 900
tick
assert_eq "cooldown expiry re-pages the still-stuck condition" 2 "$(telegram_count)"

echo "== fail-open: a condition CHANGE pages immediately, inside the cooldown =="
printf '%s\n' 1 > "$RESTART_RESULT_FILE"   # restart now fails -> different condition key
tick
assert_eq "restarted -> restart-FAILED pages at once" 3 "$(telegram_count)"
tick
assert_eq "the new condition then throttles too" 3 "$(telegram_count)"

echo "== fail-open: an undelivered page never consumes the dedup slot =="
printf '%s\n' 500 > "$TELEGRAM_STATUS_FILE"
advance_clock 1800
tick
assert_eq "failed delivery is attempted" 4 "$(telegram_count)"
printf '%s\n' 200 > "$TELEGRAM_STATUS_FILE"
tick
assert_eq "and retries on the very next tick rather than waiting a cooldown" 5 "$(telegram_count)"

echo "== fail-open: an unusable state dir pages every tick =="
UNWRITABLE="$TMP_DIR/unwritable/pager"
: > "$TMP_DIR/unwritable"          # a FILE, so mkdir -p underneath must fail
rm -f "$TELEGRAM_LOG"; : > "$SYSTEMCTL_LOG"
PAGER_STATE_OVERRIDE="$UNWRITABLE" tick
PAGER_STATE_OVERRIDE="$UNWRITABLE" tick
PAGER_STATE_OVERRIDE="$UNWRITABLE" tick
assert_eq "unpersistable state degrades to the old page-every-tick behavior" 3 "$(telegram_count)"

echo "== fail-open: a non-numeric cooldown pages every tick =="
rm -f "$TELEGRAM_LOG"; rm -rf "$STATE_DIR"
COOLDOWN_OVERRIDE="not-a-number" tick
COOLDOWN_OVERRIDE="not-a-number" tick
assert_eq "garbage cooldown never suppresses" 2 "$(telegram_count)"

echo "== out-of-session alert-only path throttles without restarting =="
rm -f "$TELEGRAM_LOG"; rm -rf "$STATE_DIR"; : > "$SYSTEMCTL_LOG"
cat > "$BIN_DIR/date" <<'EOF'
#!/usr/bin/env bash
now=$(cat "$EPOCH_FILE" 2>/dev/null || echo 1000000)
if [[ "$*" == "+%s" ]]; then
    echo "$now"
elif [[ "${1:-}" == "-d" && "${*: -1}" == "+%s" ]]; then
    echo "$now"
elif [[ "$*" == "+%u" ]]; then
    echo 6            # Saturday -> CME closed, alert-only branch
elif [[ "$*" == "+%H%M" ]]; then
    echo 1200
else
    /bin/date "$@"
fi
EOF
chmod +x "$BIN_DIR/date"
for _ in $(seq 1 5); do tick; done
assert_eq "5 out-of-session ticks deliver ONE page" 1 "$(telegram_count)"
assert_eq "out-of-session never restarts ralph-live" 0 "$(restart_count)"

echo "---"
echo "PASS=$PASS FAIL=$FAIL"
[[ "$FAIL" -eq 0 ]]
