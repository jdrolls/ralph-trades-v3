#!/bin/bash
# test_copy_path_canary_wrapper.sh — stub harness for copy-path-canary-wrapper.sh (#1268).
#
# Grep and `bash -n` prove a line exists; they do not prove control flow reaches
# it. This harness runs the real wrapper against stubbed python3/curl/timeout in
# a scratch tree and asserts the behaviour that actually matters:
#   1. a fake venv + PASS run exits 0 and sends no Telegram
#   2. FAIL_NO_MIRROR fires an ALARM Telegram
#   3. an un-flattenable position escalates to SYSTEM-CRITICAL, outranking ALARM
#   4. exit 124 (timeout) warns that a position may still be open
#   5. a missing venv aborts loudly with a Telegram and non-zero exit
#   6. gotcha #81 — a non-zero python3 exit is CAPTURED, not swallowed by set -e
#   7. a detection-lag warning is one WARNING Telegram, never a FAILED page
#   8. an unroutable copier route pages instead of skipping silently (#1428)
#   9. an unverifiable route pages too — fail-closed, never assumed armed
#  10. a refused mirror-fill tag warns without claiming an open position
#  11. SYSTEM-CRITICAL still outranks the new route-skip branch
set -uo pipefail

WRAPPER="$(cd "$(dirname "$0")" && pwd)/copy-path-canary-wrapper.sh"
PASS=0
FAIL=0

pass() { echo "  ✓ $1"; PASS=$((PASS + 1)); }
fail() { echo "  ✗ $1"; FAIL=$((FAIL + 1)); }

# Build a scratch repo tree: <root>/scripts/<wrapper> + <root>/engine/.venv
# `python3` and `curl` are shadowed by stubs on PATH; the wrapper never knows.
make_tree() {
    local root="$1" with_venv="$2" py_exit="$3" py_stdout="$4"
    mkdir -p "$root/scripts" "$root/engine" "$root/stubs"
    cp "$WRAPPER" "$root/scripts/copy-path-canary-wrapper.sh"
    # #1310: wrapper delivers through the notify chokepoint.
    cp "$(dirname "$WRAPPER")/notify.sh" "$(dirname "$WRAPPER")/notify.endpoint" "$root/scripts/"
    chmod +x "$root/scripts/notify.sh"
    # The wrapper reads config + Telegram creds from engine/.env.
    printf 'TELEGRAM_BOT_TOKEN=stub-token\nTELEGRAM_CHAT_ID=stub-chat\n' > "$root/engine/.env"
    if [[ "$with_venv" == "yes" ]]; then
        mkdir -p "$root/engine/.venv/bin"
        printf '#!/bin/bash\nexport PATH="%s/engine/.venv/bin:%s/stubs:$PATH"\n' "$root" "$root" > "$root/engine/.venv/bin/activate"
    fi
    cat > "$root/stubs/python3" <<STUB
#!/bin/bash
cat <<'PAYLOAD'
${py_stdout}
PAYLOAD
exit ${py_exit}
STUB
    # Record every Telegram send so assertions can inspect them.
    cat > "$root/stubs/curl" <<STUB
#!/bin/bash
echo "CURL_CALLED \$*" >> "$root/telegram.log"
exit 0
STUB
    # Pass-through timeout: run the python stub, preserve its exit code.
    cat > "$root/stubs/timeout" <<'STUB'
#!/bin/bash
stub_dir="$(cd "$(dirname "$0")" && pwd)"
shift            # drop the duration argument
"$stub_dir/python3" "${@:2}"  # drop the python3 command name too
STUB
    # macOS has no flock; the real Linux host does. Stub it so the harness runs
    # anywhere. Case 0 below covers the genuinely-missing-flock branch.
    printf '#!/bin/bash\nexit 0\n' > "$root/stubs/flock"
    chmod +x "$root/stubs/python3" "$root/stubs/curl" "$root/stubs/timeout" "$root/stubs/flock"
    if [[ "$with_venv" == "yes" ]]; then
        cp "$root/stubs/python3" "$root/engine/.venv/bin/python3"
        chmod +x "$root/engine/.venv/bin/python3"
    fi
}

run_wrapper() {
    local root="$1"
    ( PATH="$root/stubs:$PATH" bash "$root/scripts/copy-path-canary-wrapper.sh" \
        > "$root/stdout.log" 2>&1 )
    echo $?
}

echo "── 0. missing flock aborts loudly (never a silent skip) ──────"
ROOT="$(mktemp -d)"
make_tree "$ROOT" yes 0 "SUMMARY: verdict=PASS"
rm -f "$ROOT/stubs/flock"
# Drop the stub and keep the normal PATH: flock then resolves only if the host
# genuinely ships it. macOS does not, which is what makes this case runnable.
if command -v flock > /dev/null 2>&1; then
    echo "  – skipped: this host HAS flock, cannot simulate absence via PATH"
else
    RC="$(run_wrapper "$ROOT")"
    [[ "$RC" == "1" ]] && pass "exit 1 when flock is unavailable" || fail "expected exit 1, got $RC"
    if grep -q "CURL_CALLED" "$ROOT/telegram.log" 2>/dev/null; then
        pass "missing-flock Telegram fired (not a silent exit 0)"
    else
        fail "silent skip on missing flock — the #1268 failure mode"
    fi
fi
rm -rf "$ROOT"

echo "── 1. healthy PASS run ───────────────────────────────────────"
ROOT="$(mktemp -d)"
make_tree "$ROOT" yes 0 "SUMMARY: verdict=PASS leader=SimCT-Goat-2 flat_verified=True"
RC="$(run_wrapper "$ROOT")"
[[ "$RC" == "0" ]] && pass "exit 0 on PASS" || fail "expected exit 0, got $RC"
if [[ ! -f "$ROOT/telegram.log" ]]; then
    pass "no Telegram on a clean PASS (silence is the healthy signal)"
else
    fail "PASS run should not page: $(cat "$ROOT/telegram.log")"
fi
grep -q "verdict=PASS" "$ROOT/engine/copy_path_canary.log" \
    && pass "summary written to the run log" || fail "summary missing from log"
rm -rf "$ROOT"

echo "── 2. FAIL_NO_MIRROR pages an ALARM ──────────────────────────"
ROOT="$(mktemp -d)"
make_tree "$ROOT" yes 1 "🚨 ALARM: copy-path-canary FAIL_NO_MIRROR — follower silent
SUMMARY: verdict=FAIL_NO_MIRROR leader=SimCT-Goat-2 flat_verified=True"
RC="$(run_wrapper "$ROOT")"
[[ "$RC" == "1" ]] && pass "non-zero exit propagates" || fail "expected exit 1, got $RC"
if grep -q "ALARM" "$ROOT/telegram.log" 2>/dev/null; then
    pass "ALARM Telegram fired"
else
    fail "no ALARM Telegram sent"
fi
rm -rf "$ROOT"

echo "── 3. un-flattenable position escalates to SYSTEM-CRITICAL ───"
ROOT="$(mktemp -d)"
make_tree "$ROOT" yes 1 "🚨 SYSTEM-CRITICAL: copy-path-canary COULD NOT VERIFY FLAT — POSITION NOT FLAT
🚨 ALARM: copy-path-canary FAIL_NO_MIRROR — follower silent
SUMMARY: verdict=FAIL_NO_MIRROR flat_verified=False"
RC="$(run_wrapper "$ROOT")"
if grep -q "SYSTEM-CRITICAL" "$ROOT/telegram.log" 2>/dev/null; then
    pass "SYSTEM-CRITICAL Telegram fired"
else
    fail "no SYSTEM-CRITICAL Telegram sent"
fi
# The critical branch must WIN, not send both messages.
if [[ "$(grep -c CURL_CALLED "$ROOT/telegram.log" 2>/dev/null || echo 0)" == "1" ]]; then
    pass "SYSTEM-CRITICAL outranks ALARM (single page, not two)"
else
    fail "expected exactly one page, got $(grep -c CURL_CALLED "$ROOT/telegram.log" 2>/dev/null || echo 0)"
fi
rm -rf "$ROOT"

echo "── 4. timeout warns a position may be open ───────────────────"
ROOT="$(mktemp -d)"
make_tree "$ROOT" yes 124 ""
RC="$(run_wrapper "$ROOT")"
[[ "$RC" == "124" ]] && pass "exit 124 propagates" || fail "expected exit 124, got $RC"
if grep -qi "TIMED.OUT" "$ROOT/telegram.log" 2>/dev/null; then
    pass "timeout Telegram fired"
else
    fail "no timeout Telegram sent"
fi
rm -rf "$ROOT"

echo "── 5. missing venv aborts loudly ─────────────────────────────"
ROOT="$(mktemp -d)"
make_tree "$ROOT" no 0 ""
RC="$(run_wrapper "$ROOT")"
[[ "$RC" == "1" ]] && pass "exit 1 when venv is absent" || fail "expected exit 1, got $RC"
if grep -q "CURL_CALLED" "$ROOT/telegram.log" 2>/dev/null; then
    pass "abort Telegram fired"
else
    fail "silent abort — no Telegram sent"
fi
rm -rf "$ROOT"

echo "── 6. gotcha #81 — non-zero exit is captured, not swallowed ──"
ROOT="$(mktemp -d)"
make_tree "$ROOT" yes 3 "SUMMARY: verdict=ERROR flat_verified=False"
RC="$(run_wrapper "$ROOT")"
if [[ "$RC" == "3" ]]; then
    pass "exit 3 captured through set -e (the #81 trap)"
else
    fail "exit code swallowed: expected 3, got $RC"
fi
grep -q "FAILED with exit code 3" "$ROOT/engine/copy_path_canary.log" \
    && pass "failure recorded in the run log" || fail "failure not logged"
rm -rf "$ROOT"

echo "── 7. detection lag pages one WARNING, never FAILED ─────────"
ROOT="$(mktemp -d)"
make_tree "$ROOT" yes 0 "⚠️ WARNING: copy-path-canary LAYER-1 FILL NOT OBSERVED IN WINDOW (detection lag, not a copier verdict) — leader fill arrived late
SUMMARY: verdict=LAYER1_NO_LEADER_FILL_OBSERVED flat_verified=True"
RC="$(run_wrapper "$ROOT")"
[[ "$RC" == "0" ]] && pass "warning run exits 0" || fail "expected exit 0, got $RC"
if [[ "$(grep -c CURL_CALLED "$ROOT/telegram.log" 2>/dev/null || echo 0)" == "1" ]]; then
    pass "exactly one WARNING Telegram fired"
else
    fail "expected exactly one warning page, got $(grep -c CURL_CALLED "$ROOT/telegram.log" 2>/dev/null || echo 0)"
fi
if grep -q "Copy-Path-Canary (#1268): WARNING" "$ROOT/telegram.log" 2>/dev/null; then
    pass "the delivered body is the WARNING page"
else
    fail "delivered body was not the WARNING page"
fi
if grep -qE "SYSTEM-CRITICAL|: FAILED" "$ROOT/telegram.log" 2>/dev/null; then
    fail "warning run escalated to CRITICAL or FAILED"
else
    pass "warning run did not double-page as CRITICAL or FAILED"
fi
rm -rf "$ROOT"

# Severity is NOT observable at runtime here: notify.sh calls curl for every
# severity (the INFO->BATCH routing lives downstream in notify.py), and notify.sh
# is invoked by absolute path so PATH cannot stub it. Assert it on the source
# instead, and say so — a runtime claim we cannot actually make would be worse.
# Gotchas #104-105: INFO/DIGEST map to BATCH and there is NO batch drain, so an
# INFO here would be logged and never reach a phone.
if [[ "$(grep -c 'copy_path_canary WARNING$' "$WRAPPER")" == "1" ]] \
   && ! grep -qE 'copy_path_canary (INFO|DIGEST)$' "$WRAPPER"; then
    pass "wrapper source sends the warning branch at WARNING, never INFO/DIGEST (static)"
else
    fail "warning branch severity is not WARNING in the wrapper source"
fi

echo "── 8. an unroutable copier route pages, never silently skips ─"
# #1428: SKIP_NO_COPIER_ROUTE exits 0 and emits no 🚨 line. Before this branch the
# run was indistinguishable from a healthy PASS — the copy path is UNMONITORED and
# nothing said so. Case 1 asserts silence on PASS, so this asserts the opposite.
ROOT="$(mktemp -d)"
make_tree "$ROOT" yes 0 \
  "SUMMARY: verdict=SKIP_NO_COPIER_ROUTE leader=SimCT-Bulenox-1 follower=BX-M103090070163 instrument=MES reason=no matching copier tab"
CODE="$(run_wrapper "$ROOT")"
[[ "$CODE" == "0" ]] && pass "route skip exits 0 (no orders were placed)" \
                     || fail "route skip should exit 0, got $CODE"
if [[ "$(grep -c CURL_CALLED "$ROOT/telegram.log" 2>/dev/null || echo 0)" == "1" ]]; then
    pass "exactly one Telegram fired for the unroutable route"
else
    fail "unroutable route did not page exactly once"
fi
# The empty-<pre> regression: WARNINGS is blank on a pure route skip, so the body
# must be sourced from ROUTE_SKIPS or the operator gets a page with no content.
if grep -q "SKIP_NO_COPIER_ROUTE" "$ROOT/telegram.log" 2>/dev/null; then
    pass "the page names the verdict (body is not an empty <pre>)"
else
    fail "route-skip page carried no route detail"
fi
grep -qE "SYSTEM-CRITICAL|: ALARM" "$ROOT/telegram.log" 2>/dev/null \
    && fail "route skip escalated past WARNING" \
    || pass "route skip pages WARNING tier, not ALARM/CRITICAL"
rm -rf "$ROOT"

echo "── 9. an unverifiable route also pages (fail-closed) ─────────"
# An unreadable CopyTrading.xml means we cannot claim the route is armed OR
# broken. Silence would read as health; this must be as loud as case 8.
ROOT="$(mktemp -d)"
make_tree "$ROOT" yes 0 \
  "SUMMARY: verdict=SKIP_ROUTE_UNVERIFIABLE leader=SimCT-Apex-1 follower=APEX2573690000058 instrument=NQ reason=SSH fetch from nt-windows failed"
CODE="$(run_wrapper "$ROOT")"
[[ "$CODE" == "0" ]] && pass "unverifiable route exits 0" \
                     || fail "unverifiable route should exit 0, got $CODE"
grep -q "SKIP_ROUTE_UNVERIFIABLE" "$ROOT/telegram.log" 2>/dev/null \
    && pass "unverifiable route pages with its reason" \
    || fail "unverifiable route did not page"
rm -rf "$ROOT"

echo "── 10. a failed mirror tag warns (audit isolation is exposed) ─"
# Tagging keeps canary mirror fills out of build_copy_trade_parity_records. If it
# could not run, the audit may raise a spurious F_COPY_TRADE_PNL_DIVERGENCE — worth
# a WARNING, but NOT worded as an open-position emergency.
ROOT="$(mktemp -d)"
make_tree "$ROOT" yes 0 "⚠️ WARNING: copy-path-canary COULD NOT TAG MIRROR FILLS — refused to tag 9 rows, expected <= 4
SUMMARY: verdict=PASS mirror_fills_tagged=0 tagging_note=refused to tag 9 rows, expected <= 4"
CODE="$(run_wrapper "$ROOT")"
[[ "$CODE" == "0" ]] && pass "tagging warning does not fail the run" \
                     || fail "tagging warning should exit 0, got $CODE"
grep -q "COULD NOT TAG MIRROR FILLS" "$ROOT/telegram.log" 2>/dev/null \
    && pass "tagging failure reaches the operator" \
    || fail "tagging failure was silent"
grep -q "SYSTEM-CRITICAL" "$ROOT/telegram.log" 2>/dev/null \
    && fail "tagging warning wrongly escalated to SYSTEM-CRITICAL" \
    || pass "tagging warning is not worded as an open-position emergency"
rm -rf "$ROOT"

echo "── 11. SYSTEM-CRITICAL still outranks a route skip ───────────"
# Precedence regression guard: adding a WARNING branch must not let a stranded
# real position be reported as a mere route skip.
ROOT="$(mktemp -d)"
make_tree "$ROOT" yes 1 "🚨 SYSTEM-CRITICAL: copy-path-canary COULD NOT VERIFY FLAT — POSITION NOT FLAT on ['BX-M103090070163']
SUMMARY: verdict=SKIP_NO_COPIER_ROUTE flat_verified=False orders_placed=2"
run_wrapper "$ROOT" > /dev/null
if [[ "$(grep -c CURL_CALLED "$ROOT/telegram.log" 2>/dev/null || echo 0)" == "1" ]] \
   && grep -q "SYSTEM-CRITICAL" "$ROOT/telegram.log" 2>/dev/null; then
    pass "SYSTEM-CRITICAL wins the precedence chain (single page)"
else
    fail "route skip masked or duplicated the SYSTEM-CRITICAL page"
fi
rm -rf "$ROOT"

echo
echo "═══ stub harness: ${PASS} passed, ${FAIL} failed ═══"
[[ "$FAIL" -eq 0 ]] || exit 1
