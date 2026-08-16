#!/usr/bin/env bash
set -euo pipefail
IFS=$'\n\t'

repo=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
relay="$repo/scripts/ninjatrader-console/Install-RalphRustDeskRelay.sh"
windows="$repo/scripts/ninjatrader-console/Install-RalphSharedConsole.ps1"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
stub="$tmp/bin"
mkdir -p "$stub"

cat >"$stub/install" <<'STUB'
#!/usr/bin/env bash
set -euo pipefail
path=${!#}
mkdir -p "$path"
STUB
cat >"$stub/docker" <<'STUB'
#!/usr/bin/env bash
set -euo pipefail
if [[ ${DOCKER_FAIL:-0} == 1 ]]; then exit 42; fi
args=" $* "
compose=''
for ((i=1; i<=$#; i++)); do
  if [[ ${!i} == -f ]]; then j=$((i+1)); compose=${!j}; fi
done
if [[ $args == *' up '* ]]; then
  data=$(sed -n 's#.*- "\(.*\):/root"#\1#p' "$compose" | head -1)
  mkdir -p "$data"; printf 'QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVo=\n' >"$data/id_ed25519.pub"
elif [[ $args == *' ps --status running --services '* ]]; then
  printf 'hbbs\nhbbr\n'
elif [[ $args == *' ps --format json '* ]]; then
  ip=$(sed -n 's/.*- "\([0-9.]*\):21115.*/\1/p' "$compose")
  printf '[{"Publishers":[{"URL":"%s:21115"},{"URL":"%s:21116/tcp"},{"URL":"%s:21116/udp"},{"URL":"%s:21117"}]}]\n' "$ip" "$ip" "$ip" "$ip"
fi
STUB
cat >"$stub/sleep" <<'STUB'
#!/usr/bin/env bash
exit 0
STUB
chmod +x "$stub/install" "$stub/docker" "$stub/sleep"

PATH="$stub:$PATH" bash "$relay" --tailscale-ip 100.92.182.40 --root "$tmp/relay" --owner root --mode direct >"$tmp/direct.out"
grep -q '100.92.182.40:21115:21115/tcp' "$tmp/relay/compose.yaml"
! grep -q 'ALWAYS_USE_RELAY' "$tmp/relay/compose.yaml"
! grep -q 'PRIVATE' "$tmp/direct.out"
grep -q 'RustDesk public key:' "$tmp/direct.out"

PATH="$stub:$PATH" bash "$relay" --tailscale-ip 100.92.182.40 --root "$tmp/relay" --owner root --mode forced-relay >"$tmp/forced.out"
grep -q 'ALWAYS_USE_RELAY: "Y"' "$tmp/relay/compose.yaml"
PATH="$stub:$PATH" bash "$relay" --tailscale-ip 100.92.182.40 --root "$tmp/relay" --owner root --mode direct >/dev/null
! grep -q 'ALWAYS_USE_RELAY' "$tmp/relay/compose.yaml"

if PATH="$stub:$PATH" DOCKER_FAIL=1 bash "$relay" --tailscale-ip 100.92.182.40 --root "$tmp/fail" --owner root >/dev/null 2>&1; then
  echo 'relay installer did not fail loud on docker failure' >&2; exit 1
fi
before=$(find "$tmp" -mindepth 1 -printf '%P\n' | sort)
bash "$relay" --tailscale-ip 100.92.182.40 --root "$tmp/dry" --owner root --mode forced-relay --dry-run >"$tmp/dry.out"
[[ ! -e "$tmp/dry" ]]
grep -q 'ALWAYS_USE_RELAY: "Y"' "$tmp/dry.out"

grep -q -- '-LogonType Interactive -RunLevel Highest' "$windows"
! grep 'New-ScheduledTaskPrincipal' "$windows" | grep -q 'InteractiveToken'
grep -q "principal.LogonType -ne 'InteractiveToken'" "$windows"
grep -q 'if ($DryRun) { exit 0 }' "$windows"
grep -q -- '--silent-install' "$windows"
grep -q "@('--config', \$serverConfigValue)" "$windows"
if command -v powershell.exe >/dev/null 2>&1; then
  powershell.exe -NoProfile -NonInteractive -Command "[void][scriptblock]::Create([IO.File]::ReadAllText('$windows'))"
else
  printf 'PowerShell 5.1 unavailable; deterministic static seams validated.\n'
fi
printf 'shared-console stub harness passed\n'
