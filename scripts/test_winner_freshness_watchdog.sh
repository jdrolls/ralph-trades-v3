#!/bin/bash
# Stub harness for winner_freshness_watchdog.sh (issue #1278).
# Runs entirely with fake psql/curl: no database and no network are touched.

set -uo pipefail
# Issue #2104: notify.sh defaults to RALPH_TELEGRAM_MODE=off (no Telegram send);
# this harness asserts on Telegram sends, so it runs in `all` mode.
export RALPH_TELEGRAM_MODE=all

WD_SCRIPT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/winner_freshness_watchdog.sh"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
BIN="$WORK/bin"
mkdir -p "$BIN"
TRANSCRIPT="$WORK/telegram.txt"
PSQL_CALLS="$WORK/psql-calls.txt"
: > "$TRANSCRIPT"
: > "$PSQL_CALLS"

PASS=0
FAIL=0
pass() { echo "  PASS: $1"; PASS=$((PASS + 1)); }
fail() { echo "  FAIL: $1"; FAIL=$((FAIL + 1)); }
line_count() { wc -l < "$1" | tr -d ' '; }

# fake curl records the URL-encoded Telegram text and returns the selected code.
cat > "$BIN/curl" <<'STUB'
#!/bin/bash
text=""
previous=""
for arg in "$@"; do
    if [[ "$previous" == "--data-urlencode" ]]; then
        text="$arg"
    fi
    previous="$arg"
done
[[ -z "$text" ]] || printf '%s\n' "$(printf '%s' "$text" | tr '\n' ' ')" >> "$STUB_TRANSCRIPT"
echo "${STUB_CURL_HTTP:-200}"
STUB
chmod +x "$BIN/curl"

# fake psql records every invocation, emits requested stdout, or returns failure.
cat > "$BIN/psql" <<'STUB'
#!/bin/bash
echo "psql $*" >> "$STUB_PSQL_CALLS"
if [[ "${STUB_PSQL_RC:-0}" -ne 0 ]]; then
    echo "psql: stub failure" >&2
    exit "$STUB_PSQL_RC"
fi
[[ -z "${STUB_PSQL_STDERR:-}" ]] || echo "$STUB_PSQL_STDERR" >&2
printf '%s\n' "${STUB_PSQL_OUT:-}"
STUB
chmod +x "$BIN/psql"

make_env() {
    local path="$1" mode="${2:-ok}"
    {
        echo "POSTGRES_HOST=127.0.0.1"
        echo "POSTGRES_PORT=5432"
        echo "POSTGRES_USER=ralph"
        echo "POSTGRES_PASSWORD=ralph"
        echo "POSTGRES_DB=ralph"
        if [[ "$mode" == "ok" ]]; then
            echo "TELEGRAM_BOT_TOKEN=stub-token"
            echo "TELEGRAM_CHAT_ID=stub-chat"
        fi
    } > "$path"
}

ENV_OK="$WORK/env.ok"
ENV_NOCREDS="$WORK/env.nocreds"
make_env "$ENV_OK"
make_env "$ENV_NOCREDS" nocreds
ENV_FILE="$ENV_OK"
STATE_DIR="$WORK/state"

run_wd() {
    PATH="$BIN:$PATH" \
    STUB_TRANSCRIPT="$TRANSCRIPT" \
    STUB_PSQL_CALLS="$PSQL_CALLS" \
    RALPH_ENV_FILE="$ENV_FILE" \
    RALPH_STATE_DIR="$STATE_DIR" \
    RALPH_PSQL_BIN="$BIN/psql" \
    bash "$WD_SCRIPT" > "$WORK/out.log" 2>&1
    echo "$?"
}

# T1: 78% stale fires and writes its 70-point bucket.
STATE_DIR="$WORK/state-t1"
STATE_FILE="$STATE_DIR/winner-freshness-alerted-at"
: > "$TRANSCRIPT"
RC=$(STUB_PSQL_OUT='20549|16170|2026-04-26T00:00:00' run_wd)
[[ "$RC" == 0 ]] && pass "T1 stale population exits 0" || fail "T1 expected 0, got $RC"
grep -q 'stale share 78%' "$TRANSCRIPT" && grep -q '2026-04-26T00:00:00' "$TRANSCRIPT" \
    && pass "T1 sends stale share and oldest vintage" || fail "T1 alert missing share or vintage"
[[ -f "$STATE_FILE" && "$(cat "$STATE_FILE")" == 70 ]] \
    && pass "T1 writes bucket 70" || fail "T1 state bucket missing/wrong"

# T2: same bucket is suppressed.
BEFORE=$(line_count "$TRANSCRIPT")
RC=$(STUB_PSQL_OUT='20549|16170|2026-04-26T00:00:00' run_wd)
AFTER=$(line_count "$TRANSCRIPT")
[[ "$RC" == 0 ]] && pass "T2 exits 0" || fail "T2 expected 0, got $RC"
[[ "$BEFORE" == "$AFTER" ]] && pass "T2 dedup suppresses second message" || fail "T2 sent duplicate"

# T3: 85% belongs to a new bucket and fires again.
RC=$(STUB_PSQL_OUT='200|170|2026-04-20T00:00:00' run_wd)
[[ "$RC" == 0 ]] && pass "T3 exits 0" || fail "T3 expected 0, got $RC"
[[ "$(cat "$STATE_FILE")" == 80 ]] && pass "T3 worsening updates bucket to 80" || fail "T3 did not update bucket"
[[ $(line_count "$TRANSCRIPT") -eq 2 ]] && pass "T3 sends new-bucket alert" || fail "T3 did not send second alert"

# T4: recovery clears prior state and does not send.
BEFORE=$(line_count "$TRANSCRIPT")
RC=$(STUB_PSQL_OUT='20000|100|2026-07-20T00:00:00' run_wd)
AFTER=$(line_count "$TRANSCRIPT")
[[ "$RC" == 0 ]] && pass "T4 fresh population exits 0" || fail "T4 expected 0, got $RC"
[[ ! -f "$STATE_FILE" ]] && pass "T4 recovery clears state" || fail "T4 left state file"
[[ "$BEFORE" == "$AFTER" ]] && pass "T4 sends no recovery alert" || fail "T4 unexpectedly alerted"

# T5: missing credentials fail loudly before the query or delivery.
ENV_FILE="$ENV_NOCREDS"
STATE_DIR="$WORK/state-t5"
BEFORE=$(line_count "$TRANSCRIPT")
RC=$(STUB_PSQL_OUT='200|170|2026-04-20T00:00:00' run_wd)
AFTER=$(line_count "$TRANSCRIPT")
[[ "$RC" == 1 ]] && pass "T5 missing credentials exits 1" || fail "T5 expected 1, got $RC"
[[ "$BEFORE" == "$AFTER" ]] && pass "T5 sends no message" || fail "T5 sent a message"

# T6: psql failure is a red unit, never a false Telegram.
ENV_FILE="$ENV_OK"
STATE_DIR="$WORK/state-t6"
BEFORE=$(line_count "$TRANSCRIPT")
RC=$(STUB_PSQL_RC=2 STUB_PSQL_OUT='ignored' run_wd)
AFTER=$(line_count "$TRANSCRIPT")
[[ "$RC" != 0 ]] && pass "T6 psql failure exits non-zero" || fail "T6 expected non-zero"
[[ "$BEFORE" == "$AFTER" ]] && pass "T6 sends no false alert" || fail "T6 sent a false alert"

# T7: small populations are explicitly not evidence of rot.
STATE_DIR="$WORK/state-t7"
BEFORE=$(line_count "$TRANSCRIPT")
RC=$(STUB_PSQL_OUT='5|5|2026-04-20T00:00:00' run_wd)
AFTER=$(line_count "$TRANSCRIPT")
[[ "$RC" == 0 ]] && pass "T7 small population exits 0" || fail "T7 expected 0, got $RC"
[[ "$BEFORE" == "$AFTER" ]] && pass "T7 sends no small-population alert" || fail "T7 alerted"

# T8: failed Telegram delivery leaves no dedup state so the next tick retries.
STATE_DIR="$WORK/state-t8"
STATE_FILE="$STATE_DIR/winner-freshness-alerted-at"
RC=$(STUB_CURL_HTTP=500 STUB_PSQL_OUT='200|170|2026-04-20T00:00:00' run_wd)
[[ "$RC" == 0 ]] && pass "T8 delivery failure exits 0" || fail "T8 expected 0, got $RC"
[[ ! -f "$STATE_FILE" ]] && pass "T8 failed delivery does not write state" || fail "T8 consumed dedup state"

# T9: malformed stdout is watchdog-impaired and does not alert.
STATE_DIR="$WORK/state-t9"
BEFORE=$(line_count "$TRANSCRIPT")
RC=$(STUB_PSQL_OUT='200|not-a-number|2026-04-20T00:00:00' run_wd)
AFTER=$(line_count "$TRANSCRIPT")
[[ "$RC" == 1 ]] && pass "T9 malformed output exits 1" || fail "T9 expected 1, got $RC"
[[ "$BEFORE" == "$AFTER" ]] && pass "T9 sends no malformed alert" || fail "T9 alerted"

# T10: bad tunables reject before fake psql is ever invoked.
STATE_DIR="$WORK/state-t10"
: > "$PSQL_CALLS"
BEFORE=$(line_count "$TRANSCRIPT")
RC=$(RALPH_WINNER_STALE_PCT_THRESHOLD=abc STUB_PSQL_OUT='200|170|2026-04-20T00:00:00' run_wd)
AFTER=$(line_count "$TRANSCRIPT")
[[ "$RC" == 1 ]] && pass "T10 invalid tunable exits 1" || fail "T10 expected 1, got $RC"
[[ ! -s "$PSQL_CALLS" ]] && pass "T10 invalid tunable never invokes psql" || fail "T10 invoked psql"
[[ "$BEFORE" == "$AFTER" ]] && pass "T10 sends no message" || fail "T10 alerted"

echo ""
echo "PASS=$PASS FAIL=$FAIL"
[[ "$FAIL" -eq 0 ]] || exit 1
