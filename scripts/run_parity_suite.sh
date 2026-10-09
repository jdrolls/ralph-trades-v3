#!/usr/bin/env bash
# #1901 part A: run the live-vs-backtest parity suite and FAIL on any skip/xfail.
#
# Local stand-in for CI (CI is intentionally disabled in this repo). A green run
# means every critical parity assertion actually EXECUTED: zero skipped, zero
# xfailed/xpassed, and at least one test collected and passed.
#
# Usage: scripts/run_parity_suite.sh [extra pytest args]
#   PARITY_PY=/path/to/python   interpreter (default: engine/.venv/bin/python)
set -uo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENGINE="$REPO/engine"
PY="${PARITY_PY:-$ENGINE/.venv/bin/python}"
if [[ ! -x "$PY" ]]; then
  echo "run_parity_suite: interpreter not found: $PY (set PARITY_PY)" >&2
  exit 2
fi

LOG="$(mktemp -t parity-suite-XXXXXX.log)"
trap 'rm -f "$LOG"' EXIT

cd "$ENGINE" || exit 2
export PYTHONPYCACHEPREFIX="${PYTHONPYCACHEPREFIX:-/tmp/parity-pycache}"

# Open divergences (#1901): strict repros of reported, not-yet-fixed live-vs-backtest
# differences. They are deselected EXPLICITLY (never skipped/xfailed) and listed by
# name so the exclusion is visible on every run. Fix → remove the marker.
OPEN_IDS="$("$PY" -m pytest tests/parity -q --collect-only -p no:cacheprovider -m divergence_open 2>/dev/null | grep '::' || true)"
OPEN_COUNT=$(grep -c '::' <<<"$OPEN_IDS" || true)
echo "run_parity_suite: ${OPEN_COUNT} open divergence repro(s) deselected (tests/parity/test_divergences_open.py):"
[[ -n "$OPEN_IDS" ]] && sed 's/^/  OPEN DIVERGENCE: /' <<<"$OPEN_IDS"

PYTEST_EXIT=0
"$PY" -m pytest tests/parity -rsxX -p no:cacheprovider -m "not divergence_open" "$@" 2>&1 | tee "$LOG"
PYTEST_EXIT=${PIPESTATUS[0]}

# The final pytest summary line, e.g. "== 12 passed, 1 skipped in 3.2s ==".
SUMMARY="$(grep -E '^=+ .*(passed|failed|error|skipped|xfailed|xpassed|no tests ran).* =+$' "$LOG" | tail -1)"
echo "run_parity_suite: summary: ${SUMMARY:-<none>}"

STATUS=$PYTEST_EXIT
if [[ -z "$SUMMARY" ]] || grep -qE 'no tests ran' <<<"$SUMMARY" || ! grep -qE '[0-9]+ passed' <<<"$SUMMARY"; then
  echo "run_parity_suite: FAIL — zero tests executed" >&2
  STATUS=3
fi
if grep -qE '[0-9]+ (skipped|xfailed|xpassed)' <<<"$SUMMARY"; then
  echo "run_parity_suite: FAIL — skipped/xfailed/xpassed tests mean critical parity assertions did not execute" >&2
  STATUS=3
fi
DESELECTED=$(grep -oE '[0-9]+ deselected' <<<"$SUMMARY" | grep -oE '[0-9]+' || echo 0)
if [[ "${DESELECTED:-0}" -ne "${OPEN_COUNT:-0}" ]]; then
  echo "run_parity_suite: FAIL — ${DESELECTED} deselected but only ${OPEN_COUNT} are declared open divergences (unexpected deselection)" >&2
  STATUS=3
fi
if [[ $STATUS -eq 0 ]]; then
  echo "run_parity_suite: OK"
fi
exit "$STATUS"
