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
    printf 'PROBE|v1\nCS_SHA|%s\nCS_MTIME|%s\nDLL_MTIME|%s\nAUTH_CONFIG|True\nAUTH_CONFIG_STATE|usable\nAUTH_USER_SID|S-1-5-21\n' "$sha" "$cs_mtime" "$dll_mtime"
    for n in "$version" "$marker" HEARTBEAT_POSTED RALPH_NT_WEBHOOK_TOKEN; do
      status=True
      [[ "$present" == False || "$present" == "$n" ]] && status=False
      printf 'DLLSTR|%s|%s\n' "$n" "$status"
    done
    printf 'NTPROC|42|%s|S-1-5-21\nAUTH_RUNTIME|42|True\nPROBE_END\n' "$proc_start"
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
  elif [[ "$expected" -eq 1 ]]; then
    grep -q '"verdict":"drift"' <<<"$out" || { echo "FAIL: $name missing drift verdict" >&2; exit 1; }
  fi
  echo "PASS: $name"
}

set -e
probe 100 200 300 True; run_case healthy_receipt 0
probe 100 200 300 "$marker"; run_case missing_heartbeat_tick_marker 1
probe 100 200 300 HEARTBEAT_POSTED; run_case missing_posted_marker 1
probe 100 200 300 RALPH_NT_WEBHOOK_TOKEN; run_case missing_auth_marker 1
probe 100 200 300 False
sed -i "s/^DLLSTR|$version|False$/DLLSTR|$version|True/" "$tmp/probe"
run_case version_alone_is_insufficient 1
probe 300 200 400 True; run_case copy_newer_than_dll 1
probe 100 200 150 True; run_case compile_not_restarted 1
sed -i 's/^AUTH_CONFIG|True$/AUTH_CONFIG|False/; s/^AUTH_CONFIG_STATE|usable$/AUTH_CONFIG_STATE|missing/' "$tmp/probe"
run_case missing_credential 1
probe 100 200 300 True
sed -i 's/^AUTH_RUNTIME|42|True$/AUTH_RUNTIME|42|False/' "$tmp/probe"
run_case runtime_receipt_false 1
probe 100 200 300 True
sed -i '/^AUTH_RUNTIME|42|/d' "$tmp/probe"
run_case missing_runtime_probe_field 2
probe 100 200 300 True
sed -i 's/^AUTH_RUNTIME|42|True$/AUTH_RUNTIME|42|MAYBE/' "$tmp/probe"
run_case malformed_runtime_probe_field 2
probe 100 200 300 True
sed -i 's/^NTPROC|42|300|S-1-5-21$/NTPROC|42|300|S-1-5-99/' "$tmp/probe"
run_case different_windows_user 1
probe 100 200 300 True
sed -i '/^AUTH_CONFIG|/d' "$tmp/probe"
run_case missing_auth_probe_field 2
probe 100 200 300 True
sed -i 's/^AUTH_CONFIG|True$/AUTH_CONFIG|False/; s/^AUTH_CONFIG_STATE|usable$/AUTH_CONFIG_STATE|access_error/' "$tmp/probe"
run_case inaccessible_configuration 2
probe 100 200 300 True
sed -i 's/^DLL_MTIME|200$/DLL_MTIME|MISSING/' "$tmp/probe"
run_case missing_dll 1
probe 100 200 300 True
canary="$tmp/injection-canary"
python3 - "$tmp/probe" "$canary" <<'PY'
from pathlib import Path
import sys
p = Path(sys.argv[1])
p.write_text(p.read_text().replace("CS_MTIME|100\n", "CS_MTIME|PATH[$(touch " + sys.argv[2] + ")]\n"))
PY
run_case invalid_cs_mtime 2
[[ ! -e "$canary" ]] || { echo "FAIL: CS_MTIME injection executed" >&2; exit 1; }

set +e
"$CHECK" --addon invalid --from-probe "$tmp/probe" >/dev/null 2>&1
rc=$?
set -e
[[ "$rc" -eq 2 ]] || { echo "FAIL: invalid selector (expected exit 2, got $rc)" >&2; exit 1; }
echo "PASS: invalid selector"
echo "ALL PASSED — heartbeat addon regression green"
