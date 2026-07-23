#!/usr/bin/env bash
# issue #1199 — Hermetic coverage for health-check.sh's completed-weekend-sweep
# population floor. Sources pure helpers only; never invokes PostgreSQL, systemd,
# Telegram, or a live host.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SCRIPT="$REPO_ROOT/scripts/health-check.sh"
PASS=0

ok() { echo "  ✓ $*"; PASS=$((PASS + 1)); }
die() { echo "✗ FAIL: $*" >&2; exit 1; }

[[ -f "$SCRIPT" ]] || die "health-check script not found: $SCRIPT"

# health-check.sh returns immediately when sourced, exposing pure helpers and
# avoiding every production integration.
# shellcheck disable=SC1090
source "$SCRIPT"

# Without a completed-sweep marker, stale-looking counts are intentionally silent.
RESULT="$(population_coverage_alert 0 100 90 0)"
[[ -z "$RESULT" ]] || die "absent marker must not alert; got: $RESULT"
ok "absent sweep marker is silent"

# A completed sweep at 100% coverage is healthy.
RESULT="$(population_coverage_alert 100 100 90 1)"
[[ -z "$RESULT" ]] || die "100% coverage must not alert; got: $RESULT"
ok "100% coverage does not alert"

# The floor is inclusive: exactly 90% must remain healthy.
RESULT="$(population_coverage_alert 90 100 90 1)"
[[ -z "$RESULT" ]] || die "exactly 90% coverage must not alert; got: $RESULT"
ok "exactly 90% does not alert"

# One percentage point below the floor must fire with population evidence.
RESULT="$(population_coverage_alert 89 100 90 1)"
[[ "$RESULT" == *"WINNER POPULATION COVERAGE - 89/100 fresh (89.0%)"* ]] \
    || die "below-floor coverage must include counts and percent; got: $RESULT"
[[ "$RESULT" == *"8-day window"* && "$RESULT" == *"issue #1199"* ]] \
    || die "alert must include window and issue reference; got: $RESULT"
ok "below 90% alerts with counts, percent, window, and issue"

# A zero-sized population is invalid rather than an alerting division-by-zero case.
RESULT="$(population_coverage_alert 0 0 90 1)"
[[ -z "$RESULT" ]] || die "zero total must not alert; got: $RESULT"
ok "zero total is silent"

# Invalid values are ignored so a malformed query or configuration cannot spam.
for args in 'fresh 100 90 1' '90 total 90 1' '90 100 floor 1' '90 100 101 1'; do
    # shellcheck disable=SC2086
    RESULT="$(population_coverage_alert $args)"
    [[ -z "$RESULT" ]] || die "malformed input '$args' must not alert; got: $RESULT"
done
ok "malformed inputs are silent"

echo "PASS ($PASS assertions)"
