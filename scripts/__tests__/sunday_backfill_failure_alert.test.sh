#!/usr/bin/env bash
# Issue #1341 — the Sunday IBKR re-baseline's failure observer must exist, be
# wired at the SYSTEMD level, fire for `status=15/TERM` specifically, and deliver
# through the notify.sh chokepoint at WARNING or above.
#
# Three consecutive runs (2026-07-04/11/18) were SIGTERM'd by a 4h
# TimeoutStartSec and produced zero alerts, collapsing the parquet cache to
# 27-28d on 12 instruments including live-money PL and GC. The timeout is now 0,
# but the missing piece was the OBSERVER — so this file guards the observer, not
# the timeout alone.
#
# Hermetic: checked-out files plus a stub harness. Never contacts a database,
# host, systemd, or Telegram.
#
# AC coverage:
#   AC1  observer delivers via scripts/notify.sh at severity WARNING+ (asserted CRITICAL)
#   AC2  the wiring is systemd-level (ExecStopPost=), never an in-script `|| notify`
#   AC3  TimeoutStartSec stays 0 / >=14h AND the unit is declared in UNITS_MANIFEST.tsv
#   AC5  the observer fires for SERVICE_RESULT=timeout + EXIT_CODE=killed/TERM,
#        i.e. the exact observed signal — not only for a non-zero script exit

set -uo pipefail

# Hermetic: keep the Buzz alert sink inert so running tests never publishes
# to the live #ralph-alerts channel. /dev/null is not a regular file, so the
# sink's config check fails and it exits 0 without touching the relay.
export RALPH_BUZZ_ALERT_ENV=/dev/null
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SYSTEMD_DIR="$REPO_ROOT/scripts/systemd"
SERVICE="$SYSTEMD_DIR/ralph-sunday-ibkr-backfill.service"
TIMER="$SYSTEMD_DIR/ralph-sunday-ibkr-backfill.timer"
MANIFEST="$SYSTEMD_DIR/UNITS_MANIFEST.tsv"
SMOKE_AUDIT="$REPO_ROOT/scripts/smoke-audit-timers.sh"
OBSERVER="$REPO_ROOT/scripts/notify-unit-failure.sh"
WRAPPER="$REPO_ROOT/scripts/sunday-ibkr-backfill.sh"

FAIL_COUNT=0
PASS_COUNT=0
ok()   { echo "  ✓ $*"; PASS_COUNT=$((PASS_COUNT + 1)); }
bad()  { echo "✗ FAIL: $*" >&2; FAIL_COUNT=$((FAIL_COUNT + 1)); }

# ---------------------------------------------------------------------------
# AC3 — deployability + the timeout regression guard.
# ---------------------------------------------------------------------------
echo "== AC3: unit is deployable and the timeout cannot silently regress =="

if [[ -f "$SERVICE" && -f "$TIMER" ]]; then
    ok "sunday-backfill units live in scripts/systemd/ (the only dir autodeploy installs from)"
else
    bad "sunday-backfill units absent from scripts/systemd/ → autodeploy never installs them → the repo unit and the installed unit drift apart, exactly as they had (repo said /home/administrator, box ran /home/ubuntu)"
fi

if [[ ! -e "$REPO_ROOT/scripts/ralph-sunday-ibkr-backfill.service" && ! -e "$REPO_ROOT/scripts/ralph-sunday-ibkr-backfill.timer" ]]; then
    ok "no stale top-level unit copies remain"
else
    bad "a stale scripts/ copy of the unit exists → an editor can fix the undeployed copy and believe the box was fixed"
fi

for unit_file in "$SERVICE" "$TIMER"; do
    [[ -f "$unit_file" ]] || continue
    # Directive lines only — a comment is allowed to NAME the drifted path it is
    # warning about (grep -v '^\s*#' is not enough on its own because systemd
    # comments are full lines, so this is exactly the right filter).
    if offending="$(grep -n -E '/home/(administrator|ubuntu)' "$unit_file" | grep -vE '^[0-9]+:[[:space:]]*#')"; then
        bad "$(basename "$unit_file") hardcodes a home path at $offending → the unit cannot follow the deploy account; use %h"
    else
        ok "$(basename "$unit_file") uses %h, not an absolute home path"
    fi
done

# TimeoutStartSec must be unlimited (0 / infinity) or at least 14h. The Jul 25
# success needed 10h39s; 14h is the issue's stated floor.
TIMEOUT_FLOOR_SECONDS=50400
timeout_seconds_of() {
    # Echo the value in seconds, or "unlimited", or "" when unparseable.
    local raw="$1" total=0 num unit matched=0
    case "$raw" in
        0|infinity) echo "unlimited"; return 0 ;;
    esac
    # Accept systemd's compound forms: "14h", "840min", "50400", "1h 30min".
    while read -r token; do
        [[ -n "$token" ]] || continue
        if [[ "$token" =~ ^([0-9]+)(s|sec|second|seconds|m|min|minute|minutes|h|hr|hour|hours)?$ ]]; then
            num="${BASH_REMATCH[1]}"; unit="${BASH_REMATCH[2]:-s}"
            case "$unit" in
                s|sec|second|seconds)      total=$((total + num)) ;;
                m|min|minute|minutes)      total=$((total + num * 60)) ;;
                h|hr|hour|hours)           total=$((total + num * 3600)) ;;
            esac
            matched=1
        else
            echo ""; return 0
        fi
    done < <(tr ' ' '\n' <<<"$raw")
    [[ "$matched" -eq 1 ]] && echo "$total" || echo ""
}

if [[ -f "$SERVICE" ]]; then
    TIMEOUT_LINES="$(grep -E '^[[:space:]]*TimeoutStartSec=' "$SERVICE" || true)"
    if [[ -z "$TIMEOUT_LINES" ]]; then
        bad "service has no TimeoutStartSec= → systemd's DefaultTimeoutStartSec (90s) applies → a 10h re-baseline is killed before it starts working"
    elif [[ "$(wc -l <<<"$TIMEOUT_LINES" | tr -d ' ')" != "1" ]]; then
        bad "service has multiple TimeoutStartSec= lines → the effective cap is whichever comes last, which is exactly how a 4h cap gets reintroduced unnoticed"
    else
        TIMEOUT_VALUE="$(sed 's/^[[:space:]]*TimeoutStartSec=//' <<<"$TIMEOUT_LINES" | tr -d '\r')"
        TIMEOUT_SECONDS="$(timeout_seconds_of "$TIMEOUT_VALUE")"
        if [[ "$TIMEOUT_SECONDS" == "unlimited" ]]; then
            ok "TimeoutStartSec=$TIMEOUT_VALUE (unlimited) — the 4h cap that killed Jul 4/11/18 cannot recur"
        elif [[ -z "$TIMEOUT_SECONDS" ]]; then
            bad "TimeoutStartSec='$TIMEOUT_VALUE' is unparseable → the effective cap is unknown, which is indistinguishable from a regression"
        elif [[ "$TIMEOUT_SECONDS" -ge "$TIMEOUT_FLOOR_SECONDS" ]]; then
            ok "TimeoutStartSec=$TIMEOUT_VALUE (${TIMEOUT_SECONDS}s) clears the 14h floor"
        else
            bad "TimeoutStartSec=$TIMEOUT_VALUE (${TIMEOUT_SECONDS}s) is below the 14h floor → the Jul 25 run needed 10h39s, so this reintroduces the silent-kill regression"
        fi
    fi
fi

# Manifest declaration — the repo-side assertion the AC asks for.
if [[ -f "$MANIFEST" ]]; then
    MANIFEST_ROWS=0
    MANIFEST_BOX=""
    while IFS=$'\t' read -r unit box reason || [[ -n "${unit:-}" ]]; do
        [[ -z "${unit//[[:space:]]/}" || "$unit" == \#* ]] && continue
        [[ "$unit" == "ralph-sunday-ibkr-backfill.timer" ]] || continue
        MANIFEST_ROWS=$((MANIFEST_ROWS + 1))
        MANIFEST_BOX="$box"
        [[ -n "${reason//[[:space:]]/}" ]] || bad "manifest row for the sunday timer has an empty reason column"
    done < "$MANIFEST"
    if [[ "$MANIFEST_ROWS" -eq 1 ]]; then
        ok "sunday timer has exactly one UNITS_MANIFEST.tsv row"
    elif [[ "$MANIFEST_ROWS" -eq 0 ]]; then
        bad "sunday timer is absent from UNITS_MANIFEST.tsv → health-check never asserts it is enabled and autodeploy has no declared owner"
    else
        bad "sunday timer has $MANIFEST_ROWS manifest rows → its deployment target is ambiguous"
    fi
    if [[ "$MANIFEST_BOX" == "live" ]]; then
        ok "manifest declares the sunday timer for ralph-live (the IB Gateway + cache box)"
    else
        bad "manifest box is '${MANIFEST_BOX:-missing}', not 'live' → IB Gateway and the parquet cache are on ralph-live, so any other box cannot run this job"
    fi
else
    bad "UNITS_MANIFEST.tsv missing"
fi

# Ownership must agree with smoke-audit, which is what autodeploy actually reads.
if [[ -x "$SMOKE_AUDIT" || -f "$SMOKE_AUDIT" ]]; then
    if SMOKE_LIVE="$(bash "$SMOKE_AUDIT" live --list-expected 2>/dev/null)"; then
        if grep -q $'^ralph-sunday-ibkr-backfill\t' <<<"$SMOKE_LIVE"; then
            ok "smoke-audit registers the sunday backfill as owned by live ($(grep $'^ralph-sunday-ibkr-backfill\t' <<<"$SMOKE_LIVE" | cut -f2))"
        else
            bad "sunday backfill is not registered for live in smoke-audit-timers.sh → autodeploy installs the unit but never enables it and reports units_failed=1"
        fi
    else
        bad "could not query live smoke-audit ownership"
    fi
    if SMOKE_DISCOVERY="$(bash "$SMOKE_AUDIT" discovery --list-expected 2>/dev/null)"; then
        if grep -q $'^ralph-sunday-ibkr-backfill\t' <<<"$SMOKE_DISCOVERY"; then
            bad "sunday backfill is registered for discovery too → ownership conflict aborts the units deploy"
        else
            ok "smoke-audit does not also claim the sunday backfill for discovery"
        fi
    else
        bad "could not query discovery smoke-audit ownership"
    fi
fi

# ---------------------------------------------------------------------------
# AC2 — the observer is wired at the systemd level, not inside the script.
# ---------------------------------------------------------------------------
echo "== AC2: the failure hook is systemd-level =="

if [[ -f "$SERVICE" ]]; then
    HOOK_LINE="$(grep -E '^[[:space:]]*(ExecStopPost|OnFailure)=' "$SERVICE" || true)"
    if [[ -n "$HOOK_LINE" ]]; then
        ok "unit carries a systemd-level failure hook: $(tr '\n' ' ' <<<"$HOOK_LINE")"
    else
        bad "unit has neither ExecStopPost= nor OnFailure= → a status=15/TERM kill reaches no in-script trap, so the failure is silent exactly as on Jul 4/11/18"
    fi
    if grep -qE '^[[:space:]]*ExecStopPost=.*notify-unit-failure\.sh' "$SERVICE"; then
        ok "ExecStopPost= targets scripts/notify-unit-failure.sh"
    elif grep -qE '^[[:space:]]*OnFailure=' "$SERVICE"; then
        ok "OnFailure= is used instead (also systemd-level)"
    else
        bad "the systemd failure hook does not target the observer script"
    fi
fi

if [[ -f "$OBSERVER" ]]; then
    ok "observer script exists at scripts/notify-unit-failure.sh"
    if [[ -x "$OBSERVER" ]]; then
        ok "observer script is executable"
    else
        bad "observer script is not executable"
    fi
else
    bad "observer script missing → the ExecStopPost target does not exist and systemd logs a failed hook instead of alerting"
fi

# The chokepoint rule: no fresh api.telegram.org curl anywhere in the new surface.
for f in "$OBSERVER" "$WRAPPER"; do
    [[ -f "$f" ]] || continue
    if grep -q 'api\.telegram\.org' "$f"; then
        bad "$(basename "$f") contains a raw api.telegram.org reference → it bypasses the notify.sh chokepoint and the alert_fires audit row (gotchas #104-105)"
    else
        ok "$(basename "$f") has no raw api.telegram.org call"
    fi
done

# ---------------------------------------------------------------------------
# AC1 + AC5 — stub-harness the observer for the OBSERVED signal.
# ---------------------------------------------------------------------------
echo "== AC1/AC5: observer fires for status=15/TERM and delivers WARNING+ via notify.sh =="

TEST_TMP="$(mktemp -d)"
trap 'rm -rf "$TEST_TMP"' EXIT
NOTIFY_STUB="$TEST_TMP/notify.sh"
JOURNAL_STUB="$TEST_TMP/journalctl"
ARGV_LOG="$TEST_TMP/notify-argv.log"

# notify.sh stub — records the full argv (one call per line, NUL-free) so we can
# assert severity and message content without sending anything.
cat > "$NOTIFY_STUB" <<EOF
#!/bin/bash
{ printf 'NOTIFY_CALL'; for a in "\$@"; do printf ' <<%s>>' "\$a"; done; printf '\n'; } >> "$ARGV_LOG"
exit 0
EOF
chmod +x "$NOTIFY_STUB"

cat > "$JOURNAL_STUB" <<'EOF'
#!/bin/bash
echo "ralph-sunday-ibkr-backfill.service: start operation timed out. Terminating."
echo "ralph-sunday-ibkr-backfill.service: Main process exited, code=killed, status=15/TERM"
exit 0
EOF
chmod +x "$JOURNAL_STUB"

run_observer() {
    : > "$ARGV_LOG"
    OBSERVER_OUT="$TEST_TMP/observer.out"
    OBSERVER_ERR="$TEST_TMP/observer.err"
    OBSERVER_EXIT=0
    (
        export RALPH_NOTIFY_SH="$NOTIFY_STUB"
        export RALPH_UNIT_FAILURE_JOURNAL="$JOURNAL_STUB"
        export RALPH_UNIT_FAILURE_ENV_FILE="$TEST_TMP/nonexistent.env"
        export TELEGRAM_BOT_TOKEN=stub-token
        export TELEGRAM_CHAT_ID=stub-chat
        export SERVICE_RESULT="$1"
        export EXIT_CODE="$2"
        export EXIT_STATUS="$3"
        bash "$OBSERVER" ralph-sunday-ibkr-backfill.service
    ) > "$OBSERVER_OUT" 2> "$OBSERVER_ERR" || OBSERVER_EXIT=$?
}

if [[ -f "$OBSERVER" ]]; then
    # 1. THE observed signal: TimeoutStartSec kill.
    run_observer timeout killed TERM
    if grep -q 'NOTIFY_CALL' "$ARGV_LOG"; then
        ok "SERVICE_RESULT=timeout / killed / TERM fired an alert (the Jul 4/11/18 signal)"
    else
        bad "SERVICE_RESULT=timeout / killed / TERM fired NOTHING → the exact observed failure remains silent"
    fi
    if grep -qE 'NOTIFY_CALL.*<<--severity>> <<(WARNING|CRITICAL|EMERGENCY)>>' "$ARGV_LOG"; then
        ok "alert severity is WARNING or above (INFO/DIGEST map to BATCH and are never drained)"
    else
        bad "alert severity is not WARNING+ → INFO/DIGEST map to DeliveryAction.BATCH, there is no batch drain, and the alert never reaches a phone"
    fi
    if grep -q '<<--source>> <<scripts/notify-unit-failure.sh>>' "$ARGV_LOG"; then
        ok "alert carries the observer as --source (audit attribution)"
    else
        bad "alert does not identify its source → the alert_fires row cannot be attributed"
    fi
    if grep -q 'status=15/TERM' "$ARGV_LOG"; then
        ok "alert body renders the operator-greppable 'status=15/TERM'"
    else
        bad "alert body does not render status=15/TERM → the operator cannot match the alert to the journal line"
    fi
    if [[ "$OBSERVER_EXIT" -eq 0 ]]; then
        ok "observer exits 0 (a non-zero ExecStopPost would itself fail the unit)"
    else
        bad "observer exited $OBSERVER_EXIT → ExecStopPost failure would mislabel the unit's cause"
    fi

    # 2. A plain non-zero script exit must ALSO fire (AC5's contrast case).
    run_observer exit-code exited 42
    if grep -q 'NOTIFY_CALL' "$ARGV_LOG"; then
        ok "SERVICE_RESULT=exit-code / exited / 42 also fires"
    else
        bad "a non-zero script exit fires no alert"
    fi

    # 3. Success must stay quiet — an observer that alerts on every stop is noise
    #    that gets muted, which is how the next outage goes unnoticed.
    run_observer success exited 0
    if grep -q 'NOTIFY_CALL' "$ARGV_LOG"; then
        bad "a successful stop fired an alert → guaranteed alert fatigue"
    else
        ok "a successful stop stays quiet"
    fi
    if grep -q 'no alert' "$OBSERVER_OUT"; then
        ok "successful stop still leaves a journal line (observer-ran is distinguishable from observer-absent)"
    else
        bad "successful stop leaves no journal line → 'the observer never ran' and 'the observer chose not to alert' look identical"
    fi

    # 4. Missing credentials must be LOUD on stderr, never a silent return.
    run_observer timeout killed TERM
    (
        export RALPH_NOTIFY_SH="$NOTIFY_STUB"
        export RALPH_UNIT_FAILURE_JOURNAL="$JOURNAL_STUB"
        export RALPH_UNIT_FAILURE_ENV_FILE="$TEST_TMP/nonexistent.env"
        unset TELEGRAM_BOT_TOKEN TELEGRAM_CHAT_ID
        export SERVICE_RESULT=timeout EXIT_CODE=killed EXIT_STATUS=TERM
        bash "$OBSERVER" ralph-sunday-ibkr-backfill.service
    ) > "$TEST_TMP/nocred.out" 2> "$TEST_TMP/nocred.err"
    if grep -qi 'credentials are missing' "$TEST_TMP/nocred.err"; then
        ok "missing credentials produce a loud stderr line (lands in the journal)"
    else
        bad "missing credentials are silent → a credential-less observer is indistinguishable from a healthy quiet one"
    fi
fi

# ---------------------------------------------------------------------------
# AC4 — the coverage floor exists in the wrapper and fails closed.
# ---------------------------------------------------------------------------
echo "== AC4: post-success per-symbol coverage floor =="

if [[ -f "$WRAPPER" ]]; then
    if grep -q 'assert_cache_span_floor' "$WRAPPER"; then
        ok "wrapper defines and calls the coverage gate"
    else
        bad "wrapper has no coverage gate → a partial re-baseline is still reported as success (#1186 AC4 stays open)"
    fi
    if grep -qE 'RALPH_SUNDAY_MIN_SPAN_DAYS:-60' "$WRAPPER"; then
        ok "coverage floor defaults to the 60d hard floor"
    else
        bad "coverage floor default is not 60d → it no longer matches the weekend-refresh preflight's hard floor"
    fi
    # The gate must run BEFORE the COMPLETED alert, otherwise success is
    # announced and then contradicted.
    GATE_LINE="$(grep -n 'assert_cache_span_floor ||' "$WRAPPER" | head -1 | cut -d: -f1)"
    DONE_LINE="$(grep -n 'Sunday IBKR Backfill: COMPLETED' "$WRAPPER" | head -1 | cut -d: -f1)"
    if [[ -n "$GATE_LINE" && -n "$DONE_LINE" && "$GATE_LINE" -lt "$DONE_LINE" ]]; then
        ok "coverage gate is evaluated before the COMPLETED alert"
    else
        bad "coverage gate does not precede the COMPLETED alert (gate line ${GATE_LINE:-?}, COMPLETED line ${DONE_LINE:-?}) → success is announced before it is verified"
    fi
fi

# ---------------------------------------------------------------------------
echo ""
if [[ "$FAIL_COUNT" -eq 0 ]]; then
    echo "PASS ($PASS_COUNT assertions)"
    exit 0
fi
echo "FAIL ($FAIL_COUNT failed, $PASS_COUNT passed)"
exit 1
