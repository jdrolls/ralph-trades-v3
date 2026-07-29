#!/bin/bash
# Regression test for sunday-ibkr-backfill.sh — guards against gotcha #81 recurrence.
#
# The original silent-failure bug was the pattern:
#   set -euo pipefail
#   python3 ...
#   EXIT_CODE=$?           # NEVER REACHED — set -e aborts on python3 failure
#   if [ $EXIT_CODE -ne 0 ]; then send_telegram FAILED; fi
#
# The fix is the recovery operator:
#   EXIT_CODE=0
#   python3 ... || EXIT_CODE=$?
#
# This test stubs python3 + curl + nc + systemctl + the ENV file, runs the
# wrapper with `set -e` active in subshell, and asserts both outcomes:
#   1. A failing python3 stub sends FAILED with its exit code and propagates it.
#   2. A successful python3 stub sends COMPLETED and exits 0 without FAILED.
#
# Run: bash scripts/test_sunday_backfill_set_e.sh
# Exit: 0 on PASS, non-zero on any FAIL. Designed for CI consumption.

set -uo pipefail  # NB: NOT `set -e` — we want to surface assertion failures explicitly.

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
WRAPPER="$SCRIPT_DIR/sunday-ibkr-backfill.sh"
SERVICE_UNIT="$SCRIPT_DIR/ralph-sunday-ibkr-backfill.service"

if [[ ! -f "$WRAPPER" ]]; then
    echo "FAIL: wrapper not found at $WRAPPER"
    exit 1
fi

if [[ ! -f "$SERVICE_UNIT" ]]; then
    echo "FAIL: service unit not found at $SERVICE_UNIT"
    exit 1
fi

# ---------------------------------------------------------------------------
# 1. Build a stub harness.
# ---------------------------------------------------------------------------
# We need:
#   - A directory of stub binaries that takes precedence on $PATH.
#   - A fake engine layout the wrapper expects: $SCRIPT_DIR/../engine/.env,
#     $SCRIPT_DIR/../engine/.venv/bin/activate, $SCRIPT_DIR/../engine/ibkr_backfill.log.
#   - Stubs that record their invocations to a transcript file so we can assert
#     order-of-operations (STARTING-before-redirect, terminal alert-after-python).

TEST_TMP="$(mktemp -d)"
trap 'rm -rf "$TEST_TMP"' EXIT

STUB_BIN="$TEST_TMP/stub-bin"
TRANSCRIPT="$TEST_TMP/transcript.log"
mkdir -p "$STUB_BIN"

# Fake engine layout. The wrapper does `cd "$ENGINE_DIR" && source .venv/bin/activate`.
FAKE_ENGINE="$TEST_TMP/engine"
mkdir -p "$FAKE_ENGINE/.venv/bin"
cat > "$FAKE_ENGINE/.venv/bin/activate" <<'EOF'
# stub venv activate — no-op
:
EOF

# .env with fake Telegram credentials so the send_telegram block actually runs.
cat > "$FAKE_ENGINE/.env" <<'EOF'
TELEGRAM_BOT_TOKEN=stub-token
TELEGRAM_CHAT_ID=stub-chat
EOF

# Pre-create the log file so `>> "$LOG_FILE"` always appends to a real path,
# regardless of whether the wrapper's redirect succeeds.
touch "$FAKE_ENGINE/ibkr_backfill.log"

# Make the wrapper resolve $SCRIPT_DIR/../engine/ to our fake engine: copy the
# wrapper into a sibling scripts/ dir under TEST_TMP. This is the cleanest way
# to control SCRIPT_DIR/ENGINE_DIR resolution without monkey-patching the
# wrapper itself.
TEST_SCRIPTS="$TEST_TMP/scripts"
mkdir -p "$TEST_SCRIPTS"
cp "$WRAPPER" "$TEST_SCRIPTS/sunday-ibkr-backfill.sh"
# #1310: the script now delivers through the notify chokepoint, so the temp
# scripts dir needs it too — otherwise every Telegram assertion below fails
# against a script that physically cannot send.
cp "$(dirname "$WRAPPER")/notify.sh" "$(dirname "$WRAPPER")/notify.endpoint" "$TEST_SCRIPTS/"
chmod +x "$TEST_SCRIPTS/notify.sh"
# Wrapper expects ibkr_backfill.py at $SCRIPT_DIR/ibkr_backfill.py. Stub it too.
cat > "$TEST_SCRIPTS/ibkr_backfill.py" <<'EOF'
# Real script — replaced by stub on $PATH at runtime, but file must exist for
# `python3 "$SCRIPT_DIR/ibkr_backfill.py"` to find an argv[0] target.
EOF

# ---------------------------------------------------------------------------
# 2. Stub binaries that record their invocations.
# ---------------------------------------------------------------------------

# flock stub — the wrapper acquires its lock with `flock -n 9`. Model a
# successfully acquired lock so this hermetic harness reaches the Python path.
cat > "$STUB_BIN/flock" <<'EOF'
#!/bin/bash
exit 0
EOF
chmod +x "$STUB_BIN/flock"

# nc stub — exit 0 so the IB Gateway pre-flight passes and we reach the python3
# call (which is the actual surface gotcha #81 protects).
cat > "$STUB_BIN/nc" <<EOF
#!/bin/bash
echo "nc \$@" >> "$TRANSCRIPT"
exit 0
EOF
chmod +x "$STUB_BIN/nc"

# python3 stub — controlled per run to exercise both terminal paths. On failure
# it writes a fake error line so the FAILED Telegram's tail-of-log has content.
cat > "$STUB_BIN/python3" <<EOF
#!/bin/bash
echo "python3 \$@" >> "$TRANSCRIPT"
if [ "\$PYTHON_STUB_EXIT" -ne 0 ]; then
    echo "[ERROR] simulated IBKR connect timeout" >&2
fi
exit "\$PYTHON_STUB_EXIT"
EOF
chmod +x "$STUB_BIN/python3"

# curl stub — record the Telegram payload so we can assert terminal-alert order.
cat > "$STUB_BIN/curl" <<EOF
#!/bin/bash
# Record the full curl invocation including the --data-urlencode body.
echo "curl \$@" >> "$TRANSCRIPT"
EOF
chmod +x "$STUB_BIN/curl"

# systemctl stub — wrapper's --restart-engine path may shell out to systemctl.
# Record but no-op.
cat > "$STUB_BIN/systemctl" <<EOF
#!/bin/bash
echo "systemctl \$@" >> "$TRANSCRIPT"
exit 0
EOF
chmod +x "$STUB_BIN/systemctl"

# ---------------------------------------------------------------------------
# 3. Run each terminal path with stubs prepended to $PATH.
# ---------------------------------------------------------------------------

WRAPPER_OUT="$TEST_TMP/wrapper.stdout"
WRAPPER_ERR="$TEST_TMP/wrapper.stderr"

run_wrapper() {
    local python_exit="$1"

    : > "$TRANSCRIPT"
    WRAPPER_EXIT=0
    (
        PATH="$STUB_BIN:$PATH" PYTHON_STUB_EXIT="$python_exit" bash "$TEST_SCRIPTS/sunday-ibkr-backfill.sh"
    ) > "$WRAPPER_OUT" 2> "$WRAPPER_ERR" || WRAPPER_EXIT=$?
}

# ---------------------------------------------------------------------------
# 4. Assertions — fail fast and loud.
# ---------------------------------------------------------------------------

FAIL_COUNT=0
fail() {
    echo "FAIL: $1"
    FAIL_COUNT=$((FAIL_COUNT + 1))
}
pass() {
    echo "PASS: $1"
}

# Static regression guard: systemd's canonical unlimited start-timeout value is 0.
if grep -Fxq 'TimeoutStartSec=0' "$SERVICE_UNIT"; then
    pass "service unit uses canonical unlimited TimeoutStartSec=0"
else
    fail "service unit must contain canonical TimeoutStartSec=0"
fi

# Exercise the original failure path first.
run_wrapper 42
FAILURE_EXIT="$WRAPPER_EXIT"

# Assertion 1: wrapper must propagate the python3 non-zero exit code.
# This is THE gotcha #81 assertion — under the bug, `set -e` aborts at python3
# and the script never reaches `exit "$EXIT_CODE"`, but since `set -e` itself
# causes a non-zero exit we'd still see ≠0. So we assert the SPECIFIC code 42.
if [ "$FAILURE_EXIT" -eq 42 ]; then
    pass "wrapper propagated python3 exit code 42 (recovery operator captured)"
else
    fail "wrapper exit code was $FAILURE_EXIT, expected 42 (python3 stub's exit)"
fi

# Assertion 2: STARTING Telegram fired (gotcha #81 doctrine — silence is
# diagnostic only if every run leaves a START signal).
if grep -q "STARTING" "$TRANSCRIPT"; then
    pass "STARTING Telegram fired"
else
    fail "STARTING Telegram NOT in transcript — silence-becomes-diagnostic doctrine broken"
fi

# Assertion 3: FAILED Telegram fired AFTER python3 ran.
# This is the assertion that fails under the original bug: under `set -e`,
# python3's non-zero exit aborts the script BEFORE the FAILED block runs, so
# the FAILED line never appears in the transcript even though python3 did.
if grep -q "FAILED" "$TRANSCRIPT"; then
    PYTHON_LINE=$(grep -n "^python3" "$TRANSCRIPT" | head -1 | cut -d: -f1)
    FAILED_LINE=$(grep -n "FAILED" "$TRANSCRIPT" | head -1 | cut -d: -f1)
    if [ -n "$PYTHON_LINE" ] && [ -n "$FAILED_LINE" ] && [ "$FAILED_LINE" -gt "$PYTHON_LINE" ]; then
        pass "FAILED Telegram fired AFTER python3 (recovery operator wired correctly)"
    else
        fail "FAILED Telegram in transcript but order is wrong (python3 line: ${PYTHON_LINE:-?}, FAILED line: ${FAILED_LINE:-?})"
    fi
else
    fail "FAILED Telegram NOT in transcript — recovery operator broken, set -e abort regression"
fi

# Assertion 4: FAILED Telegram body includes the exit code so the operator can
# triage without SSHing.
if grep -q "Exit code: 42" "$TRANSCRIPT"; then
    pass "FAILED Telegram includes 'Exit code: 42'"
else
    fail "FAILED Telegram missing 'Exit code: 42' — operator triage signal lost"
fi

# Assertion 5: python3 was actually invoked. If it wasn't, assertions 1/3/4
# are passing for the wrong reason (script exited even earlier).
if grep -q "^python3" "$TRANSCRIPT"; then
    pass "python3 stub was invoked (wrapper reached the backfill call)"
else
    fail "python3 stub was NEVER invoked — wrapper aborted before reaching the call we are guarding"
fi

# Exercise the successful path in a fresh transcript so FAILED must be absent.
run_wrapper 0
SUCCESS_EXIT="$WRAPPER_EXIT"

# Assertion 6: wrapper exits successfully when python3 succeeds.
if [ "$SUCCESS_EXIT" -eq 0 ]; then
    pass "wrapper exited 0 after successful python3"
else
    fail "wrapper exit code was $SUCCESS_EXIT, expected 0 after successful python3"
fi

# Assertion 7: COMPLETED Telegram fires only after python3 completes.
if grep -q "COMPLETED" "$TRANSCRIPT"; then
    PYTHON_LINE=$(grep -n "^python3" "$TRANSCRIPT" | head -1 | cut -d: -f1)
    COMPLETED_LINE=$(grep -n "COMPLETED" "$TRANSCRIPT" | head -1 | cut -d: -f1)
    if [ -n "$PYTHON_LINE" ] && [ -n "$COMPLETED_LINE" ] && [ "$COMPLETED_LINE" -gt "$PYTHON_LINE" ]; then
        pass "COMPLETED Telegram fired AFTER successful python3"
    else
        fail "COMPLETED Telegram in transcript but order is wrong (python3 line: ${PYTHON_LINE:-?}, COMPLETED line: ${COMPLETED_LINE:-?})"
    fi
else
    fail "COMPLETED Telegram NOT in transcript after successful python3"
fi

# Assertion 8: success must not emit a failure alert.
if grep -q "FAILED" "$TRANSCRIPT"; then
    fail "FAILED Telegram fired after successful python3"
else
    pass "FAILED Telegram did not fire after successful python3"
fi

# ---------------------------------------------------------------------------
# 5. Verdict.
# ---------------------------------------------------------------------------
echo ""
if [ "$FAIL_COUNT" -eq 0 ]; then
    echo "All assertions passed (gotcha #81 failure recovery, success completion, and unlimited timeout verified)"
    exit 0
else
    echo "$FAIL_COUNT assertion(s) failed"
    echo ""
    echo "--- Transcript ---"
    cat "$TRANSCRIPT"
    echo ""
    echo "--- Wrapper stdout ---"
    cat "$WRAPPER_OUT"
    echo ""
    echo "--- Wrapper stderr ---"
    cat "$WRAPPER_ERR"
    exit 1
fi
