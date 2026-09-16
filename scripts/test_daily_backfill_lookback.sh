#!/bin/bash
# Regression test for daily-ibkr-backfill.sh — guards issue #925.
#
# #925: GC.v.0's 2026-07-02 evening session (18:31→23:59 ET) was lost from the
# stitched cache. The daily backfill fires 22:30 UTC (18:30 ET) — MID-evening —
# so it only captures the current ET calendar date through ~18:31 ET; the tail
# is completed by the NEXT successful daily run's useRTH=False re-fetch + union
# merge. When that follow-up run is skipped (a full-CME-closure day) or fails,
# and a weekend follows, a 3-day lookback from the next Monday run can no longer
# reach back to the orphaned day. The fix widens the daily lookback 3 → 7 days so
# a single missed/failed daily run can never orphan a day's evening session.
#
# This test stubs the holiday-check python, the IB Gateway nc pre-flight, the
# backfill python3, and curl, then runs the wrapper end-to-end under `set -e`
# and asserts:
#   1. The backfill is invoked with `--days 7` (the #925 fix value).
#   2. It is NOT invoked with the old `--days 3` (regression guard).
#   3. On a trading day the wrapper reaches the backfill call (STARTING fired).
#   4. On a full-closure day the holiday gate SKIPS — backfill python3 is NOT
#      called and the SKIPPED path is taken (control-flow propagation, not just
#      a line-present grep).
#   5. Static guard: the wrapper source carries exactly one `--days 7` and zero
#      `--days 3` in its backfill invocation.
#
# Run: bash scripts/test_daily_backfill_lookback.sh
# Exit: 0 on PASS, non-zero on any FAIL. Designed for CI consumption.

set -uo pipefail  # NB: NOT `set -e` — surface assertion failures explicitly.

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
WRAPPER="$SCRIPT_DIR/daily-ibkr-backfill.sh"

if [[ ! -f "$WRAPPER" ]]; then
    echo "FAIL: wrapper not found at $WRAPPER"
    exit 1
fi

FAIL_COUNT=0
fail() { echo "FAIL: $1"; FAIL_COUNT=$((FAIL_COUNT + 1)); }
pass() { echo "PASS: $1"; }

# ---------------------------------------------------------------------------
# Shared harness builder. $1 = holiday-check verdict the fake venv python emits
# ("0" = trading day → run; "1" = full closure → skip).
# Echoes the transcript path + captured wrapper exit code on two lines.
# ---------------------------------------------------------------------------
run_wrapper_with_holiday() {
    local holiday_verdict="$1"
    local test_tmp; test_tmp="$(mktemp -d)"

    local stub_bin="$test_tmp/stub-bin"
    local transcript="$test_tmp/transcript.log"
    mkdir -p "$stub_bin"

    # Fake engine layout the wrapper expects.
    local fake_engine="$test_tmp/engine"
    mkdir -p "$fake_engine/.venv/bin"
    cat > "$fake_engine/.venv/bin/activate" <<'EOF'
# stub venv activate — no-op
:
EOF
    cat > "$fake_engine/.env" <<'EOF'
TELEGRAM_BOT_TOKEN=stub-token
TELEGRAM_CHAT_ID=stub-chat
EOF
    touch "$fake_engine/ibkr_backfill.log"

    # The holiday gate calls "$ENGINE_DIR/.venv/bin/python3 -c ..." (absolute
    # path) and reads its stdout as 0/1. Distinct from the bare `python3` on
    # PATH used for the backfill call — so we can make them behave differently.
    cat > "$fake_engine/.venv/bin/python3" <<EOF
#!/bin/bash
# Holiday-check stub: emit the verdict regardless of the -c body.
echo "$holiday_verdict"
EOF
    chmod +x "$fake_engine/.venv/bin/python3"

    # Wrapper lives in a sibling scripts/ dir so SCRIPT_DIR/../engine resolves
    # to our fake engine.
    local test_scripts="$test_tmp/scripts"
    mkdir -p "$test_scripts"
    cp "$WRAPPER" "$test_scripts/daily-ibkr-backfill.sh"
    cp "$SCRIPT_DIR/notify.sh" "$SCRIPT_DIR/notify.endpoint" "$test_scripts/"
    chmod +x "$test_scripts/notify.sh"
    cat > "$test_scripts/ibkr_backfill.py" <<'EOF'
# argv[0] target — replaced by the python3 stub on $PATH at runtime.
EOF

    # flock stub — Linux-only; absent on macOS, where the wrapper would take its
    # "another instance running → exit 0" branch and never reach the backfill.
    # exit 0 = lock acquired (per the documented Linux-only-binary stub rule).
    cat > "$stub_bin/flock" <<EOF
#!/bin/bash
exit 0
EOF
    chmod +x "$stub_bin/flock"

    # nc stub — exit 0 so the IB Gateway pre-flight passes.
    cat > "$stub_bin/nc" <<EOF
#!/bin/bash
echo "nc \$@" >> "$transcript"
exit 0
EOF
    chmod +x "$stub_bin/nc"

    # python3 stub (PATH) — records its full argv so we can assert --days 7.
    cat > "$stub_bin/python3" <<EOF
#!/bin/bash
echo "python3 \$@" >> "$transcript"
exit 0
EOF
    chmod +x "$stub_bin/python3"

    # curl stub — records Telegram payloads (STARTING / SKIPPED / COMPLETED).
    cat > "$stub_bin/curl" <<EOF
#!/bin/bash
echo "curl \$@" >> "$transcript"
EOF
    chmod +x "$stub_bin/curl"

    # hostname stub (wrapper interpolates \$(hostname)); harmless if real one exists.
    local wrapper_exit=0
    (
        # Keep the receipt active-symbol query hermetic; the wrapper's
        # production default queries the instruments table, while this harness
        # intentionally has no PostgreSQL dependency.
        RALPH_DISCOVERY_RECEIPT_EXPECTED_SYMBOLS=TEST \
            PATH="$stub_bin:$PATH" bash "$test_scripts/daily-ibkr-backfill.sh"
    ) > "$test_tmp/out" 2> "$test_tmp/err" || wrapper_exit=$?

    echo "$transcript"
    echo "$wrapper_exit"
}

# ===========================================================================
# Case A: trading day (holiday verdict "0") — wrapper runs the backfill.
# ===========================================================================
A_OUT="$(run_wrapper_with_holiday "0")"
A_TRANSCRIPT="$(printf '%s\n' "$A_OUT" | sed -n '1p')"
A_EXIT="$(printf '%s\n' "$A_OUT" | sed -n '2p')"

if grep -qE '^python3 .*--days 7( |$)' "$A_TRANSCRIPT"; then
    pass "backfill invoked with --days 7 (#925 fix value)"
else
    fail "backfill NOT invoked with --days 7 — got: $(grep '^python3' "$A_TRANSCRIPT" || echo '<no python3 call>')"
fi

if grep -qE '^python3 .*--days 3( |$)' "$A_TRANSCRIPT"; then
    fail "backfill STILL invoked with old --days 3 — #925 regression"
else
    pass "backfill NOT invoked with old --days 3 (regression guard)"
fi

if grep -q "STARTING" "$A_TRANSCRIPT"; then
    pass "STARTING Telegram fired on a trading day (wrapper reached run path)"
else
    fail "STARTING Telegram NOT fired on a trading day"
fi

if grep -q "^python3" "$A_TRANSCRIPT"; then
    pass "python3 backfill stub was invoked (assertions above are not vacuous)"
else
    fail "python3 backfill stub NEVER invoked — wrapper aborted before the call"
fi

# Case A also runs to completion: the backfill python3 stub exits 0, so the
# wrapper must reach the COMPLETED path and exit 0. Guards against a
# post-invocation failure passing silently (the wrapper succeeded to the end,
# not just up to the fetch call).
if [ "$A_EXIT" = "0" ]; then
    pass "wrapper exited 0 on the success path (ran to completion)"
else
    fail "wrapper exit was '$A_EXIT', expected 0 on the success path"
fi
if grep -q "COMPLETED" "$A_TRANSCRIPT"; then
    pass "COMPLETED Telegram fired on the success path"
else
    fail "COMPLETED Telegram NOT fired — wrapper did not reach the success block"
fi

# ===========================================================================
# Case B: full-closure day (holiday verdict "1") — gate SKIPS the backfill.
# Proves the skip is real control-flow, not a coincidental line-present grep.
# ===========================================================================
B_OUT="$(run_wrapper_with_holiday "1")"
B_TRANSCRIPT="$(printf '%s\n' "$B_OUT" | sed -n '1p')"

if grep -q "^python3" "$B_TRANSCRIPT"; then
    fail "backfill python3 was invoked on a full-closure day — holiday gate did not skip"
else
    pass "holiday gate SKIPPED the backfill on a full-closure day (no python3 call)"
fi

if grep -qi "SKIPPED" "$B_TRANSCRIPT"; then
    pass "SKIPPED Telegram fired on a full-closure day"
else
    fail "SKIPPED Telegram NOT fired on a full-closure day"
fi

# ===========================================================================
# Case C: static source guard (belt-and-suspenders on the literal value).
# ===========================================================================
DAYS7_COUNT=$(grep -cE '^[[:space:]]*--days 7[[:space:]]*\\?$' "$WRAPPER")
DAYS3_COUNT=$(grep -cE '^[[:space:]]*--days 3[[:space:]]*\\?$' "$WRAPPER")
if [ "$DAYS7_COUNT" -eq 1 ] && [ "$DAYS3_COUNT" -eq 0 ]; then
    pass "wrapper source: exactly one '--days 7' invocation, zero '--days 3'"
else
    fail "wrapper source: expected one '--days 7' / zero '--days 3', got days7=$DAYS7_COUNT days3=$DAYS3_COUNT"
fi

# ---------------------------------------------------------------------------
echo ""
if [ "$FAIL_COUNT" -eq 0 ]; then
    echo "ALL PASS (daily-backfill lookback / #925)"
    exit 0
else
    echo "FAILED: $FAIL_COUNT assertion(s)"
    exit 1
fi
