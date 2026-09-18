#!/usr/bin/env bash
# Runtime harness for the dedicated ralph-live post-market audit producer (#821).
# The discovery nightly-batch no longer owns this default path; test its failure,
# notification, stale-verdict, and systemd timeout contracts at the real owner.

set -uo pipefail

# Hermetic: keep the Buzz alert sink inert so running tests never publishes
# to the live #ralph-alerts channel. /dev/null is not a regular file, so the
# sink's config check fails and it exits 0 without touching the relay.
export RALPH_BUZZ_ALERT_ENV=/dev/null
TEST_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "$TEST_DIR/../.." && pwd)"
TARGET="$REPO_DIR/scripts/post-market-audit-standalone.sh"
SERVICE_UNIT="$REPO_DIR/scripts/systemd/ralph-post-market-audit.service"
TIMER_UNIT="$REPO_DIR/scripts/systemd/ralph-post-market-audit.timer"
RESULT_HELPER="$REPO_DIR/scripts/post-market-audit-service-result.sh"

PASS=0
FAIL=0
ok()  { PASS=$((PASS + 1)); echo "  ✓ $1"; }
bad() { FAIL=$((FAIL + 1)); echo "  ✗ $1"; }

make_sandbox() {
    T="$(mktemp -d)"
    mkdir -p "$T/repo/scripts" "$T/repo/engine" "$T/bin"
    cp "$TARGET" "$T/repo/scripts/post-market-audit-standalone.sh"
    cp "$REPO_DIR/scripts/notify.sh" "$REPO_DIR/scripts/notify.endpoint" "$T/repo/scripts/"
    chmod +x "$T/repo/scripts/notify.sh"

    cat > "$T/repo/scripts/post-market-audit-wrapper.sh" <<'EOF'
#!/usr/bin/env bash
date_arg="${1:-}"
[[ "${STUB_EMIT_VERDICT:-1}" == "1" ]] \
  && printf 'AUDIT_VERDICT: result=%s cat_f=%s date=%s artifact=/tmp/audit.log\n' \
       "${STUB_RESULT:-PASS}" "${STUB_CAT_F:-0}" "$date_arg"
exit "${STUB_AUDIT_RC:-0}"
EOF
    chmod +x "$T/repo/scripts/post-market-audit-wrapper.sh"

    cat > "$T/bin/curl" <<EOF
#!/usr/bin/env bash
printf '%s\n' "\$*" >> "$T/curl.log"
printf '%s' "\${STUB_HTTP_CODE:-200}"
exit "\${STUB_CURL_RC:-0}"
EOF
    chmod +x "$T/bin/curl"
}

cleanup() { rm -rf "$T"; }

run_standalone() {
    PATH="$T/bin:$PATH" TELEGRAM_BOT_TOKEN="token" TELEGRAM_CHAT_ID="chat" \
      bash "$T/repo/scripts/post-market-audit-standalone.sh" 2026-07-14
}

# S1: clean audit emits its verdict and sends exactly one baseline notification.
make_sandbox
out="$(run_standalone 2>&1)"; rc=$?
[[ "$rc" == "0" && "$out" == *"AUDIT_VERDICT: result=PASS"* ]] \
  && ok "S1 clean audit preserves verdict and exits 0" \
  || bad "S1 expected clean verdict/exit 0, got rc=$rc out=[$out]"
[[ "$(grep -c '^' "$T/curl.log" 2>/dev/null || true)" == "1" ]] \
  && grep -q 'AUDIT_VERDICT: result=PASS' "$T/curl.log" \
  && ok "S1 sends one baseline Telegram" \
  || bad "S1 baseline Telegram missing or duplicated"
cleanup

# S2: audit failure is a real standalone service failure, not nightly best-effort.
make_sandbox
rc=0; out="$(STUB_AUDIT_RC=7 STUB_EMIT_VERDICT=0 run_standalone 2>&1)" || rc=$?
[[ "$rc" == "7" ]] && ok "S2 preserves underlying audit rc=7" || bad "S2 expected rc=7, got $rc"
[[ "$out" == *"produced no AUDIT_VERDICT"* && ! -s "$T/curl.log" ]] \
  && ok "S2 missing verdict is loud and not notified as a baseline" \
  || bad "S2 missing-verdict warning/notification contract failed: [$out]"
cleanup

# S3: notification transport failure never replaces the audit's own result.
make_sandbox
rc=0; out="$(STUB_CURL_RC=28 run_standalone 2>&1)" || rc=$?
[[ "$rc" == "0" && "$out" == *"Telegram transport failed (rc=28)"* ]] \
  && ok "S3 Telegram transport failure warns but clean audit stays exit 0" \
  || bad "S3 transport failure changed audit result: rc=$rc out=[$out]"
cleanup

# S4: stdout-less wrapper may use today's durable verdict fallback.
make_sandbox
printf 'AUDIT_VERDICT: result=FINDINGS cat_f=1 date=2026-07-14 artifact=/tmp/fallback.log\n' \
  > "$T/repo/engine/post_market_audit_verdict.txt"
out="$(STUB_EMIT_VERDICT=0 run_standalone 2>&1)"; rc=$?
[[ "$rc" == "0" && "$(grep -c '^' "$T/curl.log" 2>/dev/null || true)" == "1" ]] \
  && grep -q 'result=FINDINGS' "$T/curl.log" \
  && ok "S4 current-date durable verdict is a valid fallback" \
  || bad "S4 current-date verdict fallback failed: rc=$rc out=[$out]"
cleanup

# S5: a stale durable verdict can never be relayed as today's baseline.
make_sandbox
printf 'AUDIT_VERDICT: result=PASS cat_f=0 date=2026-07-13 artifact=/tmp/stale.log\n' \
  > "$T/repo/engine/post_market_audit_verdict.txt"
out="$(STUB_EMIT_VERDICT=0 run_standalone 2>&1)"; rc=$?
[[ "$rc" == "0" && "$out" == *"verdict file is stale"* && ! -s "$T/curl.log" ]] \
  && ok "S5 stale verdict is rejected and not notified" \
  || bad "S5 stale verdict contract failed: rc=$rc out=[$out]"
cleanup

# S6: ownership/wedge guards live on the dedicated ralph-live systemd units.
grep -q '^ExecStart=/bin/bash %h/live/ralph-trades-v3/scripts/post-market-audit-standalone.sh$' "$SERVICE_UNIT" \
  && grep -q '^ExecStopPost=/bin/bash %h/live/ralph-trades-v3/scripts/post-market-audit-service-result.sh$' "$SERVICE_UNIT" \
  && grep -q '^TimeoutStartSec=2700$' "$SERVICE_UNIT" \
  && grep -q '^MemoryHigh=6G$' "$SERVICE_UNIT" \
  && grep -q '^MemoryMax=8G$' "$SERVICE_UNIT" \
  && grep -q '^CPUWeight=10$' "$SERVICE_UNIT" \
  && grep -q '^CPUQuota=200%$' "$SERVICE_UNIT" \
  && grep -qxF 'OnCalendar=Mon..Fri *-*-* 15:05:00 America/Denver' "$TIMER_UNIT" \
  && ! grep -qxF 'OnCalendar=Mon..Fri *-*-* 14:25:00 America/Denver' "$TIMER_UNIT" \
  && grep -qxF 'Persistent=true' "$TIMER_UNIT" \
  && ok "S6 service owns standalone runner with 2700s cap and persistent 15:05 MT timer" \
  || bad "S6 dedicated service/timer ownership contract changed"

# S7: the systemd post-stop path writes an explicit timeout receipt. This runs
# outside ExecStart, so it still executes after systemd kills the whole audit
# cgroup at TimeoutStartSec.
make_sandbox
cp "$RESULT_HELPER" "$T/repo/scripts/post-market-audit-service-result.sh"
cat > "$T/repo/scripts/log_audit_run.sh" <<EOF
#!/usr/bin/env bash
printf '%s\n' "\$*" >> "$T/receipts.log"
EOF
chmod +x "$T/repo/scripts/log_audit_run.sh"
SERVICE_RESULT=timeout EXIT_CODE=killed EXIT_STATUS=15 \
  RALPH_POST_MARKET_AUDIT_DATE=2026-07-14 \
  RALPH_POST_MARKET_AUDIT_STARTED_AT=2026-07-14T21:05:00Z \
  bash "$T/repo/scripts/post-market-audit-service-result.sh" \
  >"$T/helper.out" 2>&1
rc=$?
[[ "$rc" == "0" ]] \
  && grep -q 'AUDIT_VERDICT: result=ERROR cat_f=NA date=2026-07-14 service_result=timeout' "$T/repo/engine/post_market_audit_verdict.txt" \
  && grep -q 'post_market nightly-batch error' "$T/receipts.log" \
  && ok "S7 systemd timeout persists explicit error verdict and receipt" \
  || bad "S7 systemd timeout receipt contract failed: rc=$rc out=[$(cat "$T/helper.out")]"
cleanup

# S8: successful service completion must not duplicate the wrapper's terminal
# nightly-batch row.
make_sandbox
cp "$RESULT_HELPER" "$T/repo/scripts/post-market-audit-service-result.sh"
cat > "$T/repo/scripts/log_audit_run.sh" <<EOF
#!/usr/bin/env bash
printf '%s\n' "\$*" >> "$T/receipts.log"
EOF
chmod +x "$T/repo/scripts/log_audit_run.sh"
SERVICE_RESULT=success bash "$T/repo/scripts/post-market-audit-service-result.sh"
[[ ! -e "$T/receipts.log" && ! -e "$T/repo/engine/post_market_audit_verdict.txt" ]] \
  && ok "S8 successful ExecStopPost is a no-op" \
  || bad "S8 successful ExecStopPost duplicated terminal output"
cleanup

# S9: a normal wrapper error has already written its terminal row; ExecStopPost
# must not append a second error receipt for the same invocation.
make_sandbox
cp "$RESULT_HELPER" "$T/repo/scripts/post-market-audit-service-result.sh"
printf 'AUDIT_VERDICT: result=ERROR cat_f=NA date=2026-07-14 rc=7\n' \
  > "$T/repo/engine/post_market_audit_verdict.txt"
mkdir -p "$T/repo/engine/state"
printf 'audit_date=2026-07-14\nstarted_at=2026-07-14T21:05:00Z\nterminal=1\n' \
  > "$T/repo/engine/state/post-market-audit-service.state"
mkdir -p "$T/repo/logs"
printf '%s\n' \
  '{"started_at":"2026-07-14T21:05:00Z","completed_at":"2026-07-14T21:06:00Z","check_type":"post_market","source":"nightly-batch","result":"error"}' \
  > "$T/repo/logs/audit-runs.jsonl"
cat > "$T/repo/scripts/log_audit_run.sh" <<EOF
#!/usr/bin/env bash
printf '%s\n' "\$*" >> "$T/receipts.log"
EOF
chmod +x "$T/repo/scripts/log_audit_run.sh"
SERVICE_RESULT=exit-code EXIT_CODE=exited EXIT_STATUS=7 \
  RALPH_POST_MARKET_AUDIT_DATE=2026-07-14 \
  RALPH_POST_MARKET_AUDIT_STARTED_AT=2026-07-14T21:05:00Z \
  bash "$T/repo/scripts/post-market-audit-service-result.sh"
[[ ! -e "$T/receipts.log" ]] \
  && ok "S9 ExecStopPost does not duplicate wrapper error receipt" \
  || bad "S9 ExecStopPost duplicated wrapper error receipt"
cleanup

echo "=================================================================="
echo "post_market_audit_standalone_stub: PASS=$PASS FAIL=$FAIL"
[[ "$FAIL" == "0" ]] || exit 1
