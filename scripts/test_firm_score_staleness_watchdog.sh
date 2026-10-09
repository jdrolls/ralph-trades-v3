#!/bin/bash
# Stub-harness for scripts/firm_score_staleness_watchdog.sh (issue #822).
#
# Drives the watchdog end-to-end with FAKE psql + curl so we exercise real
# control flow under `set -e` without touching a DB or Telegram. Asserts the
# behaviours the watchdog exists to guarantee:
#   T1  stale > threshold                -> fires Telegram + writes state, exit 0
#   T2  same scored_at again             -> dedup suppresses (no 2nd fire), exit 0
#   T3  fresh                            -> no fire + clears state, exit 0
#   T4  missing Telegram creds           -> exit 1 (loud, not silent)
#   T5  psql query failure               -> exit != 0, NO false fire
#   T6  empty winner_firm_scores table   -> exit 0, no fire
#   T7  stale but Telegram HTTP != 200   -> exit 0, state NOT written (retry next run)
#   T11 empty view + prepared epoch      -> fires (cutover chain is down)
#   P1-P6 per-firm freshness/dedup/failure handling (issue #2126)
#
# Run on any host (macOS dev included): no real psql/curl/DB needed.

set -uo pipefail
# Issue #2104: notify.sh defaults to RALPH_TELEGRAM_MODE=off (no Telegram send);
# this harness asserts on Telegram sends, so it runs in `all` mode.
export RALPH_TELEGRAM_MODE=all

WD_SCRIPT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/firm_score_staleness_watchdog.sh"
# Keep executable stubs under the checkout: some CI /tmp mounts are noexec.
WORK="$(mktemp -d "$PWD/.firm-score-watchdog-test.XXXXXX")"
BIN="$WORK/bin"; mkdir -p "$BIN"
TRANSCRIPT="$WORK/telegram.txt"; : > "$TRANSCRIPT"

PASS=0; FAIL=0
pass() { echo "  ✅ $1"; PASS=$((PASS+1)); }
fail() { echo "  ❌ $1"; FAIL=$((FAIL+1)); }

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
[ -n "$text" ] && echo "$text" >> "$STUB_TRANSCRIPT"
echo "${STUB_CURL_HTTP:-200}"
exit 0
STUB
chmod +x "$BIN/curl"

# --- fake psql: answers global and per-firm queries independently ---
cat > "$BIN/psql" <<'STUB'
#!/bin/bash
query="${*: -1}"
if [[ "$query" == *"GROUP BY firm"* ]]; then
    if [ "${STUB_PER_FIRM_PSQL_RC:-0}" -ne 0 ]; then
        echo "psql: per-firm query failed (stub)" >&2
        exit "${STUB_PER_FIRM_PSQL_RC}"
    fi
    echo "${STUB_PER_FIRM_PSQL_OUT:-}"
    exit 0
fi
if [ "${STUB_PSQL_RC:-0}" -ne 0 ]; then
    echo "psql: could not connect to server (stub)" >&2
    exit "${STUB_PSQL_RC}"
fi
# Optional stderr noise (server NOTICE/WARNING) — the watchdog must keep this OUT
# of the data capture (regression guard for the 2>&1 fold bug).
[ -n "${STUB_PSQL_STDERR:-}" ] && echo "${STUB_PSQL_STDERR}" >&2
echo "${STUB_PSQL_OUT}"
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

run_wd() {  # runs the watchdog with a shared env/state dir; captures rc + output
    PATH="$BIN:$PATH" \
    STUB_TRANSCRIPT="$TRANSCRIPT" \
    RALPH_ENV_FILE="$ENV_FILE" \
    RALPH_STATE_DIR="$STATE_DIR" \
    RALPH_PSQL_BIN="$BIN/psql" \
    bash "$WD_SCRIPT" > "$WORK/out.log" 2>&1
    echo $?
}

# ============================ T1: stale -> fire ============================
ENV_FILE="$WORK/env.ok"; make_env "$ENV_FILE"
STATE_DIR="$WORK/state1"
STATE_FILE="$STATE_DIR/firm-score-staleness-alerted-at"
: > "$TRANSCRIPT"
RC=$(STUB_PSQL_OUT="2026-06-09T01:35:00|864000" run_wd)   # 240h stale
[ "$RC" = "0" ] && pass "T1 exit 0" || fail "T1 exit $RC (out: $(cat "$WORK/out.log"))"
grep -q "Firm-scoring chain silent" "$TRANSCRIPT" && pass "T1 Telegram fired" || fail "T1 Telegram NOT fired"
[ -f "$STATE_FILE" ] && [ "$(cat "$STATE_FILE")" = "2026-06-09T01:35:00" ] \
    && pass "T1 state file written with observed scored_at" || fail "T1 state file wrong/missing"

# ==================== T2: same outage -> dedup suppress ====================
BEFORE=$(wc -l < "$TRANSCRIPT")
RC=$(STUB_PSQL_OUT="2026-06-09T01:35:00|864000" run_wd)
AFTER=$(wc -l < "$TRANSCRIPT")
[ "$RC" = "0" ] && pass "T2 exit 0" || fail "T2 exit $RC"
[ "$BEFORE" = "$AFTER" ] && pass "T2 dedup: no second Telegram" || fail "T2 dedup FAILED (fired again)"
grep -q "Suppressing" "$WORK/out.log" && pass "T2 logged suppression" || fail "T2 no suppression log"

# ========================= T3: fresh -> clear state =========================
RC=$(STUB_PSQL_OUT="2026-07-03T12:00:00|3600" run_wd)   # 1h stale
[ "$RC" = "0" ] && pass "T3 exit 0" || fail "T3 exit $RC"
[ ! -f "$STATE_FILE" ] && pass "T3 state file cleared on freshness" || fail "T3 state file NOT cleared"

# ======================= T4: missing creds -> exit 1 =======================
ENV_NOCREDS="$WORK/env.nocreds"; make_env "$ENV_NOCREDS" nocreds
STATE_DIR="$WORK/state4"
RC=$(ENV_FILE="$ENV_NOCREDS"; ENV_FILE="$ENV_NOCREDS" \
     STUB_PSQL_OUT="2026-06-09T01:35:00|864000" \
     bash -c 'PATH="'"$BIN"':$PATH" STUB_TRANSCRIPT="'"$TRANSCRIPT"'" RALPH_ENV_FILE="'"$ENV_NOCREDS"'" RALPH_STATE_DIR="'"$STATE_DIR"'" RALPH_PSQL_BIN="'"$BIN/psql"'" STUB_PSQL_OUT="2026-06-09T01:35:00|864000" bash "'"$WD_SCRIPT"'" >/dev/null 2>&1; echo $?')
[ "$RC" = "1" ] && pass "T4 missing creds -> exit 1" || fail "T4 expected exit 1, got $RC"

# ==================== T5: psql failure -> exit non-zero ====================
ENV_FILE="$WORK/env.ok"; STATE_DIR="$WORK/state5"
BEFORE=$(wc -l < "$TRANSCRIPT")
RC=$(STUB_PSQL_RC=2 STUB_PSQL_OUT="ignored" run_wd)
[ "$RC" != "0" ] && pass "T5 psql failure -> exit $RC (non-zero)" || fail "T5 expected non-zero exit"
AFTER=$(wc -l < "$TRANSCRIPT")
[ "$BEFORE" = "$AFTER" ] && pass "T5 no false Telegram on DB failure" || fail "T5 fired a false alert"

# ===================== T6: empty table -> exit 0, no fire =====================
STATE_DIR="$WORK/state6"
BEFORE=$(wc -l < "$TRANSCRIPT")
RC=$(STUB_PSQL_OUT="|-1" run_wd)
[ "$RC" = "0" ] && pass "T6 empty table -> exit 0" || fail "T6 exit $RC"
AFTER=$(wc -l < "$TRANSCRIPT")
[ "$BEFORE" = "$AFTER" ] && pass "T6 no fire on empty table" || fail "T6 fired on empty table"

# ============ T7: stale but Telegram HTTP 500 -> state NOT written ============
STATE_DIR="$WORK/state7"
STATE_FILE7="$STATE_DIR/firm-score-staleness-alerted-at"
RC=$(STUB_CURL_HTTP=500 STUB_PSQL_OUT="2026-06-09T01:35:00|864000" run_wd)
[ "$RC" = "0" ] && pass "T7 exit 0 (delivery failure is not fatal)" || fail "T7 exit $RC"
[ ! -f "$STATE_FILE7" ] && pass "T7 failed delivery did NOT consume dedup slot" || fail "T7 wrote state despite failed delivery"
grep -qi "NOT delivered\|FIRE-FAILED" "$WORK/out.log" && pass "T7 logged delivery failure" || fail "T7 no delivery-failure log"

# ===== T8: psql stderr noise containing '|' must NOT break parse/dedup (Forge HIGH) =====
STATE_DIR="$WORK/state8"
STATE_FILE8="$STATE_DIR/firm-score-staleness-alerted-at"
: > "$TRANSCRIPT"
RC=$(STUB_PSQL_STDERR="WARNING: idle | resetting" STUB_PSQL_OUT="2026-06-09T01:35:00|864000" run_wd)
[ "$RC" = "0" ] && pass "T8 exit 0 despite stderr noise" || fail "T8 aborted on stderr noise (rc=$RC): $(cat "$WORK/out.log")"
grep -q "Firm-scoring chain silent" "$TRANSCRIPT" && pass "T8 still fired (no missed alert on real outage)" || fail "T8 did NOT fire"
[ -f "$STATE_FILE8" ] && [ "$(cat "$STATE_FILE8")" = "2026-06-09T01:35:00" ] \
    && pass "T8 dedup key clean (stderr not folded into data)" || fail "T8 dedup key polluted/missing"

# ===== T9: a NEW outage (different scored_at) while state exists must fire again =====
STATE_DIR="$WORK/state9"
STATE_FILE9="$STATE_DIR/firm-score-staleness-alerted-at"
mkdir -p "$STATE_DIR"; echo "2026-06-01T01:00:00" > "$STATE_FILE9"   # prior alert (older outage)
: > "$TRANSCRIPT"
RC=$(STUB_PSQL_OUT="2026-06-23T23:59:00|500000" run_wd)   # different scored_at, still stale
[ "$RC" = "0" ] && pass "T9 exit 0" || fail "T9 exit $RC"
grep -q "Firm-scoring chain silent" "$TRANSCRIPT" && pass "T9 new outage fires (content-keyed, not file-existence)" || fail "T9 suppressed a NEW outage"
[ "$(cat "$STATE_FILE9")" = "2026-06-23T23:59:00" ] && pass "T9 state advanced to new scored_at" || fail "T9 state not advanced"

# ===== T10: blank psql stdout (exit 0) -> LOUD exit 1 with diagnostic, no false fire =====
STATE_DIR="$WORK/state10"
BEFORE=$(wc -l < "$TRANSCRIPT")
RC=$(STUB_PSQL_OUT="" run_wd)
[ "$RC" != "0" ] && pass "T10 blank stdout -> non-zero exit" || fail "T10 expected non-zero exit"
grep -qi "non-numeric staleness\|unexpected psql output" "$WORK/out.log" \
    && pass "T10 loud diagnostic logged (not a silent red unit)" || fail "T10 silent exit (no diagnostic)"
AFTER=$(wc -l < "$TRANSCRIPT")
[ "$BEFORE" = "$AFTER" ] && pass "T10 no false alert on blank stdout" || fail "T10 fired a false alert"

# ===== T11: empty current view with prepared epoch is a real outage =====
STATE_DIR="$WORK/state11"
STATE_FILE11="$STATE_DIR/firm-score-staleness-alerted-at"
: > "$TRANSCRIPT"
RC=$(STUB_PSQL_OUT="|-1|prepared" run_wd)
[ "$RC" = "0" ] && pass "T11 empty prepared view -> alert handled" || fail "T11 exit $RC"
grep -q "current view is empty" "$TRANSCRIPT" && pass "T11 Telegram fired" || fail "T11 Telegram NOT fired"
[ -f "$STATE_FILE11" ] && [ "$(cat "$STATE_FILE11")" = "empty-current-view:prepared" ] \
    && pass "T11 state file records epoch outage" || fail "T11 state file wrong/missing"

# ===== P1: globally fresh, one stale firm -> one per-firm alert + state =====
STATE_DIR="$WORK/state-p1"
PER_FIRM_STATE_FILE="$STATE_DIR/firm-score-per-firm-staleness-alerted"
: > "$TRANSCRIPT"
RC=$(STUB_PSQL_OUT="2026-07-03T12:00:00|3600" \
     STUB_PER_FIRM_PSQL_OUT="apex|2026-06-23T12:00:00|864000" run_wd)
[ "$RC" = "0" ] && pass "P1 exit 0" || fail "P1 exit $RC (out: $(cat "$WORK/out.log"))"
[ "$(grep -c "<b>Firm-scoring per-firm staleness</b>" "$TRANSCRIPT")" = "1" ] \
    && grep -q "apex: newest successful scored_at" "$TRANSCRIPT" \
    && pass "P1 one per-firm Telegram names apex" || fail "P1 per-firm Telegram missing/duplicated"
[ -f "$PER_FIRM_STATE_FILE" ] && [ "$(cat "$PER_FIRM_STATE_FILE")" = "apex@2026-06-23T12:00:00" ] \
    && pass "P1 per-firm state written" || fail "P1 per-firm state wrong/missing"

# ================= P2: same stale content -> dedup suppress =================
BEFORE=$(wc -l < "$TRANSCRIPT")
RC=$(STUB_PSQL_OUT="2026-07-03T12:00:00|3600" \
     STUB_PER_FIRM_PSQL_OUT="apex|2026-06-23T12:00:00|864000" run_wd)
AFTER=$(wc -l < "$TRANSCRIPT")
[ "$RC" = "0" ] && pass "P2 exit 0" || fail "P2 exit $RC"
[ "$BEFORE" = "$AFTER" ] && pass "P2 per-firm dedup suppresses" || fail "P2 per-firm dedup fired again"
grep -q "per-firm staleness already alerted" "$WORK/out.log" \
    && pass "P2 logged per-firm suppression" || fail "P2 no per-firm suppression log"

# ================== P3: all firms fresh -> clear per-firm state ==================
RC=$(STUB_PSQL_OUT="2026-07-03T12:00:00|3600" \
     STUB_PER_FIRM_PSQL_OUT="apex|2026-07-03T11:00:00|3600" run_wd)
[ "$RC" = "0" ] && pass "P3 exit 0" || fail "P3 exit $RC"
[ ! -f "$PER_FIRM_STATE_FILE" ] && pass "P3 fresh firms clear per-firm state" || fail "P3 per-firm state NOT cleared"

# ============ P4: global stale suppresses per-firm query/second page ============
STATE_DIR="$WORK/state-p4"
: > "$TRANSCRIPT"
RC=$(STUB_PSQL_OUT="2026-06-09T01:35:00|864000" \
     STUB_PER_FIRM_PSQL_OUT="apex|2026-06-09T01:35:00|864000" run_wd)
[ "$RC" = "0" ] && pass "P4 exit 0" || fail "P4 exit $RC"
[ "$(grep -c "<b>Firm-scoring chain silent" "$TRANSCRIPT")" = "1" ] \
    && ! grep -q "<b>Firm-scoring per-firm staleness</b>" "$TRANSCRIPT" \
    && pass "P4 global alert fires without per-firm double page" || fail "P4 double page or wrong alert"

# ================ P5: per-firm psql failure -> loud, no fire ================
STATE_DIR="$WORK/state-p5"
: > "$TRANSCRIPT"
RC=$(STUB_PSQL_OUT="2026-07-03T12:00:00|3600" STUB_PER_FIRM_PSQL_RC=2 run_wd)
[ "$RC" != "0" ] && pass "P5 per-firm psql failure -> non-zero" || fail "P5 expected non-zero exit"
[ "$(wc -l < "$TRANSCRIPT")" = "0" ] && pass "P5 no false Telegram" || fail "P5 fired a false alert"

# ============= P6: per-firm HTTP failure does not consume dedup slot =============
STATE_DIR="$WORK/state-p6"
PER_FIRM_STATE_FILE="$STATE_DIR/firm-score-per-firm-staleness-alerted"
: > "$TRANSCRIPT"
RC=$(STUB_CURL_HTTP=500 STUB_PSQL_OUT="2026-07-03T12:00:00|3600" \
     STUB_PER_FIRM_PSQL_OUT="apex|2026-06-23T12:00:00|864000" run_wd)
[ "$RC" = "0" ] && pass "P6 exit 0 (delivery failure is not fatal)" || fail "P6 exit $RC"
[ ! -f "$PER_FIRM_STATE_FILE" ] && pass "P6 failed per-firm delivery did NOT write state" || fail "P6 wrote per-firm state despite failed delivery"

echo ""
echo "════════════════════════════════════════"
echo "  PASS=$PASS  FAIL=$FAIL"
rm -rf "$WORK"
[ "$FAIL" -eq 0 ] || exit 1
