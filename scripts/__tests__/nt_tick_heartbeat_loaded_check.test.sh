#!/usr/bin/env bash
# Offline regression harness for the --addon tick-heartbeat lifecycle checks.
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
CHECK="$ROOT/scripts/nt_addon_loaded_check.sh"
SOURCE="$ROOT/services/nt-webhook/RalphTickHeartbeatExporter.cs"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

sha="$(sha256sum "$SOURCE" | awk '{print $1}')"
version="$(sed -n 's/.*ADDON_VERSION[[:space:]]*=[[:space:]]*"\([^"]*\)".*/\1/p' "$SOURCE" | head -1)"
marker='HEARTBEAT_TICK_SKIPPED reason=batch_in_flight counters_preserved=true'

probe() {
  local cs_mtime="$1" dll_mtime="$2" proc_start="$3" present="$4"
  {
    printf 'PROBE|v1\nCS_SHA|%s\nCS_MTIME|%s\nDLL_MTIME|%s\n' "$sha" "$cs_mtime" "$dll_mtime"
    for n in "$version" "$marker" HEARTBEAT_POSTED RALPH_NT_WEBHOOK_TOKEN; do
      printf 'DLLSTR|%s|%s\n' "$n" "$present"
    done
    printf 'NTPROC|42|%s\nPROBE_END\n' "$proc_start"
  } > "$tmp/probe"
}

run_case() {
  local name="$1" expected="$2"; shift 2
  local out rc
  set +e
  out="$("$CHECK" --addon tick-heartbeat --from-probe "$tmp/probe" --json 2>&1)"
  rc=$?
  set -e
  [[ "$rc" -eq "$expected" ]] || { echo "FAIL: $name (expected exit $expected, got $rc)" >&2; exit 1; }
  if [[ "$expected" -eq 0 ]]; then
    grep -q '"verdict":"loaded"' <<<"$out" || { echo "FAIL: $name missing loaded verdict" >&2; exit 1; }
  else
    grep -q '"verdict":"drift"' <<<"$out" || { echo "FAIL: $name missing drift verdict" >&2; exit 1; }
  fi
  echo "PASS: $name"
}

set -e
probe 100 200 300 True; run_case healthy_receipt 0
probe 100 200 300 False; run_case missing_markers 1
probe 300 200 400 True; run_case copy_newer_than_dll 1
probe 100 200 150 True; run_case compile_not_restarted 1

set +e
"$CHECK" --addon invalid --from-probe "$tmp/probe" >/dev/null 2>&1
rc=$?
set -e
[[ "$rc" -eq 2 ]] || { echo "FAIL: invalid selector (expected exit 2, got $rc)" >&2; exit 1; }
echo "PASS: invalid selector"
echo "ALL PASSED — heartbeat addon regression green"
