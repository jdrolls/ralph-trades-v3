#!/bin/bash
# Hermetic regression test for the active-instrument cache watchdog (#1199, #1342).
#
# The parquet MEASUREMENT step is stubbed (it needs pandas); the severity/suppression
# DECISION step runs the real scripts/cache_watchdog_decide.py, so every band, escalation
# and re-alert assertion below exercises production logic rather than a mock of it.
set -uo pipefail
# Issue #2104: notify.sh defaults to RALPH_TELEGRAM_MODE=off (no Telegram send);
# this harness asserts on Telegram sends, so it runs in `all` mode.
export RALPH_TELEGRAM_MODE=all

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
WATCHDOG="$SCRIPT_DIR/backfill_silent_watchdog.sh"
DECIDER="$SCRIPT_DIR/cache_watchdog_decide.py"
BASH_RUNNER=(bash)
if shopt -s patsub_replacement 2>/dev/null; then
    BASH_RUNNER=(bash -O patsub_replacement)
fi
REAL_PYTHON="${RALPH_TEST_PYTHON:-python3}"
if ! command -v "$REAL_PYTHON" >/dev/null 2>&1; then
    echo "SKIP: no python3 available to run $DECIDER" >&2
    exit 0
fi
PASS=0
FAIL=0

ok() { echo "  PASS: $1"; PASS=$((PASS + 1)); }
bad() { echo "  FAIL: $1"; FAIL=$((FAIL + 1)); }

make_fixture() {
    T="$(mktemp -d)"
    mkdir -p "$T/engine/data/nt_exports/cache" "$T/state" "$T/bin"
    printf 'TELEGRAM_BOT_TOKEN=test-token\nTELEGRAM_CHAT_ID=test-chat\n' >"$T/engine/.env"
    touch "$T/engine/data/nt_exports/cache/ES_stitched.parquet"
    touch "$T/engine/data/nt_exports/cache/NQ_stitched.parquet"
    cat >"$T/bin/psql" <<'EOF'
#!/bin/bash
if [[ "$*" == *live_strategies* ]]; then
    [[ "${SEAT_QUERY_FAIL:-0}" == 1 ]] && exit 7
    printf '%s' "${STUB_SEAT_ROWS:-}"
    [[ -n "${STUB_SEAT_ROWS:-}" ]] && printf '\n'
    exit 0
fi
[[ "${CASE_MODE:-}" == query-fail ]] && exit 7
printf 'ES\nNQ\n'
EOF
    # Stubs ONLY the pandas measurement pass. MEASURE|<sym>|<status>|<span>|<end_age>
    cat >"$T/bin/python" <<'EOF'
#!/bin/bash
case "${CASE_MODE:-healthy}" in
  healthy)      printf 'MEASURE|ES|ok|400.0|0.5\nMEASURE|NQ|ok|400.0|0.5\n' ;;
  thin)         printf 'MEASURE|ES|ok|400.0|0.5\nMEASURE|NQ|ok|27.0|0.5\n' ;;
  near-target)  printf 'MEASURE|ES|ok|400.0|0.5\nMEASURE|NQ|ok|299.0|0.5\n' ;;
  degraded)     printf 'MEASURE|ES|ok|400.0|0.5\nMEASURE|NQ|ok|100.0|0.5\n' ;;
  stale-end)    printf 'MEASURE|ES|ok|400.0|4.0\nMEASURE|NQ|ok|400.0|0.5\n' ;;
  missing)      printf 'MEASURE|ES|ok|400.0|0.5\nMEASURE|NQ|missing||\n' ;;
  unreadable)   printf 'MEASURE|ES|ok|400.0|0.5\nMEASURE|NQ|unreadable=ValueError||\n' ;;
  changed)      printf 'MEASURE|ES|missing||\nMEASURE|NQ|ok|27.0|0.5\n' ;;
  escape)       printf 'MEASURE|ES|unreadable=A<B&C>D||\nMEASURE|NQ|ok|400.0|0.5\n' ;;
  empty-out)    : ;;
  crash)        exit 3 ;;
  *) exit 9 ;;
esac
EOF
    cat >"$T/bin/curl" <<'EOF'
#!/bin/bash
echo "CURL_INVOKED $*" >>"$CURL_LOG"
for arg in "$@"; do
  [[ "$arg" == text=* ]] && printf '%s\n' "${arg#text=}" >>"$CURL_TEXT_LOG"
done
printf '%s\n' "${CURL_HTTP_CODE:-200}"
exit "${CURL_EXIT_CODE:-0}"
EOF
    chmod +x "$T/bin/"*
}

run_watchdog() {
    local mode="$1"
    CASE_MODE="$mode" CURL_LOG="$T/curl.log" CURL_TEXT_LOG="$T/curl-text.log" PATH="$T/bin:$PATH" \
      STUB_SEAT_ROWS="${STUB_SEAT_ROWS:-}" SEAT_QUERY_FAIL="${SEAT_QUERY_FAIL:-0}" \
      TELEGRAM_BOT_TOKEN='' TELEGRAM_CHAT_ID='' \
      RALPH_ENGINE_DIR="$T/engine" RALPH_ENV_FILE="$T/engine/.env" \
      RALPH_CACHE_DIR="$T/engine/data/nt_exports/cache" RALPH_STATE_DIR="$T/state" \
      RALPH_WATCHDOG_PSQL="$T/bin/psql" RALPH_WATCHDOG_PYTHON="$T/bin/python" \
      RALPH_WATCHDOG_DECIDE_PYTHON="$REAL_PYTHON" \
      RALPH_NOTIFY_PYTHON="${RALPH_NOTIFY_PYTHON:-}" NOTIFY_PY_LOG="${NOTIFY_PY_LOG:-}" \
      RALPH_WATCHDOG_HEARTBEAT_RUNS="${RALPH_WATCHDOG_HEARTBEAT_RUNS:-7}" \
      RALPH_WATCHDOG_SPAN_DROP_DAYS="${RALPH_WATCHDOG_SPAN_DROP_DAYS:-30}" \
      RALPH_WATCHDOG_CRITICAL_REFIRE_HOURS="${RALPH_WATCHDOG_CRITICAL_REFIRE_HOURS:-20}" \
      "${BASH_RUNNER[@]}" "$WATCHDOG" >"$T/stdout.log" 2>"$T/stderr.log"
}

STATE="state/backfill-silent-alerted-at"
# Backdate the persisted alert so the next run sees a full day elapsed — the real timer
# fires daily, and the re-fire cap is what stops same-run spam.
age_state() {
    "$REAL_PYTHON" - "$T/$STATE" "$1" <<'PYAGE'
import json, sys
from datetime import datetime, timedelta, timezone
path, hours = sys.argv[1], float(sys.argv[2])
state = json.load(open(path))
state["alerted"]["at"] = (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
open(path, "w").write(json.dumps(state, sort_keys=True))
PYAGE
}
alert_count() { grep -c CURL_INVOKED "$T/curl.log" 2>/dev/null || true; }
state_field() { "$REAL_PYTHON" -c "import json,sys;print(json.load(open(sys.argv[1]))$1)" "$T/$STATE" 2>/dev/null; }

scenario_zero_column_inspector_uses_index_rows() {
    if ! grep -Fq 'frame = pd.read_parquet(path, columns=[])' "$WATCHDOG"; then
        bad "watchdog inspector retains zero-column parquet read"
    elif grep -Fq 'if frame.empty:' "$WATCHDOG"; then
        bad "watchdog inspector does not use column-sensitive frame.empty"
    elif grep -Fq 'if len(frame.index) == 0:' "$WATCHDOG"; then
        ok "watchdog inspector uses index row count for zero-column parquet reads"
    else
        bad "watchdog inspector checks zero-column parquet emptiness by index length"
    fi
}

scenario_healthy() {
    make_fixture
    local rc=0; run_watchdog healthy || rc=$?
    [[ "$rc" -eq 0 && ! -s "$T/curl.log" && ! -f "$T/$STATE" ]] \
      && ok "healthy active-symbol caches do not alert" || bad "healthy case (rc=$rc)"
    rm -rf "$T"
}

scenario_alert() {
    local mode="$1" expected_severity="$2" label="$3"
    make_fixture
    local rc=0; run_watchdog "$mode" || rc=$?
    if [[ "$rc" -eq 0 && -s "$T/curl.log" && -s "$T/$STATE" ]] \
       && grep -q "FIRED \[$expected_severity\]" "$T/stdout.log"; then
        ok "$label"
    else
        bad "$label (rc=$rc; stdout=$(cat "$T/stdout.log"))"
    fi
    rm -rf "$T"
}

# AC1 — the headline fixture: symbol SET is held constant (ES healthy, NQ unhealthy) and
# only NQ's magnitude changes, 299d -> 27d. The pre-#1342 boolean fingerprint was
# identical across these two runs and suppressed the second one.
scenario_severity_change_refires_with_constant_symbol_set() {
    make_fixture
    run_watchdog near-target
    local first_fired band_before
    first_fired=0
    grep -q 'FIRED \[WARNING\]' "$T/stdout.log" && first_fired=1
    band_before="$(state_field "['alerted']['symbols']['NQ']['band']")"
    : >"$T/curl.log"
    run_watchdog near-target
    if [[ -s "$T/curl.log" ]]; then
        bad "AC1 precondition: unchanged 299d state should suppress"
        rm -rf "$T"; return
    fi
    run_watchdog thin
    local band_after
    band_after="$(state_field "['alerted']['symbols']['NQ']['band']")"
    if [[ "$first_fired" -eq 1 && "$band_before" == "target" && "$(alert_count)" -eq 1 \
          && "$band_after" == "critical" ]] \
       && grep -q 'FIRED \[CRITICAL\]' "$T/stdout.log" \
       && grep -qE 'NQ worsened target -> critical|NQ lost' "$T/stdout.log"; then
        ok "AC1 same symbol set, span 299d -> 27d re-alerts and upgrades to CRITICAL"
    else
        bad "AC1 severity-change re-alert (before=$band_before after=$band_after fires=$(alert_count); stdout=$(cat "$T/stdout.log"))"
    fi
    rm -rf "$T"
}

# AC1 second limb — span loss without a band change (400d -> 299d is a band change, so use
# two in-band values) still re-alerts when it exceeds the drop threshold.
scenario_span_drop_within_band_refires() {
    make_fixture
    RALPH_WATCHDOG_SPAN_DROP_DAYS=30 run_watchdog near-target
    : >"$T/curl.log"
    # 299d -> 100d stays unhealthy but crosses into `degraded`; assert the drop reason too.
    RALPH_WATCHDOG_SPAN_DROP_DAYS=30 run_watchdog degraded
    if [[ "$(alert_count)" -eq 1 ]] && grep -q 'NQ lost 199.0d of span' "$T/stdout.log"; then
        ok "AC1 span loss beyond the drop threshold is named in the re-alert reason"
    else
        bad "AC1 span-drop reason (stdout=$(cat "$T/stdout.log"))"
    fi
    rm -rf "$T"
}

# AC2 — below the 300d target is WARNING and suppressible; below the 60d hard floor is
# CRITICAL and re-fires every run while it persists.
scenario_two_tier_suppression() {
    make_fixture
    run_watchdog near-target
    : >"$T/curl.log"
    run_watchdog near-target
    local warning_suppressed=0
    [[ ! -s "$T/curl.log" ]] && warning_suppressed=1
    grep -q 'suppressed (severity=WARNING' "$T/stdout.log" || warning_suppressed=0
    rm -rf "$T"

    make_fixture
    run_watchdog thin
    age_state 25
    : >"$T/curl.log"
    run_watchdog thin
    local critical_refired=0
    [[ "$(alert_count)" -eq 1 ]] && grep -q 'FIRED \[CRITICAL\]' "$T/stdout.log" && critical_refired=1
    grep -q 'hard-floor breach persists and is never suppressed' "$T/stdout.log" || critical_refired=0
    rm -rf "$T"

    [[ "$warning_suppressed" -eq 1 && "$critical_refired" -eq 1 ]] \
      && ok "AC2 target shortfall suppresses as WARNING; hard-floor breach re-fires as CRITICAL" \
      || bad "AC2 two-tier suppression (warning_suppressed=$warning_suppressed critical_refired=$critical_refired)"
}

scenario_critical_refire_respects_daily_cap() {
    make_fixture
    RALPH_WATCHDOG_CRITICAL_REFIRE_HOURS=48 run_watchdog thin
    : >"$T/curl.log"
    RALPH_WATCHDOG_CRITICAL_REFIRE_HOURS=48 run_watchdog thin
    [[ ! -s "$T/curl.log" ]] \
      && ok "AC2 CRITICAL re-fire honours the minimum interval (no per-run spam)" \
      || bad "AC2 CRITICAL re-fire interval"
    rm -rf "$T"
}

# AC3 — a symbol backing an enabled live seat escalates one band and names seat + account.
scenario_live_seat_escalation() {
    make_fixture
    # NQ at 100d is `degraded` on its own; the seat escalates it to `critical`.
    STUB_SEAT_ROWS='NQ|756|SimCT-Apex-1|live' run_watchdog degraded
    local band text
    band="$(state_field "['alerted']['symbols']['NQ']['band']")"
    text="$(cat "$T/curl-text.log" 2>/dev/null)"
    if [[ "$band" == "critical" ]] && grep -q 'FIRED \[CRITICAL\]' "$T/stdout.log" \
       && [[ "$text" == *"seat 756 SimCT-Apex-1 live"* && "$text" == *"ESCALATED(live seat)"* ]]; then
        ok "AC3 live-seat symbol escalates one band and names seat + account"
    else
        bad "AC3 live-seat escalation (band=$band text=$text)"
    fi
    rm -rf "$T"

    make_fixture
    run_watchdog degraded
    band="$(state_field "['alerted']['symbols']['NQ']['band']")"
    [[ "$band" == "degraded" ]] \
      && ok "AC3 unseated symbol at the same span stays one band lower" \
      || bad "AC3 unseated control (band=$band)"
    rm -rf "$T"
}

scenario_seat_query_failure_refuses_to_suppress() {
    make_fixture
    SEAT_QUERY_FAIL=1 run_watchdog near-target
    age_state 25
    : >"$T/curl.log"
    SEAT_QUERY_FAIL=1 run_watchdog near-target
    if [[ "$(alert_count)" -eq 1 ]] \
       && grep -q 'live-seat escalation unavailable' "$T/stdout.log" \
       && grep -q 'escalation UNAVAILABLE' "$T/curl-text.log"; then
        ok "AC3 a failed seat query refuses to suppress blind and says so"
    else
        bad "AC3 seat-query failure fail-loud (stdout=$(cat "$T/stdout.log"))"
    fi
    rm -rf "$T"
}

# AC4 — a persistent WARNING-tier outage re-surfaces on a heartbeat instead of being
# represented forever by one stale alert.
scenario_heartbeat_resurfaces_persistent_outage() {
    make_fixture
    RALPH_WATCHDOG_HEARTBEAT_RUNS=3 run_watchdog near-target
    : >"$T/curl.log"
    RALPH_WATCHDOG_HEARTBEAT_RUNS=3 run_watchdog near-target   # suppressed 1
    local after_one=$(alert_count)
    RALPH_WATCHDOG_HEARTBEAT_RUNS=3 run_watchdog near-target   # suppressed 2
    local after_two=$(alert_count)
    RALPH_WATCHDOG_HEARTBEAT_RUNS=3 run_watchdog near-target   # heartbeat fires
    if [[ "$after_one" -eq 0 && "$after_two" -eq 0 && "$(alert_count)" -eq 1 ]] \
       && grep -q 'heartbeat: unhealthy through 3 consecutive suppressed runs' "$T/stdout.log"; then
        ok "AC4 persistent outage re-surfaces on the suppressed-run heartbeat"
    else
        bad "AC4 heartbeat (after_one=$after_one after_two=$after_two final=$(alert_count))"
    fi
    rm -rf "$T"
}

scenario_suppressed_run_persists_counter_not_snapshot() {
    make_fixture
    run_watchdog near-target
    local alerted_at runs
    alerted_at="$(state_field "['alerted']['at']")"
    run_watchdog near-target
    runs="$(state_field "['suppressed_runs']")"
    [[ "$runs" == "1" && "$(state_field "['alerted']['at']")" == "$alerted_at" ]] \
      && ok "suppressed run increments the counter and keeps the alerted snapshot as the drop baseline" \
      || bad "suppressed-run bookkeeping (runs=$runs)"
    rm -rf "$T"
}

scenario_notify_chokepoint_carries_severity() {
    # notify.sh is the only sender; assert the wrapper hands it a >=WARNING severity and
    # never re-implements a raw api.telegram.org curl (CLAUDE.md alerting rule).
    if grep -qE 'api\.telegram\.org' "$WATCHDOG"; then
        bad "AC7 watchdog must not call api.telegram.org directly"
    elif grep -q -- '--severity "$severity"' "$WATCHDOG" && grep -q 'notify.sh' "$WATCHDOG"; then
        ok "AC7 all delivery goes through notify.sh with a dynamic >=WARNING severity"
    else
        bad "AC7 notify chokepoint wiring"
    fi
}

scenario_dedup_changed_recovery() {
    make_fixture
    run_watchdog thin
    : >"$T/curl.log"
    RALPH_WATCHDOG_CRITICAL_REFIRE_HOURS=48 run_watchdog thin
    [[ ! -s "$T/curl.log" ]] && ok "unchanged unhealthy state is deduped" || bad "unchanged dedup"
    run_watchdog changed
    [[ "$(alert_count)" -eq 1 ]] \
      && grep -q 'unhealthy set changed' "$T/stdout.log" \
      && ok "changed unhealthy set re-alerts" || bad "changed set"
    run_watchdog healthy
    [[ ! -f "$T/$STATE" ]] \
      && ok "full recovery clears outage state" || bad "recovery clear"
    rm -rf "$T"
}

scenario_send_failure() {
    make_fixture
    local rc=0
    CURL_HTTP_CODE=500 run_watchdog thin || rc=$?
    [[ "$rc" -eq 0 && -s "$T/curl.log" && ! -f "$T/$STATE" \
       && "$(cat "$T/stderr.log")" == *FIRE-FAILED* ]] \
      && ok "send failure does not consume dedup state" || bad "send failure state"
    rm -rf "$T"
}

scenario_legacy_fingerprint_state_fires_once() {
    make_fixture
    printf 'b5d10df07a884efdeb2b8e7efbb75438ddf96f94292664b647c41a7a272654e8\n' >"$T/$STATE"
    run_watchdog near-target
    if [[ "$(alert_count)" -eq 1 ]] && grep -q 'no prior alerted state' "$T/stdout.log" \
       && grep -q '"version": 2' "$T/$STATE"; then
        ok "legacy sha256 state file is not trusted as a suppression baseline"
    else
        bad "legacy state migration (stdout=$(cat "$T/stdout.log"))"
    fi
    rm -rf "$T"
}

scenario_diagnostic_is_html_escaped() {
    make_fixture
    run_watchdog thin
    [[ -s "$T/curl.log" && "$(cat "$T/curl.log")" == *'&lt;'* \
       && "$(cat "$T/curl.log")" != *'span=27.0d<60d'* ]] \
      && ok "watchdog diagnostic HTML-escapes comparators" || bad "watchdog diagnostic escaping"
    rm -rf "$T"
}

scenario_diagnostic_escapes_all_html_metacharacters_with_patsub_replacement() {
    local text escaped
    make_fixture
    run_watchdog escape
    text="$(cat "$T/curl-text.log" 2>/dev/null)"
    escaped="${text#*<pre>}"
    escaped="${escaped%%</pre>*}"
    [[ "$escaped" == *'A&lt;B&amp;C&gt;D'* ]] \
      && ok "watchdog escapes <, &, and > exactly with patsub_replacement enabled" \
      || bad "watchdog exact escaping (escaped=$escaped)"
    rm -rf "$T"
}

scenario_measurement_failure_is_fatal() {
    make_fixture
    local rc=0; run_watchdog crash || rc=$?
    local crash_ok=0
    [[ "$rc" -ne 0 && ! -s "$T/curl.log" && "$(cat "$T/stderr.log")" == *"parquet measurement failed"* ]] && crash_ok=1
    rm -rf "$T"
    make_fixture
    rc=0; run_watchdog empty-out || rc=$?
    local empty_ok=0
    [[ "$rc" -ne 0 && ! -s "$T/curl.log" ]] && empty_ok=1
    rm -rf "$T"
    [[ "$crash_ok" -eq 1 && "$empty_ok" -eq 1 ]] \
      && ok "a crashed or empty measurement pass is fatal, never silently healthy" \
      || bad "measurement failure fail-closed (crash=$crash_ok empty=$empty_ok)"
}

scenario_missing_creds() {
    make_fixture
    : >"$T/engine/.env"
    local rc=0; run_watchdog healthy || rc=$?
    [[ "$rc" -ne 0 && ! -s "$T/curl.log" && "$(cat "$T/stderr.log")" == *"FATAL: Telegram creds"* ]] \
      && ok "missing credentials are fatal" || bad "missing credentials"
    rm -rf "$T"
}

scenario_invalid_threshold_is_fatal() {
    make_fixture
    local rc=0
    RALPH_HARD_FLOOR_SPAN_DAYS=nan run_watchdog healthy || rc=$?
    [[ "$rc" -ne 0 && "$(cat "$T/stderr.log")" == *"RALPH_HARD_FLOOR_SPAN_DAYS"* ]] \
      && ok "a non-numeric band threshold is fatal (nan would disable the comparison)" \
      || bad "threshold validation (rc=$rc)"
    rm -rf "$T"
}

scenario_decider_rejects_malformed_input() {
    local out rc=0
    out="$(printf 'GARBAGE\n' | "$REAL_PYTHON" "$DECIDER" \
        --target-days 300 --degraded-days 120 --hard-floor-days 60 --max-end-age-days 3 \
        --span-drop-days 30 --heartbeat-runs 7 --critical-refire-hours 20 \
        --state-in /dev/null --state-out /dev/null --detail-out /dev/null --seats '' 2>&1)" || rc=$?
    [[ "$rc" -eq 2 && "$out" == *"unrecognised input line"* ]] \
      && ok "decision module rejects malformed measurements with a distinct exit code" \
      || bad "decider malformed input (rc=$rc out=$out)"
}


# AC7 — the alert_fires audit row must carry the SAME severity as the alert. notify.sh
# hands the row to notify.py; capture that handoff instead of writing to a live DB.
scenario_audit_row_receives_the_alert_severity() {
    make_fixture
    cat >"$T/bin/notifypy" <<'EOF'
#!/bin/bash
printf '%s\n' "$*" >>"$NOTIFY_PY_LOG"
cat >/dev/null
EOF
    chmod +x "$T/bin/notifypy"
    NOTIFY_PY_LOG="$T/notifypy.log" RALPH_NOTIFY_PYTHON="$T/bin/notifypy" run_watchdog thin
    local logged
    logged="$(cat "$T/notifypy.log" 2>/dev/null)"
    if [[ "$logged" == *'--severity CRITICAL'* && "$logged" == *'--type active_instrument_cache_unhealthy'* \
          && "$logged" == *'--delivered true'* && "$logged" == *'--log-only'* ]]; then
        ok "AC7 the alert_fires audit row carries the alert's severity and type"
    else
        bad "AC7 audit-row handoff (logged=$logged)"
    fi
    rm -rf "$T"
    make_fixture
    cat >"$T/bin/notifypy" <<'EOF'
#!/bin/bash
printf '%s\n' "$*" >>"$NOTIFY_PY_LOG"
cat >/dev/null
EOF
    chmod +x "$T/bin/notifypy"
    NOTIFY_PY_LOG="$T/notifypy.log" RALPH_NOTIFY_PYTHON="$T/bin/notifypy" run_watchdog near-target
    logged="$(cat "$T/notifypy.log" 2>/dev/null)"
    [[ "$logged" == *'--severity WARNING'* ]] \
      && ok "AC7 the WARNING tier is audited as WARNING, never INFO/DIGEST (which never drain)" \
      || bad "AC7 warning-tier audit severity (logged=$logged)"
    rm -rf "$T"
}

echo "Running backfill_silent_watchdog.sh regression tests..."
scenario_zero_column_inspector_uses_index_rows
scenario_healthy
scenario_alert thin CRITICAL "hard-floor thin symbol alerts as CRITICAL"
scenario_alert near-target WARNING "target shortfall alerts as WARNING"
scenario_alert degraded WARNING "degraded-band symbol alerts as WARNING"
scenario_alert stale-end WARNING "stale data end alerts as WARNING"
scenario_alert missing CRITICAL "missing active-symbol file alerts as CRITICAL"
scenario_alert unreadable CRITICAL "unreadable active-symbol file alerts as CRITICAL"
scenario_severity_change_refires_with_constant_symbol_set
scenario_span_drop_within_band_refires
scenario_two_tier_suppression
scenario_critical_refire_respects_daily_cap
scenario_live_seat_escalation
scenario_seat_query_failure_refuses_to_suppress
scenario_heartbeat_resurfaces_persistent_outage
scenario_suppressed_run_persists_counter_not_snapshot
scenario_notify_chokepoint_carries_severity
scenario_audit_row_receives_the_alert_severity
scenario_dedup_changed_recovery
scenario_send_failure
scenario_legacy_fingerprint_state_fires_once
scenario_diagnostic_is_html_escaped
scenario_diagnostic_escapes_all_html_metacharacters_with_patsub_replacement
scenario_measurement_failure_is_fatal
scenario_missing_creds
scenario_invalid_threshold_is_fatal
scenario_decider_rejects_malformed_input
echo "Results: $PASS passed, $FAIL failed"
(( FAIL == 0 ))
