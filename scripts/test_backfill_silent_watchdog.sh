#!/bin/bash
# Hermetic regression test for the active-instrument cache watchdog (#1199).
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
WATCHDOG="$SCRIPT_DIR/backfill_silent_watchdog.sh"
BASH_RUNNER=(bash)
if shopt -s patsub_replacement 2>/dev/null; then
    BASH_RUNNER=(bash -O patsub_replacement)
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
[[ "${CASE_MODE:-}" == query-fail ]] && exit 7
printf 'ES\nNQ\n'
EOF
    cat >"$T/bin/python" <<'EOF'
#!/bin/bash
case "${CASE_MODE:-healthy}" in
  healthy)     printf 'FINGERPRINT|\nDETAIL|\n'; exit 0 ;;
  thin)        printf 'FINGERPRINT|thin-fp\nDETAIL|NQ:span=27.0d<300d\n'; exit 1 ;;
  stale-end)   printf 'FINGERPRINT|stale-fp\nDETAIL|ES:end_age=4.0d>3d\n'; exit 1 ;;
  missing)     printf 'FINGERPRINT|missing-fp\nDETAIL|NQ:missing\n'; exit 1 ;;
  changed)     printf 'FINGERPRINT|changed-fp\nDETAIL|ES:missing;NQ:span=27.0d<300d\n'; exit 1 ;;
  escape)      printf 'FINGERPRINT|escape-fp\nDETAIL|A<B&C>D\n'; exit 1 ;;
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
      TELEGRAM_BOT_TOKEN='' TELEGRAM_CHAT_ID='' \
      RALPH_ENGINE_DIR="$T/engine" RALPH_ENV_FILE="$T/engine/.env" \
      RALPH_CACHE_DIR="$T/engine/data/nt_exports/cache" RALPH_STATE_DIR="$T/state" \
      RALPH_WATCHDOG_PSQL="$T/bin/psql" RALPH_WATCHDOG_PYTHON="$T/bin/python" \
      "${BASH_RUNNER[@]}" "$WATCHDOG" >"$T/stdout.log" 2>"$T/stderr.log"
}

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
    [[ "$rc" -eq 0 && ! -s "$T/curl.log" && ! -f "$T/state/backfill-silent-alerted-at" ]] \
      && ok "healthy active-symbol caches do not alert" || bad "healthy case"
    rm -rf "$T"
}
scenario_alert() {
    local mode="$1" expected="$2" label="$3"
    make_fixture
    local rc=0; run_watchdog "$mode" || rc=$?
    [[ "$rc" -eq 0 && -s "$T/curl.log" && "$(cat "$T/state/backfill-silent-alerted-at")" == "$expected" ]] \
      && ok "$label" || bad "$label"
    rm -rf "$T"
}
scenario_dedup_changed_recovery() {
    make_fixture
    run_watchdog thin
    : >"$T/curl.log"
    run_watchdog thin
    [[ ! -s "$T/curl.log" ]] && ok "unchanged unhealthy fingerprint is deduped" || bad "unchanged dedup"
    run_watchdog changed
    [[ "$(grep -c CURL_INVOKED "$T/curl.log" 2>/dev/null || true)" -eq 1 \
       && "$(cat "$T/state/backfill-silent-alerted-at")" == changed-fp ]] \
      && ok "changed unhealthy set re-alerts" || bad "changed fingerprint"
    run_watchdog healthy
    [[ ! -f "$T/state/backfill-silent-alerted-at" ]] \
      && ok "full recovery clears outage state" || bad "recovery clear"
    rm -rf "$T"
}
scenario_send_failure() {
    make_fixture
    local rc=0
    CURL_HTTP_CODE=500 run_watchdog thin || rc=$?
    [[ "$rc" -eq 0 && -s "$T/curl.log" && ! -f "$T/state/backfill-silent-alerted-at" \
       && "$(cat "$T/stderr.log")" == *FIRE-FAILED* ]] \
      && ok "send failure does not consume dedup state" || bad "send failure state"
    rm -rf "$T"
}
scenario_diagnostic_is_html_escaped() {
    make_fixture
    run_watchdog thin
    [[ -s "$T/curl.log" && "$(cat "$T/curl.log")" == *'&lt;'* \
       && "$(cat "$T/curl.log")" != *'span=27.0d<300d'* ]] \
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
    [[ "$escaped" == 'A&lt;B&amp;C&gt;D' ]] \
      && ok "watchdog escapes <, &, and > exactly with patsub_replacement enabled" \
      || bad "watchdog exact escaping (escaped=$escaped)"
    rm -rf "$T"
}
scenario_missing_creds() {
    make_fixture
    : >"$T/engine/.env"
    local rc=0; run_watchdog healthy || rc=$?
    [[ "$rc" -ne 0 && ! -s "$T/curl.log" && "$(cat "$T/stderr.log")" == *"FATAL: Telegram creds"* ]] \
      && ok "missing credentials are fatal" || bad "missing credentials"
    rm -rf "$T"
}

echo "Running backfill_silent_watchdog.sh regression tests..."
scenario_zero_column_inspector_uses_index_rows
scenario_healthy
scenario_alert thin thin-fp "one thin symbol among fresh files alerts"
scenario_alert stale-end stale-fp "stale data end alerts"
scenario_alert missing missing-fp "missing active-symbol file alerts"
scenario_dedup_changed_recovery
scenario_send_failure
scenario_diagnostic_is_html_escaped
scenario_diagnostic_escapes_all_html_metacharacters_with_patsub_replacement
scenario_missing_creds
echo "Results: $PASS passed, $FAIL failed"
(( FAIL == 0 ))
