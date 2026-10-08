#!/bin/bash
# Stub-harness for scripts/funnel_freshness_watchdog.sh (issue #883).
#
# Drives the multi-stage watchdog end-to-end with FAKE psql + curl so we exercise
# real control flow under `set -e` without touching a DB or Telegram. The fake
# psql emits one line per stage (<stage>|<iso>|<seconds_stale>), mirroring the
# real single query's output. Asserts the behaviours the watchdog guarantees:
#   T1  one stage stale                     -> fires ONE Telegram for it + writes state, exit 0
#   T2  same run again                      -> per-stage dedup suppresses, exit 0
#   T3  that stage fresh                    -> no fire + clears its state, exit 0
#   T4  missing Telegram creds              -> exit 1 (loud, not silent)
#   T5  psql query failure                  -> exit != 0, NO false fire
#   T6  all stages empty (|-1)              -> exit 0, no fire
#   T7  stale but Telegram HTTP != 200      -> exit 0, state NOT written (retry next run)
#   T8  psql stderr noise containing '|'    -> still fires, dedup key clean
#   T9  new outage (max_ts advanced)        -> fires again (content-keyed, not file-existence)
#   T10 blank psql stdout                   -> LOUD exit 1, no false fire
#   T11 two stages stale at once            -> exactly ONE Telegram per stale stage (no storm)
#   T12 per-stage independence              -> fresh stage clears while stale stage stays alerted
#   T13 rate collapse                       -> fires once, dedups, clears on recovery
#
# Run on any host (macOS dev included): no real psql/curl/DB needed.

set -uo pipefail
# Issue #2104: notify.sh defaults to RALPH_TELEGRAM_MODE=off (no Telegram send);
# this harness asserts on Telegram sends, so it runs in `all` mode.
export RALPH_TELEGRAM_MODE=all

WD_SCRIPT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/funnel_freshness_watchdog.sh"
WORK="$(mktemp -d)"
BIN="$WORK/bin"; mkdir -p "$BIN"
TRANSCRIPT="$WORK/telegram.txt"; : > "$TRANSCRIPT"

PASS=0; FAIL=0
pass() { echo "  ✅ $1"; PASS=$((PASS+1)); }
fail() { echo "  ❌ $1"; FAIL=$((FAIL+1)); }

# Fresh/stale second-counts relative to the DEFAULT thresholds
# (bench 48h, exec_verify 96h, edge 72h, linker 72h).
FRESH=3600            # 1h — under every threshold
STALE_BENCH=360000    # 100h — over bench 48h
STALE_EXEC=720000     # 200h — over exec_verify 96h
STALE_EDGE=360000     # 100h — over edge 72h

# --- fake curl: records the POSTed message, prints the http code (as -w does) ---
cat > "$BIN/curl" <<'STUB'
#!/bin/bash
text=""
prev=""
for a in "$@"; do
    case "$prev" in
        --data-urlencode) text="$a" ;;
    esac
    prev="$a"
done
[ -n "$text" ] && printf '%s\n' "$(printf '%s' "$text" | tr '\n' ' ')" >> "$STUB_TRANSCRIPT"
echo "${STUB_CURL_HTTP:-200}"
exit 0
STUB
chmod +x "$BIN/curl"

# --- fake psql: emits $STUB_PSQL_OUT (multi-line) or fails with $STUB_PSQL_RC ---
cat > "$BIN/psql" <<'STUB'
#!/bin/bash
if [ "${STUB_PSQL_RC:-0}" -ne 0 ]; then
    echo "psql: could not connect to server (stub)" >&2
    exit "${STUB_PSQL_RC}"
fi
[ -n "${STUB_PSQL_STDERR:-}" ] && echo "${STUB_PSQL_STDERR}" >&2
case "$*" in
  *matched_trades_per_enabled_verifying_seat_milli*) printf '%s\n' "${STUB_PSQL_RATE_OUT}" ;;
  *) printf '%s\n' "${STUB_PSQL_OUT}" ;;
esac
exit 0
STUB
chmod +x "$BIN/psql"

make_env() {  # $1 = env file path; include Telegram creds unless $2 == nocreds
    local f="$1"
    {
        echo "POSTGRES_HOST=127.0.0.1"
        echo "POSTGRES_PORT=5432"
        echo "POSTGRES_USER=ralph"
        echo "POSTGRES_PASSWORD=ralph"
        echo "POSTGRES_DB=ralph"
        if [ "${2:-}" != "nocreds" ]; then
            echo "TELEGRAM_BOT_TOKEN=stub-token"
            echo "TELEGRAM_CHAT_ID=stub-chat"
        fi
    } > "$f"
}

# Build a 4-stage psql output block. Args: bench_secs exec_secs edge_secs linker_secs
# A negative arg emits an empty/(-1) "no rows" line for that stage.
rows() {
    local bs="$1" es="$2" gs="$3" ls="$4"
    emit_row bench_enroll  "$bs"
    emit_row exec_verify   "$es"
    emit_row edge_validate "$gs"
    emit_row linker        "$ls"
}
rate_rows() { # fleet current previous, per-seat-milli current previous, pace current previous, verdicts current previous
    local fc="$1" fp="$2" sc="$3" sp="$4" pc="$5" pp="$6" vc="$7" vp="$8"
    echo "rate|matched_trades_fleet|$fc|$fp|10"
    echo "rate|matched_trades_per_enabled_verifying_seat_milli|$sc|$sp|10"
    echo "rate|seats_on_pace|$pc|$pp|10"
    echo "rate|execution_verdicts|$vc|$vp|10"
}
# Default quiet snapshot: insufficient baselines, so ordinary freshness tests do
# not create synthetic rate alerts.
RATE_OK="$(rate_rows 0 0 0 0 0 0 0 0)"
emit_row() {  # stage, seconds (negative => empty/-1)
    if [ "$2" -lt 0 ]; then
        echo "$1||-1"
    else
        # A stable synthetic iso derived from the seconds value (dedup key).
        echo "$1|2026-01-01T00:00:$(printf '%02d' $(( $2 % 60 )))|$2"
    fi
}

run_wd() {  # runs the watchdog with a shared env/state dir; captures rc + output
    PATH="$BIN:$PATH" \
    STUB_TRANSCRIPT="$TRANSCRIPT" \
    RALPH_ENV_FILE="$ENV_FILE" \
    RALPH_STATE_DIR="$STATE_DIR" \
    RALPH_PSQL_BIN="$BIN/psql" \
    STUB_PSQL_OUT="${PSQL_OUT:-}" \
    STUB_PSQL_RATE_OUT="${PSQL_RATE_OUT:-$RATE_OK}" \
    STUB_PSQL_RC="${PSQL_RC:-0}" \
    STUB_PSQL_STDERR="${PSQL_STDERR:-}" \
    STUB_CURL_HTTP="${CURL_HTTP:-200}" \
    bash "$WD_SCRIPT" > "$WORK/out.log" 2>&1
    echo $?
}

ENV_OK="$WORK/env.ok"; make_env "$ENV_OK"

# ================= T1: one stage (exec_verify) stale -> one fire =================
ENV_FILE="$ENV_OK"; STATE_DIR="$WORK/state1"
SF_EXEC="$STATE_DIR/funnel-freshness-exec_verify-alerted-at"
: > "$TRANSCRIPT"
RC=$(PSQL_OUT="$(rows $FRESH $STALE_EXEC $FRESH $FRESH)" run_wd)
[ "$RC" = "0" ] && pass "T1 exit 0" || fail "T1 exit $RC (out: $(cat "$WORK/out.log"))"
[ "$(wc -l < "$TRANSCRIPT" | tr -d ' ')" = "1" ] && pass "T1 exactly one Telegram" || fail "T1 wrong Telegram count ($(wc -l < "$TRANSCRIPT"))"
grep -q "Execution-verify" "$TRANSCRIPT" && pass "T1 names the stalled stage" || fail "T1 message missing stage name"
[ -f "$SF_EXEC" ] && pass "T1 exec_verify state written" || fail "T1 state file missing"

# ==================== T2: same run -> per-stage dedup ====================
BEFORE=$(wc -l < "$TRANSCRIPT")
RC=$(PSQL_OUT="$(rows $FRESH $STALE_EXEC $FRESH $FRESH)" run_wd)
AFTER=$(wc -l < "$TRANSCRIPT")
[ "$RC" = "0" ] && pass "T2 exit 0" || fail "T2 exit $RC"
[ "$BEFORE" = "$AFTER" ] && pass "T2 dedup: no second Telegram" || fail "T2 dedup FAILED"
grep -q "Suppressing" "$WORK/out.log" && pass "T2 logged suppression" || fail "T2 no suppression log"

# ==================== T3: exec_verify fresh -> clears state ====================
RC=$(PSQL_OUT="$(rows $FRESH $FRESH $FRESH $FRESH)" run_wd)
[ "$RC" = "0" ] && pass "T3 exit 0" || fail "T3 exit $RC"
[ ! -f "$SF_EXEC" ] && pass "T3 state cleared on freshness" || fail "T3 state NOT cleared"

# ==================== T4: missing creds -> exit 1 ====================
ENV_NOCREDS="$WORK/env.nocreds"; make_env "$ENV_NOCREDS" nocreds
ENV_FILE="$ENV_NOCREDS"; STATE_DIR="$WORK/state4"
RC=$(PSQL_OUT="$(rows $FRESH $STALE_EXEC $FRESH $FRESH)" run_wd)
[ "$RC" = "1" ] && pass "T4 missing creds -> exit 1" || fail "T4 expected 1, got $RC"
ENV_FILE="$ENV_OK"

# ==================== T5: psql failure -> exit non-zero, no fire ====================
ENV_FILE="$ENV_OK"; STATE_DIR="$WORK/state5"
BEFORE=$(wc -l < "$TRANSCRIPT")
RC=$(PSQL_RC=2 PSQL_OUT="ignored" run_wd)
[ "$RC" != "0" ] && pass "T5 psql failure -> exit $RC" || fail "T5 expected non-zero"
AFTER=$(wc -l < "$TRANSCRIPT")
[ "$BEFORE" = "$AFTER" ] && pass "T5 no false Telegram on DB failure" || fail "T5 fired falsely"

# ==================== T6: all stages empty -> exit 0, no fire ====================
STATE_DIR="$WORK/state6"
BEFORE=$(wc -l < "$TRANSCRIPT")
RC=$(PSQL_OUT="$(rows -1 -1 -1 -1)" run_wd)
[ "$RC" = "0" ] && pass "T6 empty stages -> exit 0" || fail "T6 exit $RC"
AFTER=$(wc -l < "$TRANSCRIPT")
[ "$BEFORE" = "$AFTER" ] && pass "T6 no fire on empty stages" || fail "T6 fired on empty"
grep -q "has no rows yet" "$WORK/out.log" && pass "T6 logged skip" || fail "T6 no skip log"

# ============ T7: stale but Telegram HTTP 500 -> state NOT written ============
STATE_DIR="$WORK/state7"
SF7="$STATE_DIR/funnel-freshness-exec_verify-alerted-at"
RC=$(CURL_HTTP=500 PSQL_OUT="$(rows $FRESH $STALE_EXEC $FRESH $FRESH)" run_wd)
[ "$RC" = "0" ] && pass "T7 exit 0 (delivery failure not fatal)" || fail "T7 exit $RC"
[ ! -f "$SF7" ] && pass "T7 failed delivery did NOT consume dedup slot" || fail "T7 wrote state despite failure"
grep -qi "NOT delivered\|FIRE-FAILED" "$WORK/out.log" && pass "T7 logged delivery failure" || fail "T7 no failure log"

# ===== T8: psql stderr noise containing '|' must NOT break parse/dedup =====
STATE_DIR="$WORK/state8"
SF8="$STATE_DIR/funnel-freshness-exec_verify-alerted-at"
: > "$TRANSCRIPT"
RC=$(PSQL_STDERR="WARNING: idle | resetting connection" PSQL_OUT="$(rows $FRESH $STALE_EXEC $FRESH $FRESH)" run_wd)
[ "$RC" = "0" ] && pass "T8 exit 0 despite stderr noise" || fail "T8 aborted (rc=$RC): $(cat "$WORK/out.log")"
grep -q "Execution-verify" "$TRANSCRIPT" && pass "T8 still fired (no missed alert)" || fail "T8 did NOT fire"
[ -f "$SF8" ] && pass "T8 dedup key clean (stderr not folded in)" || fail "T8 state polluted/missing"

# ===== T9: a NEW outage (different max_ts) while state exists must fire again =====
STATE_DIR="$WORK/state9"; mkdir -p "$STATE_DIR"
SF9="$STATE_DIR/funnel-freshness-exec_verify-alerted-at"
echo "2026-01-01T00:00:00" > "$SF9"   # prior alert (older outage)
: > "$TRANSCRIPT"
# STALE_EXEC=720000 -> iso second = 720000 % 60 = 0 ... collides with prior key!
# Use a distinct stale value whose iso-second differs to model a NEW max_ts.
NEWSTALE=720011
RC=$(PSQL_OUT="$(rows $FRESH $NEWSTALE $FRESH $FRESH)" run_wd)
[ "$RC" = "0" ] && pass "T9 exit 0" || fail "T9 exit $RC"
grep -q "Execution-verify" "$TRANSCRIPT" && pass "T9 new outage fires (content-keyed)" || fail "T9 suppressed a NEW outage"
[ "$(cat "$SF9")" != "2026-01-01T00:00:00" ] && pass "T9 state advanced to new max_ts" || fail "T9 state not advanced"

# ===== T10: blank psql stdout -> LOUD exit 1, no false fire =====
STATE_DIR="$WORK/state10"
BEFORE=$(wc -l < "$TRANSCRIPT")
RC=$(PSQL_OUT="" run_wd)
[ "$RC" != "0" ] && pass "T10 blank stdout -> non-zero exit" || fail "T10 expected non-zero"
grep -qi "no stage rows\|watchdog impaired" "$WORK/out.log" && pass "T10 loud diagnostic logged" || fail "T10 silent exit"
AFTER=$(wc -l < "$TRANSCRIPT")
[ "$BEFORE" = "$AFTER" ] && pass "T10 no false alert on blank stdout" || fail "T10 fired falsely"

# ===== T11: two stages stale at once -> exactly one Telegram per stale stage =====
STATE_DIR="$WORK/state11"
: > "$TRANSCRIPT"
RC=$(PSQL_OUT="$(rows $STALE_BENCH $STALE_EXEC $FRESH $FRESH)" run_wd)
[ "$RC" = "0" ] && pass "T11 exit 0" || fail "T11 exit $RC"
[ "$(wc -l < "$TRANSCRIPT" | tr -d ' ')" = "2" ] && pass "T11 exactly 2 Telegrams (one per stale stage)" || fail "T11 wrong count ($(wc -l < "$TRANSCRIPT"))"
grep -q "Bench enroll" "$TRANSCRIPT" && grep -q "Execution-verify" "$TRANSCRIPT" && pass "T11 both stalled stages named" || fail "T11 missing a stage"

# ===== T12: per-stage independence — bench stays alerted while it recovers only exec =====
# From T11 state: bench + exec both alerted. Now bench still stale, exec fresh.
BEFORE=$(wc -l < "$TRANSCRIPT")
RC=$(PSQL_OUT="$(rows $STALE_BENCH $FRESH $FRESH $FRESH)" run_wd)
AFTER=$(wc -l < "$TRANSCRIPT")
[ "$RC" = "0" ] && pass "T12 exit 0" || fail "T12 exit $RC"
[ "$BEFORE" = "$AFTER" ] && pass "T12 bench dedup holds (no re-fire) while exec recovered" || fail "T12 re-fired bench"
[ ! -f "$STATE_DIR/funnel-freshness-exec_verify-alerted-at" ] && pass "T12 exec state cleared independently" || fail "T12 exec state not cleared"
[ -f "$STATE_DIR/funnel-freshness-bench_enroll-alerted-at" ] && pass "T12 bench state retained independently" || fail "T12 bench state lost"

# ===== T13: synthetic 7d throughput collapse fires once and clears on recovery =====
STATE_DIR="$WORK/state13"
RATE_STATE="$STATE_DIR/funnel-evidence-rate-matched_trades_fleet-collapse-active"
: > "$TRANSCRIPT"
COLLAPSED_RATES="$(rate_rows 2 10 600 1000 4 5 0 0)"
RECOVERED_RATES="$(rate_rows 6 10 600 1000 4 5 0 0)"
RC=$(PSQL_OUT="$(rows $FRESH $FRESH $FRESH $FRESH)" PSQL_RATE_OUT="$COLLAPSED_RATES" run_wd)
[ "$RC" = "0" ] && pass "T13 collapse run exit 0" || fail "T13 collapse run exit $RC"
[ "$(wc -l < "$TRANSCRIPT" | tr -d ' ')" = "1" ] && pass "T13 collapse fires exactly once" || fail "T13 collapse wrong alert count"
grep -q "Funnel evidence-rate collapse" "$TRANSCRIPT" && pass "T13 identifies synthetic rate collapse" || fail "T13 missing rate-collapse message"
[ -f "$RATE_STATE" ] && pass "T13 rate state written" || fail "T13 rate state missing"
BEFORE=$(wc -l < "$TRANSCRIPT")
RC=$(PSQL_OUT="$(rows $FRESH $FRESH $FRESH $FRESH)" PSQL_RATE_OUT="$COLLAPSED_RATES" run_wd)
AFTER=$(wc -l < "$TRANSCRIPT")
[ "$RC" = "0" ] && [ "$BEFORE" = "$AFTER" ] && pass "T13 same collapse dedups" || fail "T13 collapse dedup failed"
RC=$(PSQL_OUT="$(rows $FRESH $FRESH $FRESH $FRESH)" PSQL_RATE_OUT="$RECOVERED_RATES" run_wd)
[ "$RC" = "0" ] && [ ! -f "$RATE_STATE" ] && pass "T13 recovery clears rate state" || fail "T13 recovery did not clear state"

echo ""
echo "════════════════════════════════════════"
echo "  PASS=$PASS  FAIL=$FAIL"
rm -rf "$WORK"
[ "$FAIL" -eq 0 ] || exit 1
