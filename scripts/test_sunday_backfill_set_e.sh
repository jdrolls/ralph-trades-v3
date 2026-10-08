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
# Issue #2104: notify.sh defaults to RALPH_TELEGRAM_MODE=off (no Telegram send);
# this harness asserts on Telegram sends, so it runs in `all` mode.
export RALPH_TELEGRAM_MODE=all

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
WRAPPER="$SCRIPT_DIR/sunday-ibkr-backfill.sh"
# The unit moved to scripts/systemd/ in #1341 so autodeploy actually installs it
# (the scripts/ copy was never deployed and had drifted to /home/administrator).
SERVICE_UNIT="$SCRIPT_DIR/systemd/ralph-sunday-ibkr-backfill.service"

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
POSTGRES_USER=obsolete_duplicate
POSTGRES_PASSWORD=obsolete_duplicate
POSTGRES_DB=obsolete_duplicate
POSTGRES_USER=file_user
POSTGRES_PASSWORD=file_password
POSTGRES_DB=file_db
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

# psql stub — the #1341 AC4 coverage gate queries active instruments. Return two
# symbols so the gate is genuinely evaluated rather than short-circuiting on an
# empty list (which the gate treats as UNEVALUATED and fails loudly).
cat > "$STUB_BIN/psql" <<EOF
#!/bin/bash
if [[ "\${PGPASSWORD:-}" == fixture_password ]]; then
    echo "psql configured-password \$@" >> "$TRANSCRIPT"
elif [[ "\${PGPASSWORD:-}" == file_password ]]; then
    echo "psql file-password \$@" >> "$TRANSCRIPT"
else
    echo "psql missing-configured-password \$@" >> "$TRANSCRIPT"
fi
printf 'GC\nPL\n'
EOF
chmod +x "$STUB_BIN/psql"

# Span-inspection interpreter stub. The gate resolves
# \$ENGINE_DIR/.venv/bin/python FIRST (falling back to python3 only if that is
# not executable), so stubbing it here exercises the real seam order and keeps
# the gate off the python3 stub that models the backfill itself. SPAN_STUB_SHORT
# flips it to the partial-re-baseline verdict.
cat > "$FAKE_ENGINE/.venv/bin/python" <<EOF
#!/bin/bash
echo "span-python \$@" >> "$TRANSCRIPT"
if [ "\${SPAN_STUB_SHORT:-0}" -ne 0 ]; then
    echo "CHECKED|1"
    echo "SHORT|PL:span=28.0d<60d"
    exit 1
fi
echo "CHECKED|2"
echo "SHORT|"
exit 0
EOF
chmod +x "$FAKE_ENGINE/.venv/bin/python"

# systemctl stub — the wrapper must not call it, but keeping a no-op stub makes
# any accidental direct control attempt observable without touching the host.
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
    local span_short="${2:-0}"
    local configured_env="${3:-0}"

    : > "$TRANSCRIPT"
    WRAPPER_EXIT=0
    (
        unset PGPASSWORD POSTGRES_USER POSTGRES_PASSWORD POSTGRES_DB
        if [[ "$configured_env" == "1" ]]; then
            export PGPASSWORD=fixture_password POSTGRES_USER=fixture_user \
                POSTGRES_PASSWORD=fixture_password POSTGRES_DB=fixture_db
        fi
        PATH="$STUB_BIN:$PATH" PYTHON_STUB_EXIT="$python_exit" \
            SPAN_STUB_SHORT="$span_short" bash "$TEST_SCRIPTS/sunday-ibkr-backfill.sh"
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

# Assertion 9 (#1341 AC4): the coverage gate is actually evaluated on the
# success path — if it silently no-ops, a partial re-baseline is still announced
# as COMPLETED.
if grep -q "^span-python" "$TRANSCRIPT"; then
    pass "coverage gate ran on the success path"
else
    fail "coverage gate did NOT run on the success path — a partial re-baseline would still report COMPLETED"
fi

# Assertion 10: the split-host wrapper must use the configured database
# environment for the coverage query, and must not try to restart a service on
# ralph-live. The discovery-host data-ready sync owns that restart.
if grep -q "^psql file-password .* -U file_user -d file_db " "$TRANSCRIPT"; then
    pass "manual wrapper loaded last configured Postgres values from engine .env"
else
    fail "manual wrapper did not apply systemd-compatible last-value-wins .env semantics"
fi
if grep -q "^systemctl " "$TRANSCRIPT"; then
    fail "weekly live-host wrapper attempted a systemctl operation"
else
    pass "weekly live-host wrapper left engine control to discovery sync"
fi
if grep -q '^python3 .*--restart-engine' "$TRANSCRIPT"; then
    fail "weekly live-host wrapper passed --restart-engine to ibkr_backfill.py"
else
    pass "weekly live-host wrapper omitted --restart-engine"
fi

# Exercise systemd-style precedence separately: inherited values must win over
# the engine .env fallback used by manual invocation.
run_wrapper 0 0 1
if grep -q "^psql configured-password .* -U fixture_user -d fixture_db " "$TRANSCRIPT"; then
    pass "systemd-provided Postgres values override engine .env fallback"
else
    fail "systemd-provided Postgres values were overwritten by engine .env fallback"
fi

# Exercise the partial-re-baseline path: backfill exits 0 but a symbol is short.
run_wrapper 0 1
PARTIAL_EXIT="$WRAPPER_EXIT"

# Assertion 11: a short symbol downgrades the run to the distinct coverage exit
# code so systemd fails the unit (and the ExecStopPost observer also fires).
if [ "$PARTIAL_EXIT" -eq 65 ]; then
    pass "partial re-baseline exits 65 (coverage-gate failure, distinct from a backfill failure)"
else
    fail "partial re-baseline exit code was $PARTIAL_EXIT, expected 65"
fi

# Assertion 12: the partial run alerts and does NOT claim COMPLETED.
if grep -q "PARTIAL RE-BASELINE" "$TRANSCRIPT"; then
    pass "partial re-baseline sent the PARTIAL RE-BASELINE alert"
else
    fail "partial re-baseline sent no PARTIAL RE-BASELINE alert"
fi
if grep -q "COMPLETED" "$TRANSCRIPT"; then
    fail "partial re-baseline still announced COMPLETED — the AC4 failure mode is not closed"
else
    pass "partial re-baseline did not announce COMPLETED"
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
