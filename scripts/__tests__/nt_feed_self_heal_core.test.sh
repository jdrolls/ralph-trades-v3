#!/usr/bin/env bash
# Executable unit tests for the #2115 v2 IBKR feed self-heal decision core.
#
# The core (RalphFeedSelfHeal.HealCore) lives inside the deployed AddOn file so
# the #2072 single-artifact deploy seam is unchanged. This harness extracts the
# block between the FEED_SELF_HEAL_CORE_BEGIN/END markers verbatim, asserts it
# references no NinjaTrader API, compiles it with mono together with
# nt_feed_self_heal_core_tests.cs, and runs the tests.
#
# Compiler: `mcs` on PATH, else the mono:6.12 docker image. With neither, the
# test FAILS (it never silently passes).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
CS="$ROOT/services/nt-webhook/RalphTickHeartbeatExporter.cs"
TESTS="$ROOT/scripts/__tests__/nt_feed_self_heal_core_tests.cs"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

awk '/\/\/ ===== FEED_SELF_HEAL_CORE_BEGIN =====/{on=1} on{print} /\/\/ ===== FEED_SELF_HEAL_CORE_END =====/{on=0}' \
  "$CS" > "$WORK/Core.cs"
[[ -s "$WORK/Core.cs" ]] || { echo "FAIL: core markers not found in $CS"; exit 1; }
grep -q 'FEED_SELF_HEAL_CORE_END' "$WORK/Core.cs" || { echo "FAIL: core end marker missing"; exit 1; }

# The core must stay NT-free so these tests exercise exactly what ships.
if grep -nE 'NinjaTrader\.(Cbi|Data|Core|Code|Gui)|Connection\.|Instrument\b|SessionIterator|File\.|DateTime\.(Now|UtcNow)' "$WORK/Core.cs"; then
  echo "FAIL: core references an NT API, I/O, or the clock"
  exit 1
fi

cp "$TESTS" "$WORK/Tests.cs"
if command -v mcs >/dev/null 2>&1; then
  (cd "$WORK" && mcs -langversion:7 -out:tests.exe Core.cs Tests.cs && mono tests.exe)
elif command -v docker >/dev/null 2>&1; then
  docker run --rm -v "$WORK:/w" -w /w mono:6.12 \
    bash -c 'mcs -langversion:7 -out:tests.exe Core.cs Tests.cs && mono tests.exe'
else
  echo "FAIL: no mcs and no docker — cannot compile the self-heal core tests"
  exit 1
fi
echo "ALL PASSED — feed self-heal core"
