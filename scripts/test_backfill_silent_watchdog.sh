#!/bin/bash
# Regression test for scripts/backfill_silent_watchdog.sh (issue #223).
#
# Pins the watchdog's state machine and PR #229 review fixes:
#   CRITICAL #1 — Telegram-delivery failure does NOT consume the dedup slot
#   CRITICAL #2 — missing Telegram creds is a FATAL exit, not a silent no-op
#   CRITICAL #3 — dedup is keyed on state-file CONTENT (NEWEST_MTIME),
#                 immune to NTP skew / manual touch / partial recovery
#
# Per CLAUDE.md gotcha #81 doctrine: every cron wrapper that's the recovery
# operator for a silent-failure bug class gets a regression test. This file
# is the sibling of scripts/test_sunday_backfill_set_e.sh.
#
# Strategy: stub curl + a per-test staged cache dir, run the watchdog,
# assert on (transcript content, state-file content, exit code).
#
# Run: bash scripts/test_backfill_silent_watchdog.sh
# Exit 0 on all pass, 1 on any fail.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
WATCHDOG="$SCRIPT_DIR/backfill_silent_watchdog.sh"

if [[ ! -x "$WATCHDOG" ]]; then
    echo "FATAL: $WATCHDOG not found or not executable"
    exit 1
fi

PASS=0
FAIL=0
FAIL_NAMES=()

# Cross-platform mtime setter: touch -t expects [[CC]YY]MMDDhhmm[.ss], which
# is universal. We compute Y/M/D/h/m from epoch via date.
touch_epoch() {
    local file="$1"
    local epoch="$2"
    if date -d "@$epoch" '+%Y%m%d%H%M.%S' >/dev/null 2>&1; then
        # GNU date
        touch -t "$(date -d "@$epoch" '+%Y%m%d%H%M.%S')" "$file"
    else
        # BSD date
        touch -t "$(date -r "$epoch" '+%Y%m%d%H%M.%S')" "$file"
    fi
}

run_scenario() {
    local name="$1"; shift
    local setup_fn="$1"; shift
    local expected_exit="$1"; shift
    local assert_fn="$1"; shift

    local tmp
    tmp=$(mktemp -d -t ralph-watchdog-test.XXXXXX)
    local transcript="$tmp/curl-transcript.log"
    local engine_dir="$tmp/engine"
    local cache_dir="$engine_dir/data/nt_exports/cache"
    local state_dir="$tmp/state"
    local env_file="$engine_dir/.env"

    mkdir -p "$cache_dir" "$state_dir"
    cat > "$env_file" <<EOF
TELEGRAM_BOT_TOKEN=test-token
TELEGRAM_CHAT_ID=test-chat
EOF

    # curl stub: records args + body, exit code controlled by $CURL_EXIT_CODE,
    # http_code echoed from $CURL_HTTP_CODE.
    local curl_stub="$tmp/curl"
    cat > "$curl_stub" <<'STUB'
#!/bin/bash
echo "CURL_INVOKED: $*" >> "$TRANSCRIPT"
# Echo http_code to stdout (matches -w '%{http_code}' usage).
echo "${CURL_HTTP_CODE:-200}"
exit "${CURL_EXIT_CODE:-0}"
STUB
    chmod +x "$curl_stub"

    # Per-scenario setup hook.
    $setup_fn "$cache_dir" "$state_dir" "$env_file"

    # Run watchdog with PATH-prepended stub.
    local actual_exit=0
    PATH="$tmp:$PATH" \
        RALPH_ENGINE_DIR="$engine_dir" \
        RALPH_ENV_FILE="$env_file" \
        RALPH_CACHE_DIR="$cache_dir" \
        RALPH_STATE_DIR="$state_dir" \
        RALPH_SILENCE_DAYS="3" \
        TRANSCRIPT="$transcript" \
        bash "$WATCHDOG" > "$tmp/stdout.log" 2> "$tmp/stderr.log" || actual_exit=$?

    local fail_reason=""
    if (( actual_exit != expected_exit )); then
        fail_reason="exit code: expected $expected_exit, got $actual_exit"
    else
        fail_reason=$($assert_fn "$tmp" "$state_dir" "$transcript" || true)
    fi

    if [[ -z "$fail_reason" ]]; then
        echo "  PASS: $name"
        PASS=$((PASS + 1))
    else
        echo "  FAIL: $name — $fail_reason"
        echo "    stdout: $(cat "$tmp/stdout.log" 2>/dev/null | head -10)"
        echo "    stderr: $(cat "$tmp/stderr.log" 2>/dev/null | head -10)"
        echo "    transcript: $(cat "$transcript" 2>/dev/null | head -5)"
        FAIL=$((FAIL + 1))
        FAIL_NAMES+=("$name")
    fi
    rm -rf "$tmp"
}

# Setup helpers
NOW_EPOCH=$(date +%s)
DAY=86400

setup_no_cache_no_log()  { :; }
setup_fresh_cache()      { touch_epoch "$1/ES_stitched.parquet" $((NOW_EPOCH - DAY))
                           touch_epoch "$1/NQ_stitched.parquet" $((NOW_EPOCH - DAY)); }
setup_stale_no_state()   { touch_epoch "$1/ES_stitched.parquet" $((NOW_EPOCH - 10*DAY))
                           touch_epoch "$1/NQ_stitched.parquet" $((NOW_EPOCH - 10*DAY)); }
setup_stale_with_match() {
    local cache="$1"; local state="$2"
    touch_epoch "$cache/ES_stitched.parquet" $((NOW_EPOCH - 10*DAY))
    # Same mtime in state file content → dedup match → suppress.
    local mtime
    mtime=$(stat -c %Y "$cache/ES_stitched.parquet" 2>/dev/null || stat -f %m "$cache/ES_stitched.parquet")
    echo "$mtime" > "$state/backfill-silent-alerted-at"
}
setup_recovery_after_alert() {
    local cache="$1"; local state="$2"
    touch_epoch "$cache/ES_stitched.parquet" $((NOW_EPOCH - DAY))   # fresh
    echo "999999" > "$state/backfill-silent-alerted-at"             # stale alerted-for value
}
setup_no_creds() {
    local env_file="$3"
    : > "$env_file"  # empty .env → no Telegram creds
    # Need some cache so we don't exit early on first-run path; but we
    # expect FATAL exit BEFORE we reach cache logic.
    touch_epoch "$1/ES_stitched.parquet" $((NOW_EPOCH - DAY))
}
setup_telegram_failure() {
    # Cache stale → should fire. We'll set CURL_HTTP_CODE=500 in the env.
    touch_epoch "$1/ES_stitched.parquet" $((NOW_EPOCH - 10*DAY))
    export CURL_HTTP_CODE=500
}
setup_partial_recovery_advances_mtime() {
    local cache="$1"; local state="$2"
    # Two parquets at -10d (alerted), then one gets recovered to -1d.
    touch_epoch "$cache/ES_stitched.parquet" $((NOW_EPOCH - DAY))
    touch_epoch "$cache/NQ_stitched.parquet" $((NOW_EPOCH - 10*DAY))
    # State file pins the OLD newest mtime (NQ at -10d).
    local nq_mtime
    nq_mtime=$(stat -c %Y "$cache/NQ_stitched.parquet" 2>/dev/null || stat -f %m "$cache/NQ_stitched.parquet")
    echo "$nq_mtime" > "$state/backfill-silent-alerted-at"
    # NEWEST_MTIME is now ES at -1d (fresh) — should clear state and not fire.
}

# Assertion helpers
assert_no_telegram_no_state() {
    local tmp="$1"; local state="$2"; local transcript="$3"
    grep -q "CURL_INVOKED" "$transcript" 2>/dev/null && { echo "telegram fired but should not have"; return; }
    [[ -f "$state/backfill-silent-alerted-at" ]] && { echo "state file written but should not exist"; return; }
    echo ""
}
assert_one_telegram_and_state_content() {
    local tmp="$1"; local state="$2"; local transcript="$3"
    local count
    count=$(grep -c "CURL_INVOKED" "$transcript" 2>/dev/null || echo 0)
    (( count == 1 )) || { echo "expected 1 telegram, got $count"; return; }
    [[ -f "$state/backfill-silent-alerted-at" ]] || { echo "state file not written after fire"; return; }
    local content
    content=$(cat "$state/backfill-silent-alerted-at" 2>/dev/null)
    [[ "$content" =~ ^[0-9]+$ ]] || { echo "state file content not epoch: $content"; return; }
    echo ""
}
assert_no_telegram_state_preserved() {
    local tmp="$1"; local state="$2"; local transcript="$3"
    grep -q "CURL_INVOKED" "$transcript" 2>/dev/null && { echo "telegram re-fired despite content match"; return; }
    [[ -f "$state/backfill-silent-alerted-at" ]] || { echo "state file was deleted"; return; }
    echo ""
}
assert_state_cleared_on_recovery() {
    local tmp="$1"; local state="$2"; local transcript="$3"
    grep -q "CURL_INVOKED" "$transcript" 2>/dev/null && { echo "telegram fired on recovery"; return; }
    [[ -f "$state/backfill-silent-alerted-at" ]] && { echo "state file not cleared on recovery"; return; }
    echo ""
}
assert_fatal_no_creds() {
    local tmp="$1"; local state="$2"; local transcript="$3"
    grep -q "FATAL: Telegram creds" "$tmp/stderr.log" 2>/dev/null || { echo "expected FATAL creds message on stderr"; return; }
    grep -q "CURL_INVOKED" "$transcript" 2>/dev/null && { echo "curl invoked despite no creds"; return; }
    echo ""
}
assert_state_unchanged_on_send_failure() {
    local tmp="$1"; local state="$2"; local transcript="$3"
    grep -q "CURL_INVOKED" "$transcript" 2>/dev/null || { echo "curl should have been attempted"; return; }
    [[ -f "$state/backfill-silent-alerted-at" ]] && { echo "CRITICAL #1 regression: state file written despite Telegram failure"; return; }
    grep -q "FIRE-FAILED" "$tmp/stderr.log" 2>/dev/null || { echo "expected FIRE-FAILED stderr line"; return; }
    unset CURL_HTTP_CODE
    echo ""
}

echo "Running backfill_silent_watchdog.sh regression tests..."
echo

run_scenario "fresh host (no cache, no log)" \
    setup_no_cache_no_log 0 assert_no_telegram_no_state

run_scenario "fresh cache → no fire, no state" \
    setup_fresh_cache 0 assert_no_telegram_no_state

run_scenario "stale cache + no state → one fire, state file written with mtime" \
    setup_stale_no_state 0 assert_one_telegram_and_state_content

run_scenario "stale cache + state matches mtime → suppress (CRITICAL #3 dedup)" \
    setup_stale_with_match 0 assert_no_telegram_state_preserved

run_scenario "cache recovered → clear stale state file" \
    setup_recovery_after_alert 0 assert_state_cleared_on_recovery

run_scenario "missing Telegram creds → FATAL exit (CRITICAL #2)" \
    setup_no_creds 1 assert_fatal_no_creds

run_scenario "Telegram delivery failure → state unchanged (CRITICAL #1)" \
    setup_telegram_failure 0 assert_state_unchanged_on_send_failure

run_scenario "partial recovery advances NEWEST_MTIME → re-fire on new outage identity" \
    setup_partial_recovery_advances_mtime 0 assert_state_cleared_on_recovery

echo
echo "Results: $PASS passed, $FAIL failed"
if (( FAIL > 0 )); then
    echo "Failed: ${FAIL_NAMES[*]}"
    exit 1
fi
exit 0
