#!/bin/bash
# Regression test for edge-validate-wrapper.sh (issue #497) — stub-harness probe.
#
# Mirrors scripts/test_sunday_backfill_set_e.sh. Stubs python3 + curl + hostname,
# builds a fake engine/scripts layout so SCRIPT_DIR/ENGINE_DIR resolve into the
# sandbox, and asserts the three behaviours static grep can't:
#   CASE fail  — python3 exits non-zero  → wrapper captures it (gotcha #81),
#                fires the FAILED Telegram with the exit code, propagates exit.
#   CASE alarm — python3 exits 0 but prints the "🚨 WARNING" systemic-break line
#                → wrapper fires the SYSTEMIC-BREAK ALARM Telegram (producer/
#                consumer signal-emission: surfacing the alarm is the point).
#   CASE clean — python3 exits 0 with a SUMMARY → wrapper stays Telegram-silent.
#
# Run: bash scripts/test_edge_validate_wrapper.sh   (exit 0 = PASS)
set -uo pipefail
# Issue #2104: notify.sh defaults to RALPH_TELEGRAM_MODE=off (no Telegram send);
# this harness asserts on Telegram sends, so it runs in `all` mode.
export RALPH_TELEGRAM_MODE=all

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
WRAPPER="$SCRIPT_DIR/edge-validate-wrapper.sh"
[[ -f "$WRAPPER" ]] || { echo "FAIL: wrapper not found at $WRAPPER"; exit 1; }

FAIL_COUNT=0
fail() { echo "  FAIL: $1"; FAIL_COUNT=$((FAIL_COUNT + 1)); }
pass() { echo "  PASS: $1"; }

# Builds a sandbox, runs the wrapper with stubs, sets globals: RC, TRANSCRIPT.
run_case() {
    local mode="$1"
    TEST_TMP="$(mktemp -d)"
    local stub_bin="$TEST_TMP/stub-bin"
    local fake_engine="$TEST_TMP/engine"
    local fake_scripts="$TEST_TMP/scripts"
    TRANSCRIPT="$TEST_TMP/transcript.log"
    LOGFILE="$fake_engine/edge_validate.log"
    mkdir -p "$stub_bin" "$fake_engine/.venv/bin" "$fake_scripts"

    # novenv mode: omit the activate file (and never create venv python3) so the
    # wrapper's `! -x python3 && ! -f activate` venv-check aborts.
    if [[ "$mode" != "novenv" ]]; then
        cat > "$fake_engine/.venv/bin/activate" <<'EOF'
:
EOF
    fi
    cat > "$fake_engine/.env" <<'EOF'
TELEGRAM_BOT_TOKEN=stub-token
TELEGRAM_CHAT_ID=stub-chat
EOF
    touch "$fake_engine/edge_validate.log"
    cp "$WRAPPER" "$fake_scripts/edge-validate-wrapper.sh"
    cp "$SCRIPT_DIR/notify.sh" "$SCRIPT_DIR/notify.endpoint" "$fake_scripts/"
    chmod +x "$fake_scripts/notify.sh"
    echo "# stub" > "$fake_scripts/edge_validate.py"

    # python3 stub — behaviour varies by mode.
    case "$mode" in
        fail)
            cat > "$stub_bin/python3" <<EOF
#!/bin/bash
echo "python3 \$@" >> "$TRANSCRIPT"
echo "[ERROR] simulated edge_validate crash" >&2
exit 42
EOF
            ;;
        alarm)
            # Also emits the #1473 appeal funnel so the widened SUMMARY grep is
            # exercised on a path that actually SENDS the summary to Telegram.
            cat > "$stub_bin/python3" <<EOF
#!/bin/bash
echo "python3 \$@" >> "$TRANSCRIPT"
echo "  edge_validated : 0"
echo "  edge_rejected  : 0"
echo "  edge_rejected_final: 2"
echo "  discovered/defer: 20  (of which error/uncomputable defers: 18)"
echo "  errors         : 0"
echo "  appeals decided: 3  (overturned 1 / upheld 2; deferred-not-consumed 5)"
echo "  overturn rate (cumulative): 33.3% (1/3); kill-switch at 40% over >=50 decisions — below sample floor, not actionable yet"
echo "🚨 WARNING: 18/20 (90%) winners DEFERRED due to ERROR/uncomputable marks"
exit 0
EOF
            ;;
        killswitch|killswitch_fail)
            # #1473: the scorer prints the kill-switch and exits 0 (a policy signal,
            # not a run failure), so the WRAPPER is the only thing that can make it
            # reach a phone. killswitch_fail additionally exits non-zero to prove the
            # page is independent of exit code, not nested in the success branch.
            local ks_rc=0
            [[ "$mode" == "killswitch_fail" ]] && ks_rc=7
            cat > "$stub_bin/python3" <<EOF
#!/bin/bash
echo "python3 \$@" >> "$TRANSCRIPT"
echo "  edge_validated : 40"
echo "  edge_rejected  : 0"
echo "  edge_rejected_final: 60"
echo "  discovered/defer: 0  (of which error/uncomputable defers: 0)"
echo "  errors         : 0"
echo "  appeals decided: 100  (overturned 45 / upheld 55; deferred-not-consumed 12)"
echo "  overturn rate (cumulative): 45.0% (45/100); kill-switch at 40% over >=50 decisions — THRESHOLD EXCEEDED"
echo "🚨 KILL-SWITCH: L1 appeal overturn rate 45/100 (45.0%) exceeds the 40% criterion (#1473)."
exit $ks_rc
EOF
            ;;
        clean|includeall)
            cat > "$stub_bin/python3" <<EOF
#!/bin/bash
echo "python3 \$@" >> "$TRANSCRIPT"
echo "  edge_validated : 3"
echo "  edge_rejected  : 1"
echo "  discovered/defer: 4  (of which error/uncomputable defers: 0)"
echo "  errors         : 0"
exit 0
EOF
            ;;
        massreject)
            # #1472 Change B: reproduces the epic #1469 July run shape (16 validated /
            # 6400 rejected = 99.8% of decided). edge_validate exits 0 and prints the
            # marker block; the wrapper must page WARNING through notify.sh anyway —
            # exactly the producer/consumer signal-emission the ALARM case proves for
            # the systemic-break line. Every block line carries the marker.
            cat > "$stub_bin/python3" <<EOF
#!/bin/bash
echo "python3 \$@" >> "$TRANSCRIPT"
echo "  edge_validated : 16"
echo "  edge_rejected  : 6400"
echo "  discovered/defer: 12  (of which error/uncomputable defers: 0)"
echo "  errors         : 0"
echo "🚨 MASS-REJECTION TRIPWIRE: 6400/6416 (99.8%) of this run's DECIDED verdicts are rejections"
echo "🚨 MASS-REJECTION | cohort 2026-07: decided=6416 validated=16 rejected=6400 (99.8%) deferred=12"
exit 0
EOF
            ;;
        massreject_killswitch)
            # #1472 × #1473 coexistence. Both siblings landed an independent exit-0 page
            # into this wrapper, and each is captured by its OWN grep. A merge that kept
            # only one grep — or reused one variable for both markers — silently drops one
            # alert while every single-signal case above stays green. A run CAN legitimately
            # trip both: an appeal sweep whose window is hostile rejects at scale (tripwire)
            # while its overturn rate breaches the kill-switch criterion.
            cat > "$stub_bin/python3" <<EOF
#!/bin/bash
echo "python3 \$@" >> "$TRANSCRIPT"
echo "  edge_validated : 16"
echo "  edge_rejected  : 6400"
echo "  edge_rejected_final: 900"
echo "  discovered/defer: 12  (of which error/uncomputable defers: 0)"
echo "  errors         : 0"
echo "  appeals decided: 120  (overturned 60 / upheld 60; deferred-not-consumed 3)"
echo "🚨 MASS-REJECTION TRIPWIRE: 6400/6416 (99.8%) of this run's DECIDED verdicts are rejections"
echo "🚨 MASS-REJECTION | cohort 2026-07: decided=6416 validated=16 rejected=6400 (99.8%) deferred=12"
echo "🚨 KILL-SWITCH: appeal overturn rate 50.0% (60/120) exceeds the 40% criterion"
exit 0
EOF
            ;;
        timeout124_massreject)
            # #1496: edge_validate emits the tripwire before a later timeout. The
            # timeout stub below runs this output-producing child, then returns 124,
            # reproducing the healthy backlog-drain path that used to swallow the page.
            cat > "$stub_bin/python3" <<EOF
#!/bin/bash
echo "python3 \$@" >> "$TRANSCRIPT"
echo "  edge_validated : 16"
echo "  edge_rejected  : 6400"
echo "  discovered/defer: 12  (of which error/uncomputable defers: 0)"
echo "  errors         : 0"
echo "🚨 MASS-REJECTION TRIPWIRE: 6400/6416 (99.8%) of this run's DECIDED verdicts are rejections"
echo "🚨 MASS-REJECTION | cohort 2026-07: decided=6416 validated=16 rejected=6400 (99.8%) deferred=12"
exit 0
EOF
            ;;
        *)
            # used by the timeout124/novenv/lockheld modes (python3 may not run)
            cat > "$stub_bin/python3" <<EOF
#!/bin/bash
echo "python3 \$@" >> "$TRANSCRIPT"
echo "  edge_validated : 0"
exit 0
EOF
            ;;
    esac
    chmod +x "$stub_bin/python3"

    cat > "$stub_bin/curl" <<EOF
#!/bin/bash
echo "curl \$@" >> "$TRANSCRIPT"
EOF
    chmod +x "$stub_bin/curl"
    cat > "$stub_bin/hostname" <<EOF
#!/bin/bash
echo "test-host"
EOF
    chmod +x "$stub_bin/hostname"
    # flock is Linux-only (absent on the macOS test host); on dora it exists.
    # Stub it to acquire-OK so the wrapper proceeds past its concurrency guard.
    local flock_rc=0
    [[ "$mode" == "lockheld" ]] && flock_rc=1
    cat > "$stub_bin/flock" <<EOF
#!/bin/bash
exit $flock_rc
EOF
    chmod +x "$stub_bin/flock"
    # timeout is Linux-only (macOS has no `timeout`); on dora it exists. Stub it
    # to drop the duration arg and exec the command so the stub python3 runs —
    # except timeout124 mode, where it exits 124 to simulate a real timeout.
    if [[ "$mode" == timeout124* ]]; then
        if [[ "$mode" == "timeout124_banked" ]]; then
            # Model python banking 77 verdicts into the sentinel — written AFTER the
            # wrapper's pre-reset (real python increments during its run) — then the kill.
            cat > "$stub_bin/timeout" <<'EOF'
#!/bin/bash
echo 77 > "$EDGE_VALIDATE_PROGRESS_FILE"
exit 124
EOF
        elif [[ "$mode" == "timeout124_massreject" ]]; then
            cat > "$stub_bin/timeout" <<'EOF'
#!/bin/bash
shift
"$@"
exit 124
EOF
        else
            cat > "$stub_bin/timeout" <<'EOF'
#!/bin/bash
exit 124
EOF
        fi
    else
        cat > "$stub_bin/timeout" <<EOF
#!/bin/bash
shift
exec "\$@"
EOF
    fi
    chmod +x "$stub_bin/timeout"

    # #573: for the zero-progress timeout case, seed a STALE prior-run count. The
    # wrapper's pre-reset (echo 0 before python) MUST wipe it so the 124 branch reports
    # WEDGE, not the stale value (Forge MEDIUM). The banked case writes its count via the
    # timeout stub AFTER that pre-reset, so it is not seeded here.
    if [[ "$mode" == "timeout124" ]]; then
        echo "99" > "$fake_engine/.edge_validate_progress"
    fi

    # #729: all-statuses weekly mode is driven purely by env vars (the SEPARATE
    # ralph-edge-validate-all.service sets these). Exercise that path here.
    local include_all_env=()
    if [[ "$mode" == "includeall" ]]; then
        include_all_env=(
            EDGE_VALIDATE_INCLUDE_ALL=1
            "EDGE_VALIDATE_LABEL=Edge-Validate ALL (weekly #729)"
            "EDGE_VALIDATE_SCOPE_DESC=full all-statuses backlog"
        )
    fi

    # NOTE: env assignments produced by ARRAY EXPANSION are NOT recognized as
    # assignment-prefixes by bash (that detection happens at parse time on literal
    # tokens) — `${arr[@]} bash` would try to RUN a command named "VAR=val". Route
    # them through `env`, which applies expanded VAR=val words as real env. `PATH=`
    # stays a literal prefix so the stub bins resolve; empty array → plain `env bash`.
    RC=0
    ( PATH="$stub_bin:$PATH" env ${include_all_env[@]+"${include_all_env[@]}"} \
        bash "$fake_scripts/edge-validate-wrapper.sh" ) \
        > "$TEST_TMP/out" 2> "$TEST_TMP/err" || RC=$?
}

echo "── CASE fail ──"
run_case fail
[ "$RC" -eq 42 ] && pass "propagated python3 exit 42 (gotcha #81 recovery operator)" \
                 || fail "exit was $RC, expected 42"
grep -q "STARTING" "$TRANSCRIPT" && fail "STARTING Telegram fired" \
                 || pass "STARTING is Telegram-silent"
grep -q "python3" "$TRANSCRIPT" && pass "python3 stub was invoked" \
                 || fail "python3 never invoked — aborted before the guarded call"
if grep -q "FAILED" "$TRANSCRIPT" && grep -q "Exit code: 42" "$TRANSCRIPT"; then
    py=$(grep -n "python3" "$TRANSCRIPT" | head -1 | cut -d: -f1)
    fl=$(grep -n "FAILED" "$TRANSCRIPT" | head -1 | cut -d: -f1)
    [ -n "$py" ] && [ -n "$fl" ] && [ "$fl" -gt "$py" ] \
        && pass "FAILED Telegram (w/ Exit code: 42) fired AFTER python3" \
        || fail "FAILED order wrong (py=$py fl=$fl)"
else
    fail "FAILED Telegram or 'Exit code: 42' missing — set -e abort regression"
fi
rm -rf "$TEST_TMP"

echo "── CASE alarm (exit 0 + systemic-break) ──"
run_case alarm
[ "$RC" -eq 0 ] && pass "exit 0 on alarm-but-success" || fail "exit was $RC, expected 0"
grep -q "SYSTEMIC-BREAK ALARM" "$TRANSCRIPT" \
    && pass "ALARM Telegram fired on exit-0 systemic break (signal surfaced)" \
    || fail "ALARM Telegram NOT fired — systemic-break signal swallowed (ISC-6 broken)"
grep -q "COMPLETED" "$TRANSCRIPT" \
    && fail "COMPLETED fired alongside ALARM — should be one or the other" \
    || pass "no benign COMPLETED masking the alarm"
# #1473: the appeal funnel must ride the SUMMARY surface, not just the log. A grep
# that silently stopped matching would drop selectivity from every operator alert.
grep -q "appeals decided: 3" "$TRANSCRIPT" \
    && pass "appeal funnel counts reached the Telegram SUMMARY (#1473)" \
    || fail "appeal counts missing from SUMMARY — widened grep is not matching"
grep -q "overturn rate" "$TRANSCRIPT" \
    && pass "overturn rate reached the Telegram SUMMARY (#1473 AC3)" \
    || fail "overturn rate missing from SUMMARY — kill-switch measurement invisible"
grep -q "edge_rejected_final: 2" "$TRANSCRIPT" \
    && pass "edge_rejected_final count reached the SUMMARY (#1473)" \
    || fail "edge_rejected_final missing from SUMMARY"
grep -q "APPEAL OVERTURN KILL-SWITCH" "$TRANSCRIPT" \
    && fail "kill-switch paged on a run that never tripped it (false alarm)" \
    || pass "no false kill-switch page when the threshold is not exceeded"
rm -rf "$TEST_TMP"

echo "── CASE killswitch (#1473 exit 0 + overturn threshold exceeded) ──"
run_case killswitch
[ "$RC" -eq 0 ] && pass "exit 0 on kill-switch (policy signal, not a run failure)" \
                || fail "exit was $RC, expected 0"
grep -q "APPEAL OVERTURN KILL-SWITCH" "$TRANSCRIPT" \
    && pass "KILL-SWITCH Telegram fired on exit-0 threshold breach (#1473 AC3)" \
    || fail "KILL-SWITCH Telegram NOT fired — the scorer exits 0, so this page is the only signal"
grep -q "CRITICAL" "$TRANSCRIPT" \
    && pass "kill-switch pages at CRITICAL (INFO/DIGEST would batch and never reach a phone)" \
    || fail "kill-switch severity too low to reach a phone"
grep -q "SYSTEMIC-BREAK ALARM" "$TRANSCRIPT" \
    && fail "systemic-break alarm fired on a kill-switch run (conditions conflated)" \
    || pass "kill-switch and systemic-break are independent conditions"
rm -rf "$TEST_TMP"

echo "── CASE killswitch_fail (#1473 page is independent of exit code) ──"
run_case killswitch_fail
[ "$RC" -eq 7 ] && pass "propagated exit 7" || fail "exit was $RC, expected 7"
grep -q "APPEAL OVERTURN KILL-SWITCH" "$TRANSCRIPT" \
    && pass "kill-switch still paged on a FAILING run (not nested in the success branch)" \
    || fail "kill-switch swallowed when the run also failed — a tripped switch must never be lost"
grep -q "Exit code: 7" "$TRANSCRIPT" \
    && pass "FAILED Telegram also fired — both signals delivered" \
    || fail "FAILED Telegram missing alongside the kill-switch"
rm -rf "$TEST_TMP"

echo "── CASE massreject (#1472: exit 0 + cohort mass-rejection tripwire) ──"
run_case massreject
[ "$RC" -eq 0 ] && pass "exit 0 on tripwire-but-success" || fail "exit was $RC, expected 0"
grep -q "COHORT MASS-REJECTION" "$TRANSCRIPT" \
    && pass "MASS-REJECTION Telegram fired on exit-0 tripwire (#1472 AC2)" \
    || fail "MASS-REJECTION Telegram NOT fired — the #1469 signature stays unnoticed (AC2 broken)"
grep -q -- "--severity WARNING" "$TRANSCRIPT" \
    && pass "paged at WARNING (INFO/DIGEST would BATCH with no drain — gotchas #104-105)" \
    || fail "not sent at WARNING severity — an INFO tripwire never reaches a phone"
grep -q "notify.sh\|api.telegram.org" "$TRANSCRIPT" \
    && pass "routed through the notify chokepoint, not a hand-rolled curl (#1310)" \
    || fail "no notify transport observed"
grep -q "cohort 2026-07: decided=6416" "$TRANSCRIPT" \
    && pass "per-cohort breakdown reached the alert body (one grep captured the block)" \
    || fail "cohort breakdown lost — marker-prefix capture is broken"
grep -q "SYSTEMIC-BREAK ALARM" "$TRANSCRIPT" \
    && fail "mass-rejection wrongly triggered the CRITICAL systemic-break alert (marker collision)" \
    || pass "no marker collision with the '🚨 WARNING' systemic-break alert"
rm -rf "$TEST_TMP"

echo "── CASE massreject_killswitch (#1472 × #1473 both signals in one run) ──"
run_case massreject_killswitch
[ "$RC" -eq 0 ] && pass "exit 0 when both exit-0 signals trip" || fail "exit was $RC, expected 0"
grep -q "COHORT MASS-REJECTION" "$TRANSCRIPT" \
    && pass "#1472 tripwire still paged alongside the kill-switch" \
    || fail "#1472 page LOST when #1473 also tripped — a merge dropped one of the two greps"
grep -q "APPEAL OVERTURN KILL-SWITCH" "$TRANSCRIPT" \
    && pass "#1473 kill-switch still paged alongside the tripwire" \
    || fail "#1473 page LOST when #1472 also tripped — a merge dropped one of the two greps"
grep -q "cohort 2026-07: decided=6416" "$TRANSCRIPT" \
    && pass "cohort breakdown survived the two-signal run" \
    || fail "cohort breakdown lost in the two-signal run"
grep -q "overturn rate 50.0%" "$TRANSCRIPT" \
    && pass "overturn detail survived the two-signal run" \
    || fail "overturn detail lost in the two-signal run"
grep -q "SYSTEMIC-BREAK ALARM" "$TRANSCRIPT" \
    && fail "either marker wrongly matched the '🚨 WARNING' systemic-break grep" \
    || pass "neither marker collides with the systemic-break alert"
rm -rf "$TEST_TMP"

echo "── CASE clean ──"
run_case clean
[ "$RC" -eq 0 ] && pass "exit 0 on clean run" || fail "exit was $RC, expected 0"
grep -q '^curl ' "$TRANSCRIPT" && fail "clean completion called Telegram" \
    || pass "clean completion is Telegram-silent"
grep -q "SYSTEMIC-BREAK ALARM" "$TRANSCRIPT" \
    && fail "ALARM fired on a clean run (false alarm)" \
    || pass "no false alarm on clean run"
grep -q "COHORT MASS-REJECTION" "$TRANSCRIPT" \
    && fail "#1472 tripwire fired on a 3-validated/1-rejected run (false positive)" \
    || pass "no false mass-rejection page on a healthy run (#1472)"
# #729: default (no EDGE_VALIDATE_INCLUDE_ALL) must NOT pass --include-all-statuses,
# so the nightly P1 drain stays 'discovered'-only and byte-identical.
grep -q -- "--include-all-statuses" "$TRANSCRIPT" \
    && fail "default mode wrongly passed --include-all-statuses (#729 nightly regression)" \
    || pass "default mode omits --include-all-statuses (nightly byte-identical, #729)"
grep -q "Edge-Validate (P1): COMPLETED" "$TRANSCRIPT" \
    && fail "clean default label leaked through Telegram" \
    || pass "default clean label is Telegram-silent"
rm -rf "$TEST_TMP"

echo "── CASE includeall (#729 weekly all-statuses mode) ──"
run_case includeall
[ "$RC" -eq 0 ] && pass "exit 0 on clean all-statuses run" || fail "exit was $RC, expected 0"
grep -q -- "--include-all-statuses" "$TRANSCRIPT" \
    && pass "EDGE_VALIDATE_INCLUDE_ALL=1 passes --include-all-statuses to edge_validate.py" \
    || fail "all-statuses flag NOT passed — weekly re-score would silently only drain 'discovered'"
grep -q "Edge-Validate ALL (weekly #729): COMPLETED" "$TRANSCRIPT" \
    && fail "clean custom label leaked through Telegram" \
    || pass "custom clean label is Telegram-silent"
grep -q '^curl ' "$TRANSCRIPT" && fail "all-statuses clean completion called Telegram" \
    || pass "all-statuses clean completion is Telegram-silent"
rm -rf "$TEST_TMP"

echo "── CASE timeout124 (stale count pre-reset → WEDGE warning) ──"
run_case timeout124
[ "$RC" -eq 124 ] && pass "propagated exit 124 on timeout" || fail "exit was $RC, expected 124"
grep -q "TIMED OUT" "$TRANSCRIPT" && pass "TIMED OUT Telegram fired" \
    || fail "TIMED OUT Telegram missing"
# #573 (Forge MEDIUM): a STALE prior-run count (99) was seeded; the wrapper's pre-reset
# must wipe it to 0 so a wedge-before-main()-reset reports WEDGE, not a false drain.
grep -q "ZERO winners banked" "$TRANSCRIPT" && pass "zero-progress timeout warns WEDGE (#573)" \
    || fail "WEDGE warning missing on zero-progress timeout"
grep -q "Banked 99" "$TRANSCRIPT" \
    && fail "stale prior-run count leaked — wrapper pre-reset did NOT wipe it (Forge MEDIUM)" \
    || pass "wrapper pre-reset wiped the stale 99 count (Forge MEDIUM)"
rm -rf "$TEST_TMP"

echo "── CASE timeout124_banked (progress banked → healthy drain) ──"
run_case timeout124_banked
[ "$RC" -eq 124 ] && pass "propagated exit 124 on timeout (banked)" || fail "exit was $RC, expected 124"
grep -q "Banked 77 winner" "$TRANSCRIPT" && pass "banked count surfaced as healthy drain (#573)" \
    || fail "banked-count line missing on progress timeout"
grep -q "ZERO winners banked" "$TRANSCRIPT" \
    && fail "false WEDGE warning when progress was banked" \
    || pass "no false WEDGE when progress banked"
rm -rf "$TEST_TMP"

echo "── CASE timeout124_massreject (#1496 tripwire survives timeout) ──"
run_case timeout124_massreject
[ "$RC" -eq 124 ] && pass "propagated exit 124 on mass-rejection timeout" || fail "exit was $RC, expected 124"
grep -q "COHORT MASS-REJECTION" "$TRANSCRIPT" \
    && pass "MASS-REJECTION Telegram fired despite timeout (#1496)" \
    || fail "MASS-REJECTION Telegram swallowed on exit 124 — #1496 regression"
grep -q "TIMED OUT" "$TRANSCRIPT" \
    && pass "TIMED OUT Telegram also fired alongside the tripwire" \
    || fail "TIMED OUT Telegram missing alongside mass-rejection tripwire"
grep -q "ALERT-RECEIPT .*type=edge_validate_mass_rejection" "$LOGFILE" \
    && pass "mass-rejection page delivery receipt logged (#1496)" \
    || fail "ALERT-RECEIPT missing for mass-rejection page"
rm -rf "$TEST_TMP"

echo "── CASE novenv ──"
run_case novenv
[ "$RC" -eq 1 ] && pass "exit 1 on missing venv" || fail "exit was $RC, expected 1"
grep -q "ABORTED" "$TRANSCRIPT" && pass "ABORTED Telegram fired on missing venv" \
    || fail "ABORTED Telegram missing"
rm -rf "$TEST_TMP"

echo "── CASE lockheld ──"
run_case lockheld
[ "$RC" -eq 0 ] && pass "exit 0 when lock held (clean skip)" || fail "exit was $RC, expected 0"
grep -q "STARTING" "$TRANSCRIPT" 2>/dev/null \
    && fail "STARTING fired despite held lock — concurrency guard broken" \
    || pass "no STARTING when lock held (guard short-circuited)"
grep -q "SKIPPED" "$LOGFILE" && pass "SKIPPED written to log when lock held" \
    || fail "SKIPPED not in log on held lock"
rm -rf "$TEST_TMP"

echo ""
if [ "$FAIL_COUNT" -eq 0 ]; then
    echo "ALL PASSED — edge-validate-wrapper.sh stub-harness green"
    exit 0
else
    echo "$FAIL_COUNT assertion(s) failed"
    exit 1
fi
