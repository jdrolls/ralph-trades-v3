#!/usr/bin/env bash
set -euo pipefail
repo=$(cd "$(dirname "$0")/../.." && pwd); relay="$repo/scripts/ninjatrader-console/Install-RalphRustDeskRelay.sh"; win="$repo/scripts/ninjatrader-console/Install-RalphSharedConsole.ps1"
digest='docker.io/rustdesk/rustdesk-server:1.1.16@sha256:5c5d42feed1c85c54ffebaaf478dc2551e3efbab1b9ea97bc8bed5815f8c1d54'
bash -n "$relay"; work=$(mktemp -d); trap 'rm -rf "$work"' EXIT; mkdir "$work/bin"
cat >"$work/bin/docker" <<'EOF'
#!/bin/sh
[ "${DOCKER_FAIL:-0}" = 1 ] && { echo docker-failure >&2; exit 71; }
printf '%s\n' "$*" >>"$DOCKER_LOG"
case " $* " in
 *' ps --status running --services '*) printf 'hbbs\nhbbr\n' ;;
 *' port '*) printf '%s\n' "${STUB_IP:-100.92.182.40}:21116" ;;
 *) : ;;
esac
EOF
chmod +x "$work/bin/docker"
for command in ssh systemctl poweroff reboot shutdown; do printf '#!/bin/sh\necho UNEXPECTED-%s >&2; exit 99\n' "$command" >"$work/bin/$command"; chmod +x "$work/bin/$command"; done
PATH="$work/bin:$PATH" bash "$relay" --dry-run --image "$digest" --mode direct | grep -q DRY-RUN
if PATH="$work/bin:$PATH" bash "$relay" --dry-run --image bad >/dev/null 2>&1; then exit 1; fi
root="$work/relay"; mkdir -p "$root/data"; printf 'public-key-only\n' >"$root/data/id_ed25519.pub"; docker_log="$work/docker.log"
PATH="$work/bin:$PATH" DOCKER_LOG="$docker_log" STUB_IP=100.92.182.40 bash "$relay" --root "$root" --mode direct >"$work/direct.out"
grep -q 'public-key-only' "$work/direct.out"; grep -Fq '$ROOT/data/id_ed25519.pub' "$relay"
grep -Fx -- "compose -f $root/compose.yaml port --protocol udp hbbs 21116" "$docker_log"
! grep -Eq '(^| )exec( |$)' "$docker_log"
python3 - "$root/compose.yaml" <<'PY'
import sys
lines=open(sys.argv[1]).read().splitlines(); text='\n'.join(lines)
assert lines[0]=='services:' and '  hbbs:' in lines and '  hbbr:' in lines
assert text.count('ports:')==2 and '0.0.0.0' not in text and 'ALWAYS_USE_RELAY' not in text
for port in ('100.92.182.40:21115:21115/tcp','100.92.182.40:21116:21116/tcp','100.92.182.40:21116:21116/udp','100.92.182.40:21117:21117/tcp'): assert port in text
PY
PATH="$work/bin:$PATH" DOCKER_LOG="$docker_log" STUB_IP=100.92.182.40 bash "$relay" --root "$root" --mode forced-relay >/dev/null
grep -q 'ALWAYS_USE_RELAY: "Y"' "$root/compose.yaml"
PATH="$work/bin:$PATH" DOCKER_LOG="$docker_log" STUB_IP=100.92.182.40 bash "$relay" --root "$root" --mode direct >/dev/null
! grep -q ALWAYS_USE_RELAY "$root/compose.yaml"
if PATH="$work/bin:$PATH" DOCKER_FAIL=1 bash "$relay" --root "$work/fail" --mode direct >/dev/null 2>&1; then echo 'docker failure did not abort loud' >&2; exit 1; fi
if command -v pwsh >/dev/null; then
 pwsh -NoProfile -Command "& '$win' -DryRun -ConsoleOperator ([System.Security.Principal.WindowsIdentity]::GetCurrent().Name) -ServerConfig encrypted-test -UnattendedPassword (ConvertTo-SecureString 'test' -AsPlainText -Force)" | grep -q DRY-RUN
 if pwsh -NoProfile -Command "& '$win' -DryRun -ConsoleOperator ([System.Security.Principal.WindowsIdentity]::GetCurrent().Name) -ServerConfig '' -UnattendedPassword (ConvertTo-SecureString 'test' -AsPlainText -Force)" >/dev/null 2>&1; then exit 1; fi
else
 grep -q -- '\[string\]\$ConsoleOperator' "$win"; grep -q Resolve-ConsoleOperator "$win"; grep -q 'S-1-5-18' "$win"; grep -q 'New-ScheduledTaskTrigger -AtLogOn -User \$ConsoleOperatorIdentity.Account' "$win"; grep -q 'New-ScheduledTaskPrincipal -UserId \$ConsoleOperatorIdentity.Account -LogonType Interactive' "$win"; grep -q "Export-ScheduledTask -TaskName 'RalphSharedConsoleLeaseMonitor'" "$win"; grep -q "task:LogonType.*InteractiveToken" "$win"; ! grep -q 'task.Principal.UserId' "$win"; ! grep -q 'Get-CimInstance Win32_ComputerSystem' "$win"; grep -q -- '--silent-install' "$win"; grep -q -- '--config \$ServerConfig' "$win"; grep -q 'monitor --interval 0.1' "$win"; grep -q NoAutoRebootWithLoggedOnUsers "$win"; ! grep -q RelayKey "$win"; ! grep -Eqi 'Restart-Computer|shutdown.exe|Stop-Computer' "$win"
fi
lease="$repo/scripts/ninjatrader-console/nt_ui_lease.py"; runbook="$repo/docs/NT_SHARED_CONSOLE.md"
grep -q 'VPS virtual-console' "$lease"; grep -q 'monitor_session' "$lease"; grep -q 'WTSGetActiveConsoleSessionId' "$lease"
grep -q 'NINJATRADER-JDR\\Administrator' "$runbook"; grep -q 'tscon.exe <authenticated-session-id> /dest:console' "$runbook"; grep -q 'macOS or iPhone RustDesk client' "$runbook"
for artifact in "$lease" "$win" "$runbook"; do ! grep -Eqi 'physical[-[:space:]]console' "$artifact"; done
echo 'stub harness passed: dry/non-dry relay render, failure stubs, and PowerShell static seam caused no live actions'
