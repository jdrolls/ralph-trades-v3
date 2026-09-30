#!/usr/bin/env bash
# Verify the live SSH path receives a selector-specific PowerShell probe.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
CHECK="$ROOT/scripts/nt_addon_loaded_check.sh"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

stub="$tmp/ssh"
cat >"$stub" <<'STUB'
#!/usr/bin/env bash
set -euo pipefail
out="${PROBE_CAPTURE:?}"
cmd="${*: -1}"
b64="${cmd##*EncodedCommand }"
printf '%s' "$b64" | base64 -d | iconv -f UTF-16LE -t UTF-8 >"$out"
printf 'PROBE|v1\nCS_SHA|MISSING\nCS_MTIME|MISSING\nDLL_MTIME|MISSING\nAUTH_CONFIG|True\nAUTH_CONFIG_STATE|usable\nAUTH_USER_SID|S-1-5-21\nNTPROC|none\nPROBE_END\n'
STUB
chmod +x "$stub"

run_case() {
  local addon="$1" expected="$2"
  local capture="$tmp/$addon.ps1"
  set +e
  PROBE_CAPTURE="$capture" SSH_BIN="$stub" "$CHECK" --addon "$addon" >/dev/null 2>&1
  local rc=$?
  set -e
  [[ "$rc" -eq 1 ]] || { echo "FAIL: $addon transport exit $rc (want drift=1)" >&2; exit 1; }
  grep -Fq "$expected" "$capture" || { echo "FAIL: $addon path missing" >&2; sed -n '1,12p' "$capture" >&2; exit 1; }
  ! grep -Fq '$REMOTE_CS_NAME' "$capture" || { echo "FAIL: unresolved selector in $addon probe" >&2; exit 1; }
  echo "PASS: $addon probe path"
}

run_case fills RalphFillsExporter.cs
run_case tick-heartbeat RalphTickHeartbeatExporter.cs
echo "ALL PASSED — NT probe generation green"
