#!/usr/bin/env bash
# issue #1186 — Hermetic regression coverage for health-check.sh's seated
# backtest-coverage floor alert. Sources only the pure seated_coverage_alert
# helper with synthetic missing/total/floor inputs. It does not invoke Telegram,
# PostgreSQL, systemd, or a live host.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SCRIPT="$REPO_ROOT/scripts/health-check.sh"
PASS=0

ok() { echo "  ✓ $*"; PASS=$((PASS + 1)); }
die() { echo "✗ FAIL: $*" >&2; exit 1; }

[[ -f "$SCRIPT" ]] || die "health-check script not found: $SCRIPT"

# health-check.sh returns immediately when sourced, exposing only the pure
# helpers and avoiding every production integration.
# shellcheck disable=SC1090
source "$SCRIPT"

# Full coverage — no seats missing — must be silent.
RESULT="$(seated_coverage_alert 0 318 5)"
[[ -z "$RESULT" ]] || die "0 missing must not alert; got: $RESULT"
ok "full coverage does not alert"

# Exactly at the floor is tolerated (strict > comparison).
RESULT="$(seated_coverage_alert 5 318 5)"
[[ -z "$RESULT" ]] || die "missing==floor must not alert; got: $RESULT"
ok "missing exactly at floor does not alert"

# One over the floor fires.
RESULT="$(seated_coverage_alert 6 318 5)"
[[ "$RESULT" == *"SEATED BACKTEST COVERAGE - 6/318"* ]] || die "missing>floor must alert; got: $RESULT"
ok "one over floor alerts"

# The systemic regression this issue was filed for (150/318 disabled seats).
RESULT="$(seated_coverage_alert 150 318 5)"
[[ "$RESULT" == *"SEATED BACKTEST COVERAGE - 150/318 seated winners missing fresh_trades (floor 5)"* ]] \
    || die "systemic gap must alert with counts; got: $RESULT"
[[ "$RESULT" == *"issue #1186"* ]] || die "alert must cite the issue; got: $RESULT"
ok "systemic 150/318 gap alerts with counts and issue ref"

# A DB hiccup (empty run_query result → non-integer) must be treated as healthy,
# so a transient DB failure cannot spam the alert channel every run.
RESULT="$(seated_coverage_alert "" "" 5)"
[[ -z "$RESULT" ]] || die "empty (non-integer) missing must not alert; got: $RESULT"
ok "empty/non-integer missing count does not alert (DB-hiccup safe)"

# Unknown total still renders (falls back to '?') when a count is missing but the
# missing figure is a valid integer over the floor.
RESULT="$(seated_coverage_alert 42 "" 5)"
[[ "$RESULT" == *"SEATED BACKTEST COVERAGE - 42/?"* ]] || die "missing total must render '?'; got: $RESULT"
ok "missing total renders '?' placeholder"

echo "PASS ($PASS assertions)"
