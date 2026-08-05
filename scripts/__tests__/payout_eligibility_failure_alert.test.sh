#!/usr/bin/env bash
# Issue #1224 — the payout-eligibility producer's failure observer must be
# installed at the systemd level and deliver a CRITICAL alert when the job fails.
# A failed send became a job error in #1298, but without this observer every
# producer failure was a silent failed unit. The zero-account guard also relies
# on this delivery path.
#
# Hermetic: checked-out files plus a stub harness. Never contacts a database,
# remote host, systemd, or Telegram.

set -uo pipefail

# Hermetic: keep the Buzz alert sink inert so running tests never publishes
# to the live #ralph-alerts channel. /dev/null is not a regular file, so the
# sink's config check fails and it exits 0 without touching the relay.
export RALPH_BUZZ_ALERT_ENV=/dev/null
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SYSTEMD_DIR="$REPO_ROOT/scripts/systemd"
SERVICE="$SYSTEMD_DIR/ralph-payout-eligibility.service"
TIMER="$SYSTEMD_DIR/ralph-payout-eligibility.timer"
MANIFEST="$SYSTEMD_DIR/UNITS_MANIFEST.tsv"
OBSERVER="$REPO_ROOT/scripts/notify-unit-failure.sh"
JOB="$REPO_ROOT/engine/src/jobs/payout_eligibility.py"

FAIL_COUNT=0
PASS_COUNT=0
ok()  { echo "  ✓ $*"; PASS_COUNT=$((PASS_COUNT + 1)); }
bad() { echo "✗ FAIL: $*" >&2; FAIL_COUNT=$((FAIL_COUNT + 1)); }

# ---------------------------------------------------------------------------
# Deployment placement and account-independent unit paths (#1374).
# ---------------------------------------------------------------------------
echo "== deployment placement and unit paths =="

if [[ -f "$SERVICE" && -f "$TIMER" ]]; then
    ok "payout-eligibility units live in scripts/systemd/, where autodeploy installs them"
else
    bad "payout-eligibility units are absent from scripts/systemd/ → autodeploy cannot install the observer"
fi

if [[ ! -e "$REPO_ROOT/scripts/ralph-payout-eligibility.service" && ! -e "$REPO_ROOT/scripts/ralph-payout-eligibility.timer" ]]; then
    ok "no stale top-level payout-eligibility unit copies remain"
else
    bad "a stale top-level payout-eligibility unit copy reappeared → an undeployed copy could be edited while production stays silent"
fi

if [[ -f "$MANIFEST" ]] && grep -q $'^ralph-payout-eligibility.timer\t' "$MANIFEST"; then
    ok "payout-eligibility timer remains declared in UNITS_MANIFEST.tsv"
else
    bad "payout-eligibility timer is absent from UNITS_MANIFEST.tsv → #1374 deployment ownership regressed"
fi

for unit_file in "$SERVICE" "$TIMER"; do
    [[ -f "$unit_file" ]] || continue
    # Directive lines only; comments may name a historical path while warning
    # against it. This filter intentionally mirrors the sunday-backfill guard.
    if offending="$(grep -n -E '/home/(administrator|ubuntu)' "$unit_file" | grep -vE '^[0-9]+:[[:space:]]*#')"; then
        bad "$(basename "$unit_file") hardcodes a home path at $offending → use %h so the unit follows the deploy account"
    else
        ok "$(basename "$unit_file") uses %h rather than a hardcoded home path"
    fi
done

# ---------------------------------------------------------------------------
# The hook must be on the unit: an in-process error path cannot observe every
# systemd failure, and OnFailure= would require an undeployable companion unit.
# ---------------------------------------------------------------------------
echo "== systemd-level observer wiring =="

SERVICE_SECTION=""
if [[ -f "$SERVICE" ]]; then
    SERVICE_SECTION="$(awk '/^\[Service\]$/{inside=1; next} /^\[/{inside=0} inside {print}' "$SERVICE")"
    if grep -qE '^ExecStopPost=.*/notify-unit-failure\.sh[[:space:]]+ralph-payout-eligibility\.service$' <<<"$SERVICE_SECTION"; then
        ok "[Service] contains ExecStopPost= for ralph-payout-eligibility.service"
    else
        bad "[Service] lacks the notify-unit-failure ExecStopPost → a failed payout run is silent"
    fi
    if grep -qE '^[[:space:]]*OnFailure=' "$SERVICE"; then
        bad "unit uses OnFailure= → its companion unit cannot be registered by autodeploy and future units deploys report units_failed=1"
    else
        ok "unit uses ExecStopPost= rather than OnFailure="
    fi
else
    bad "service unit is missing, so systemd-level observer wiring cannot exist"
fi

if [[ -f "$JOB" ]] && ! grep -qE '\|\|[[:space:]]*notify' "$JOB"; then
    ok "payout Python job has no in-script || notify observer; delivery is systemd-level"
else
    bad "payout Python job contains an in-script || notify observer → it cannot cover all systemd failure modes"
fi

# ---------------------------------------------------------------------------
# Stub the real observer: no service manager, journal, network, or credentials.
# ---------------------------------------------------------------------------
echo "== observer behavior via hermetic stubs =="

TEST_TMP="$(mktemp -d)"
trap 'rm -rf "$TEST_TMP"' EXIT
NOTIFY_STUB="$TEST_TMP/notify.sh"
JOURNAL_STUB="$TEST_TMP/journalctl"
ENV_FILE="$TEST_TMP/payout.env"
ARGV_LOG="$TEST_TMP/notify-argv.log"

cat > "$NOTIFY_STUB" <<EOF
#!/bin/bash
{ printf 'NOTIFY_CALL'; for arg in "\$@"; do printf ' <<%s>>' "\$arg"; done; printf '\n'; } >> "$ARGV_LOG"
exit 0
EOF

cat > "$JOURNAL_STUB" <<'EOF'
#!/bin/bash
echo "ralph-payout-eligibility.service: Main process exited, code=exited, status=1/FAILURE"
exit 0
EOF

cat > "$ENV_FILE" <<'EOF'
TELEGRAM_BOT_TOKEN=dummy-token
TELEGRAM_CHAT_ID=dummy-chat
EOF

run_observer() {
    : > "$ARGV_LOG"
    OBSERVER_EXIT=0
    (
        export RALPH_NOTIFY_SH="$NOTIFY_STUB"
        export RALPH_UNIT_FAILURE_JOURNAL="$JOURNAL_STUB"
        export RALPH_UNIT_FAILURE_ENV_FILE="$ENV_FILE"
        export SERVICE_RESULT="$1"
        export EXIT_CODE="$2"
        export EXIT_STATUS="$3"
        bash "$OBSERVER" ralph-payout-eligibility.service
    ) > "$TEST_TMP/observer.out" 2> "$TEST_TMP/observer.err" || OBSERVER_EXIT=$?
}

if [[ -f "$OBSERVER" ]]; then
    run_observer exit-code exited 1
    if [[ "$OBSERVER_EXIT" -eq 0 ]]; then
        ok "failed-run observer exits 0, so ExecStopPost cannot become the unit failure"
    else
        bad "failed-run observer exited $OBSERVER_EXIT → ExecStopPost can incorrectly fail the unit"
    fi
    if grep -q 'NOTIFY_CALL' "$ARGV_LOG"; then
        ok "SERVICE_RESULT=exit-code / exited / 1 invokes notify.sh"
    else
        bad "failed payout run invoked no notify.sh → #1298's failed job remains silent"
    fi
    if grep -q '<<--severity>> <<CRITICAL>>' "$ARGV_LOG"; then
        ok "failed-run alert is CRITICAL, not an undrained INFO/DIGEST batch"
    else
        bad "failed-run alert is not CRITICAL → INFO/DIGEST are batched without a drain and never reach a phone"
    fi
    if grep -q '<<--subject>> <<ralph-payout-eligibility.service>>' "$ARGV_LOG"; then
        ok "failed-run alert names ralph-payout-eligibility.service as its subject"
    else
        bad "failed-run alert lacks the payout service subject → operators cannot attribute the failure"
    fi

    run_observer success exited 0
    if [[ "$OBSERVER_EXIT" -eq 0 ]]; then
        ok "successful-run observer exits 0"
    else
        bad "successful-run observer exited $OBSERVER_EXIT"
    fi
    if grep -q 'NOTIFY_CALL' "$ARGV_LOG"; then
        bad "successful payout run invoked notify.sh → steady state would create alert fatigue"
    else
        ok "SERVICE_RESULT=success stays quiet"
    fi
else
    bad "notify-unit-failure.sh is missing, so the configured ExecStopPost target cannot deliver"
fi

# ---------------------------------------------------------------------------
echo ""
if [[ "$FAIL_COUNT" -eq 0 ]]; then
    echo "PASS ($PASS_COUNT assertions)"
    exit 0
fi
echo "FAIL ($FAIL_COUNT failed, $PASS_COUNT passed)"
exit 1
