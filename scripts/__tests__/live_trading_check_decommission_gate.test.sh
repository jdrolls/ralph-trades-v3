#!/usr/bin/env bash
# live_trading_check_decommission_gate.test.sh — stub-harness regression test for
# issue #809: the Section-0 decommissioned-host gate in live-trading-check.sh must
# make the WHOLE script a no-op (exit 0, zero service actions) when the per-host
# sentinel file is present, and must NOT fire on a live host (sentinel absent).
#
# Why this test runs the REAL script end-to-end (not a sourced snippet): the whole
# point of the gate is that it short-circuits BEFORE Section 2's
# `sudo systemctl restart ralph-live` (the 2026-06-29 split-brain resurrection
# path). A static "the line exists" grep cannot prove the restart is unreachable.
# So we copy the real script into a temp repo layout, put controlled stubs for
# sudo/systemctl/psql/... on PATH (sudo records any restart into a marker file),
# and assert on OBSERVED behavior: exit code, the breadcrumb, and — decisively —
# that NO restart marker was written.
#
# Run: bash scripts/__tests__/live_trading_check_decommission_gate.test.sh
# Exit 0 on pass, 1 on any assertion failure.

set -uo pipefail

# Scrub inherited creds so the negative case (sentinel absent) is deterministic:
# without a real engine/.env, the script must hit its own "Telegram credentials
# not found" exit — but only if these are not leaking in from the operator's
# shell env. Unset here so the child `bash` cannot inherit them.
unset TELEGRAM_BOT_TOKEN TELEGRAM_CHAT_ID CROSSTRADE_SECRET_KEY

TEST_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET="${TEST_DIR}/../live-trading-check.sh"

PASS=0
FAIL=0

assert_eq() {
    local label="$1" expected="$2" actual="$3"
    if [[ "$expected" == "$actual" ]]; then
        printf '  PASS  %s\n' "$label"; PASS=$((PASS + 1))
    else
        printf '  FAIL  %s\n        expected: %s\n        actual:   %s\n' "$label" "$expected" "$actual"; FAIL=$((FAIL + 1))
    fi
}
assert_contains() {
    local label="$1" needle="$2" haystack="$3"
    if [[ "$haystack" == *"$needle"* ]]; then
        printf '  PASS  %s\n' "$label"; PASS=$((PASS + 1))
    else
        printf '  FAIL  %s\n        needle: %s\n        in:     %s\n' "$label" "$needle" "$haystack"; FAIL=$((FAIL + 1))
    fi
}
assert_not_contains() {
    local label="$1" needle="$2" haystack="$3"
    if [[ "$haystack" != *"$needle"* ]]; then
        printf '  PASS  %s\n' "$label"; PASS=$((PASS + 1))
    else
        printf '  FAIL  %s\n        unexpected: %s\n        in:         %s\n' "$label" "$needle" "$haystack"; FAIL=$((FAIL + 1))
    fi
}
assert_no_file() {
    local label="$1" path="$2"
    if [[ ! -e "$path" ]]; then
        printf '  PASS  %s\n' "$label"; PASS=$((PASS + 1))
    else
        printf '  FAIL  %s\n        file unexpectedly exists: %s\n' "$label" "$path"; FAIL=$((FAIL + 1))
    fi
}

[[ -f "$TARGET" ]] || { echo "FATAL: cannot find $TARGET"; exit 1; }

# ---------------------------------------------------------------------------
# Build a self-contained temp "repo" so REPO_ROOT / ENGINE_DIR resolve under our
# control, and a PATH of controlled stubs. `sudo` records any invocation (so a
# reached `sudo systemctl restart ralph-live` leaves a marker we can assert on);
# every other external binary is a benign no-op so that IF the gate ever regressed
# and the script proceeded, the test still touches nothing real.
# ---------------------------------------------------------------------------
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

mkdir -p "$TMP/repo/scripts" "$TMP/repo/engine" "$TMP/stubs"
cp "$TARGET" "$TMP/repo/scripts/live-trading-check.sh"
chmod +x "$TMP/repo/scripts/live-trading-check.sh"

RESTART_MARKER="$TMP/RESTART_CALLED"

# sudo stub: record any `sudo systemctl restart ...` into the marker, then succeed.
cat > "$TMP/stubs/sudo" <<STUB
#!/usr/bin/env bash
if [[ "\$*" == *"restart"* ]]; then echo "\$*" >> "$RESTART_MARKER"; fi
# \`sudo systemctl is-active ralph-live\` returns RALPH_TEST_LIVE_ACTIVE (default
# "active" so a non-gated run would NOT restart; Test 4 sets "inactive" to force
# Section 2 into the restart branch and prove the marker mechanism is real).
case "\$*" in
  *is-active*) echo "\${RALPH_TEST_LIVE_ACTIVE:-active}" ;;
  *MainPID*)   echo "1" ;;
esac
exit 0
STUB
# systemctl / psql / curl / docker / ss / journalctl: benign no-ops returning
# innocuous values so a non-gated run cannot error out or touch anything real.
for b in systemctl psql curl docker ss journalctl jq comm; do
    cat > "$TMP/stubs/$b" <<'STUB'
#!/usr/bin/env bash
case "$*" in *is-active*) echo "active" ;; *) : ;; esac
exit 0
STUB
    chmod +x "$TMP/stubs/$b"
done
chmod +x "$TMP/stubs/sudo"

run_script() {
    # $1 = sentinel-present (1) or absent (0); writes to stdout+stderr combined.
    local present="$1"
    local sentinel="$TMP/repo/.ralph-decommissioned"
    rm -f "$sentinel" "$RESTART_MARKER"
    [[ "$present" == "1" ]] && : > "$sentinel"
    PATH="$TMP/stubs:$PATH" \
        bash "$TMP/repo/scripts/live-trading-check.sh" 2>&1
}

# ---------------------------------------------------------------------------
# Test 1 — sentinel PRESENT: whole script no-ops, exit 0, breadcrumb, no restart.
# ---------------------------------------------------------------------------
printf '\nTest 1 — decommissioned host (sentinel present) -> no-op exit 0\n'
OUT1="$(run_script 1)"; RC1=$?
assert_eq        "exit code is 0"                         "0"   "$RC1"
assert_contains  "prints DECOMMISSIONED breadcrumb"       "DECOMMISSIONED host" "$OUT1"
assert_contains  "breadcrumb cites issue #809"            "#809" "$OUT1"
# Decisive money-path assertion: Section 2's sudo-restart was never reached.
assert_no_file   "sudo systemctl restart NEVER called"    "$RESTART_MARKER"
# Proves it short-circuited BEFORE the credential load / any section ran.
assert_not_contains "did not reach credential check"      "Telegram credentials not found" "$OUT1"

# ---------------------------------------------------------------------------
# Test 2 — sentinel ABSENT (live host): gate does NOT fire; the script proceeds
# past the gate to the credential check (no engine/.env in the temp repo → it
# exits 1 with the cred error). This proves the gate is sentinel-scoped and never
# gates a live host such as the Mac reverse-check writer or ralph-live.
# ---------------------------------------------------------------------------
printf '\nTest 2 — live host (sentinel absent) -> gate does NOT fire\n'
OUT2="$(run_script 0)"; RC2=$?
assert_not_contains "no DECOMMISSIONED breadcrumb"        "DECOMMISSIONED host" "$OUT2"
assert_contains     "reached credential check past gate"  "Telegram credentials not found" "$OUT2"
assert_eq           "cred-check exit is 1 (proceeded)"    "1"   "$RC2"
assert_no_file      "still no restart marker"             "$RESTART_MARKER"

# ---------------------------------------------------------------------------
# Test 3 — RALPH_DECOMMISSION_SENTINEL override path is honored (the seam the
# operator/tests use to point the gate at an explicit file).
# ---------------------------------------------------------------------------
printf '\nTest 3 — RALPH_DECOMMISSION_SENTINEL override honored\n'
rm -f "$TMP/repo/.ralph-decommissioned" "$RESTART_MARKER"
ALT="$TMP/alt-sentinel"; : > "$ALT"
OUT3="$(PATH="$TMP/stubs:$PATH" RALPH_DECOMMISSION_SENTINEL="$ALT" \
        bash "$TMP/repo/scripts/live-trading-check.sh" 2>&1)"; RC3=$?
assert_eq        "override: exit 0"                       "0"   "$RC3"
assert_contains  "override: breadcrumb names alt path"    "$ALT" "$OUT3"
assert_no_file   "override: no restart called"            "$RESTART_MARKER"

# ---------------------------------------------------------------------------
# Test 4 — NON-VACUITY: a non-gated run that reaches Section 2 DOES write the
# restart marker. Without this, Test 1's "no marker" could pass even if the stub
# never records anything. Provide a fake engine/.env so the script passes the
# credential check and proceeds, and force ralph-live inactive so Section 2 calls
# `sudo systemctl restart ralph-live` (recorded by the sudo stub).
# ---------------------------------------------------------------------------
printf '\nTest 4 — non-gated run reaching Section 2 DOES record a restart (marker is real)\n'
printf 'TELEGRAM_BOT_TOKEN=x\nTELEGRAM_CHAT_ID=y\nCROSSTRADE_SECRET_KEY=z\n' > "$TMP/repo/engine/.env"
rm -f "$TMP/repo/.ralph-decommissioned" "$RESTART_MARKER"
OUT4="$(PATH="$TMP/stubs:$PATH" RALPH_TEST_LIVE_ACTIVE=inactive \
        bash "$TMP/repo/scripts/live-trading-check.sh" 2>&1 || true)"
assert_not_contains "not gated (no breadcrumb)"           "DECOMMISSIONED host" "$OUT4"
if [[ -f "$RESTART_MARKER" ]] && grep -q "restart" "$RESTART_MARKER"; then
    printf '  PASS  %s\n' "restart IS recorded when gate absent + ralph-live inactive"; PASS=$((PASS + 1))
else
    printf '  FAIL  %s\n        expected the sudo stub to record a restart in %s\n' \
        "restart IS recorded when gate absent + ralph-live inactive" "$RESTART_MARKER"; FAIL=$((FAIL + 1))
fi
rm -f "$TMP/repo/engine/.env"

# ---------------------------------------------------------------------------
printf '\n=========================================\n'
printf 'RESULTS: %d passed, %d failed\n' "$PASS" "$FAIL"
[[ "$FAIL" -eq 0 ]] && { echo "ALL TESTS PASSED"; exit 0; } || { echo "TESTS FAILED"; exit 1; }
