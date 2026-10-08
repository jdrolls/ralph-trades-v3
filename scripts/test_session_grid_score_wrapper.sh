#!/bin/bash
# test_session_grid_score_wrapper.sh — stub-harness for session-grid-score-wrapper.sh (#598)
#
# Proves the alarm-paging shield (silent-failure-hunter HIGH): session_grid_score.py prints
# "🚨 ALARM"/"🚨 persist anomaly" but ALWAYS exits 0 — the wrapper MUST page on the 🚨 even
# at exit 0, or a systematically-failing multi-week re-score looks green forever. Also pins
# the research-only signal-to-noise: happy path is Telegram-SILENT, a real crash pages FAILED,
# an expected timeout (124) is Telegram-SILENT (the batch logs PARTIAL).
#
# Portable: macOS has no `timeout`/`flock` (Linux-only) — both stubbed.
set -uo pipefail
# Issue #2104: notify.sh defaults to RALPH_TELEGRAM_MODE=off (no Telegram send);
# this harness asserts on Telegram sends, so it runs in `all` mode.
export RALPH_TELEGRAM_MODE=all
THIS_DIR="$(cd "$(dirname "$0")" && pwd)"
WRAPPER="$THIS_DIR/session-grid-score-wrapper.sh"
PASS=0; FAIL=0
ok()  { echo "  ✅ $1"; PASS=$((PASS+1)); }
bad() { echo "  ❌ $1"; FAIL=$((FAIL+1)); }

setup() {
    T="$(mktemp -d)"
    mkdir -p "$T/bin" "$T/engine"
    REC_TG="$T/telegram.log"; : > "$REC_TG"
    # timeout stub: drop leading -* opts + the duration, then run the command — UNLESS
    # STUB_TIMEOUT_124 forces a clean 124 (the inner-timeout-fired case).
    cat >"$T/bin/timeout" <<'EOF'
#!/bin/bash
while [[ "$1" == -* ]]; do shift; done
shift   # drop the duration arg
if [[ -n "${STUB_TIMEOUT_124:-}" ]]; then exit 124; fi
exec "$@"
EOF
    chmod +x "$T/bin/timeout"
    printf '#!/bin/bash\nexit 0\n' > "$T/bin/flock"; chmod +x "$T/bin/flock"
    # curl stub: record the telegram body so we can assert what was (not) paged.
    cat >"$T/bin/curl" <<EOF
#!/bin/bash
echo "\$*" >> "$REC_TG"
exit 0
EOF
    chmod +x "$T/bin/curl"
    # python stub: print \$STUB_PY_OUT, exit \$STUB_PY_RC.
    cat >"$T/bin/py-stub" <<'EOF'
#!/bin/bash
printf '%s\n' "${STUB_PY_OUT:-}"
exit "${STUB_PY_RC:-0}"
EOF
    chmod +x "$T/bin/py-stub"
}

run_wrapper() {
    PATH="$T/bin:$PATH" \
    SESSION_GRID_PY="$T/bin/py-stub" \
    SESSION_GRID_LOG="$T/engine/session_grid.log" \
    SESSION_GRID_LOCK="$T/wrap.lock" \
    TELEGRAM_BOT_TOKEN="x" TELEGRAM_CHAT_ID="y" \
    bash "$WRAPPER"
}

echo "═══ test_session_grid_score_wrapper.sh ═══"

# A — happy path: SUMMARY, exit 0, NO 🚨 → Telegram-silent (quiet research drain).
echo "A: clean run is Telegram-silent"
setup
rc=0; ( STUB_PY_OUT="  SUMMARY: processed=10 scored=8 persisted=8 persist_failures=0 error_defers=0 benign_defers=2" STUB_PY_RC=0 run_wrapper ) >/dev/null 2>&1 || rc=$?
[[ "$rc" == "0" ]] && ok "exit 0 on clean run" || bad "expected exit 0, got $rc"
[[ ! -s "$REC_TG" ]] && ok "no Telegram on happy path" || bad "Telegram sent on happy path: $(cat "$REC_TG")"
grep -q "completed (exit 0)" "$T/engine/session_grid.log" && ok "logged completion" || bad "no completion log"
rm -rf "$T"

# B — THE FIX: 🚨 ALARM in output at exit 0 → SYSTEMIC-BREAK ALARM Telegram.
echo "B: 🚨 error-defer alarm at exit 0 PAGES (the HIGH fix)"
setup
rc=0; ( STUB_PY_OUT="🚨 ALARM: session_grid_score error-defer fraction 30/40 > 25%" STUB_PY_RC=0 run_wrapper ) >/dev/null 2>&1 || rc=$?
[[ "$rc" == "0" ]] && ok "exit 0 preserved" || bad "expected exit 0, got $rc"
grep -q "SYSTEMIC-BREAK ALARM" "$REC_TG" && ok "alarm PAGED even at exit 0" || bad "alarm NOT paged (silent-failure HIGH not closed)"
grep -q "error-defer fraction" "$REC_TG" && ok "alarm text included" || bad "alarm text missing from page"
rm -rf "$T"

# C — persist anomaly 🚨 at exit 0 → also PAGES (the second 🚨 marker).
echo "C: 🚨 persist anomaly at exit 0 PAGES"
setup
rc=0; ( STUB_PY_OUT="🚨 session_grid_score: 3 persist anomaly/anomalies — those winners were NOT written" STUB_PY_RC=0 run_wrapper ) >/dev/null 2>&1 || rc=$?
[[ "$rc" == "0" ]] && ok "exit 0 preserved" || bad "expected exit 0, got $rc"
grep -q "SYSTEMIC-BREAK ALARM" "$REC_TG" && ok "persist anomaly paged" || bad "persist anomaly not paged"
rm -rf "$T"

# D — real crash (non-0, non-124) → FAILED Telegram (page).
echo "D: non-124 crash PAGES FAILED"
setup
rc=0; ( STUB_PY_OUT="ValueError: boom" STUB_PY_RC=1 run_wrapper ) >/dev/null 2>&1 || rc=$?
[[ "$rc" == "1" ]] && ok "crash exit code preserved (1)" || bad "expected exit 1, got $rc"
grep -q "FAILED" "$REC_TG" && ok "crash paged FAILED" || bad "crash not paged FAILED"
rm -rf "$T"

# E — expected timeout (124) → Telegram-SILENT (the batch logs PARTIAL, not the wrapper).
echo "E: timeout 124 is Telegram-silent"
setup
rc=0; ( STUB_TIMEOUT_124=1 STUB_PY_RC=0 run_wrapper ) >/dev/null 2>&1 || rc=$?
[[ "$rc" == "124" ]] && ok "exit 124 preserved" || bad "expected exit 124, got $rc"
[[ ! -s "$REC_TG" ]] && ok "no Telegram on expected timeout" || bad "Telegram sent on timeout: $(cat "$REC_TG")"
grep -q "TIMED OUT" "$T/engine/session_grid.log" && ok "timeout logged" || bad "timeout not logged"
rm -rf "$T"

echo "═══════════════════════════════"
echo "PASS=$PASS FAIL=$FAIL"
[[ "$FAIL" == "0" ]] && { echo "ALL PASS"; exit 0; } || { echo "FAILURES PRESENT"; exit 1; }
