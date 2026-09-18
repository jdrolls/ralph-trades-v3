#!/usr/bin/env bash
# #1155 runtime harness: the audit wrapper must consume the audit's authoritative
# Category F/I token, while retaining a loud compatibility fallback for old artifacts.

set -uo pipefail

TEST_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "$TEST_DIR/../.." && pwd)"
TARGET="$REPO_DIR/scripts/post-market-audit-wrapper.sh"

PASS=0
FAIL=0
ok()  { PASS=$((PASS + 1)); echo "  ✓ $1"; }
bad() { FAIL=$((FAIL + 1)); echo "  ✗ $1"; }

make_sandbox() {
    T="$(mktemp -d)"
    mkdir -p "$T/repo/scripts" "$T/repo/engine"
    cp "$TARGET" "$T/repo/scripts/post-market-audit-wrapper.sh"

    cat > "$T/repo/scripts/run_full_post_market_audit.sh" <<'EOF'
#!/usr/bin/env bash
if [[ "${STUB_REMOVE_ARTIFACT:-0}" == "1" ]]; then
    repo_dir="$(cd "$(dirname "$0")/.." && pwd)"
    rm -f "$repo_dir/logs/post-market-audit/$1.log"
fi
printf '%s\n' "${STUB_ARTIFACT:-}"
exit "${STUB_AUDIT_RC:-0}"
EOF
    chmod +x "$T/repo/scripts/run_full_post_market_audit.sh"

cat > "$T/repo/scripts/log_audit_run.sh" <<'EOF'
#!/usr/bin/env bash
exit "${STUB_LOG_RC:-0}"
EOF
    chmod +x "$T/repo/scripts/log_audit_run.sh"
}

cleanup() { rm -rf "$T"; }

phantom_prose() {
    local i
    for ((i = 1; i <= 25; i++)); do
        printf '%s\n' '  379  orb  YM.v.0  2  -445.00  0  F_BUG_PHANTOM_TRADES: 2 live trades with 0 BT'
    done
}

run_wrapper() {
    bash "$T/repo/scripts/post-market-audit-wrapper.sh" 2026-07-24
}

# W1: authoritative token overrides the 25 retained F_BUG explanations plus two legacy headers.
make_sandbox
artifact="$(phantom_prose; printf '%s\n' 'EXECUTION-LOGIC BUGS (CATEGORY F) — REQUIRES FIX' 'AUDIT_CAT_F_COUNT=6')"
out="$(STUB_ARTIFACT="$artifact" run_wrapper 2>&1)"; rc=$?
[[ "$rc" == "0" && "$out" == *"AUDIT_VERDICT: result=FINDINGS cat_f=6"* && "$out" != *"cat_f=28"* ]] \
  && ok "W1 authoritative token wins over inflated prose" \
  || bad "W1 expected authoritative cat_f=6 FINDINGS, got rc=$rc out=[$out]"
cleanup

# W2: a fully degraded session is PASS even when its retained prose says F_BUG.
make_sandbox
artifact="$(phantom_prose; printf '%s\n' 'AUDIT_CAT_F_COUNT=0')"
out="$(STUB_ARTIFACT="$artifact" run_wrapper 2>&1)"; rc=$?
[[ "$rc" == "0" && "$out" == *"AUDIT_VERDICT: result=PASS cat_f=0"* ]] \
  && ok "W2 zero-finding degraded session reports PASS" \
  || bad "W2 expected authoritative cat_f=0 PASS, got rc=$rc out=[$out]"
cleanup

# W3: real, positive authoritative findings remain visible.
make_sandbox
out="$(STUB_ARTIFACT='AUDIT_CAT_F_COUNT=3' run_wrapper 2>&1)"; rc=$?
[[ "$rc" == "0" && "$out" == *"AUDIT_VERDICT: result=FINDINGS cat_f=3"* ]] \
  && ok "W3 real findings still surface" \
  || bad "W3 expected authoritative cat_f=3 FINDINGS, got rc=$rc out=[$out]"
cleanup

# W4: old artifacts use the legacy mechanism, but announce its possible inflation.
make_sandbox
artifact="$(phantom_prose)"
out="$(STUB_ARTIFACT="$artifact" run_wrapper 2>&1)"; rc=$?
if [[ "$out" =~ cat_f=([0-9]+) ]]; then
    legacy_count="${BASH_REMATCH[1]}"
else
    legacy_count=0
fi
[[ "$rc" == "0" && "$out" == *"WARN: artifact carries no AUDIT_CAT_F_COUNT"* && "$legacy_count" -gt 0 && "$out" == *"result=FINDINGS"* ]] \
  && ok "W4 legacy artifact falls back loudly" \
  || bad "W4 expected loud positive legacy fallback, got rc=$rc out=[$out]"
cleanup

# W5: a removed artifact plus a failing audit still takes the existing ERROR/ALARM path.
make_sandbox
rc=0; out="$(STUB_REMOVE_ARTIFACT=1 STUB_AUDIT_RC=7 run_wrapper 2>&1)" || rc=$?
[[ "$rc" == "7" && "$out" == *"ALARM: post-market audit artifact unreadable"* && "$out" == *"AUDIT_VERDICT: result=ERROR cat_f=NA"* ]] \
  && ok "W5 unreadable artifact still ALARMs" \
  || bad "W5 expected ERROR cat_f=NA and non-zero rc, got rc=$rc out=[$out]"
cleanup

# W6: an invalid token cannot bypass the anchored numeric-token parser.
make_sandbox
artifact="$(phantom_prose; printf '%s\n' 'AUDIT_CAT_F_COUNT=abc')"
out="$(STUB_ARTIFACT="$artifact" run_wrapper 2>&1)"; rc=$?
if [[ "$out" =~ cat_f=([0-9]+) ]]; then
    legacy_count="${BASH_REMATCH[1]}"
else
    legacy_count=0
fi
[[ "$rc" == "0" && "$out" == *"WARN: artifact carries no AUDIT_CAT_F_COUNT"* && "$legacy_count" -gt 0 && "$out" == *"result=FINDINGS"* ]] \
  && ok "W6 malformed token falls back loudly" \
  || bad "W6 expected loud malformed-token fallback, got rc=$rc out=[$out]"
cleanup

# W7: #1661 live fallback failure is a PARTIAL audit even with zero Category F.
make_sandbox
artifact=$'AUDIT_CAT_F_COUNT=0\nAUDIT_LIVE_BAR_DEGRADED=true strategies=[1661] reason=attested_live_fallback_unavailable'
out="$(STUB_ARTIFACT="$artifact" run_wrapper 2>&1)"; rc=$?
[[ "$rc" == "0" && "$out" == *"AUDIT_VERDICT: result=PARTIAL cat_f=0"* ]] \
  && ok "W7 unattested live fallback cannot report PASS" \
  || bad "W7 expected PARTIAL for live-bar degradation, got rc=$rc out=[$out]"
cleanup

# W8: generic producer PARTIAL and terminal outcome degradation are independent
# no-PASS contracts, including after a category override hides live-bar degradation.
make_sandbox
artifact=$'AUDIT_CAT_F_COUNT=0\nAUDIT_LIVE_BAR_DEGRADED=true strategies=[1661] reason=daily-parquet-absent-live-unattested\nAUDIT_EXECUTION_OUTCOME_DEGRADED=true strategies=[1661]\nAUDIT_VERDICT=PARTIAL'
out="$(STUB_ARTIFACT="$artifact" run_wrapper 2>&1)"; rc=$?
[[ "$rc" == "0" && "$out" == *"AUDIT_VERDICT: result=PARTIAL cat_f=0"* ]] \
  && ok "W8 combined live-bar and Unknown/Discarded markers cannot report PASS" \
  || bad "W8 expected PARTIAL for combined producer degradation, got rc=$rc out=[$out]"
cleanup

# W9: a verdict file alone is not a terminal consumer receipt. If the JSONL
# append fails, leave the state non-terminal so ExecStopPost can repair it.
make_sandbox
mkdir -p "$T/repo/engine/state"
printf 'audit_date=2026-07-24\nstarted_at=2026-07-24T21:05:00Z\nterminal=0\n' \
  > "$T/repo/engine/state/post-market-audit-service.state"
rc=0
out="$(STUB_ARTIFACT='AUDIT_CAT_F_COUNT=0' STUB_LOG_RC=9 \
  RALPH_POST_MARKET_AUDIT_STARTED_AT=2026-07-24T21:05:00Z run_wrapper 2>&1)" || rc=$?
[[ "$rc" == "1" && "$out" == *"JSONL append FAILED"* ]] \
  && grep -qxF 'terminal=0' "$T/repo/engine/state/post-market-audit-service.state" \
  && ok "W9 JSONL failure never marks the producer terminal" \
  || bad "W9 JSONL failure was mistaken for a terminal receipt: rc=$rc out=[$out]"
cleanup

# W10: after a durable JSONL append, the atomic state marker carries the exact
# invocation timestamp used by ExecStopPost deduplication.
make_sandbox
out="$(STUB_ARTIFACT='AUDIT_CAT_F_COUNT=0' \
  RALPH_POST_MARKET_AUDIT_STARTED_AT=2026-07-24T21:05:00Z run_wrapper 2>&1)"; rc=$?
[[ "$rc" == "0" ]] \
  && grep -qxF 'started_at=2026-07-24T21:05:00Z' "$T/repo/engine/state/post-market-audit-service.state" \
  && grep -qxF 'terminal=1' "$T/repo/engine/state/post-market-audit-service.state" \
  && ok "W10 durable JSONL append advances the atomic terminal marker" \
  || bad "W10 terminal marker missing after durable receipt: rc=$rc out=[$out]"
cleanup

echo "=================================================================="
echo "post_market_audit_wrapper_cat_f_stub: PASS=$PASS FAIL=$FAIL"
[[ "$FAIL" == "0" ]] || exit 1
