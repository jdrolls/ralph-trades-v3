#!/usr/bin/env bash
set -euo pipefail
repo=$(cd "$(dirname "$0")/../.." && pwd); relay="$repo/scripts/ninjatrader-console/Install-RalphRustDeskRelay.sh"; win="$repo/scripts/ninjatrader-console/Install-RalphSharedConsole.ps1"
digest='docker.io/rustdesk/rustdesk-server:1.1.16@sha256:5c5d42feed1c85c54ffebaaf478dc2551e3efbab1b9ea97bc8bed5815f8c1d54'
bash -n "$relay"; work=$(mktemp -d "$repo/.nt-shared-console-harness.XXXXXX"); trap 'rm -rf "$work"' EXIT; mkdir "$work/bin"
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
PATH="$work/bin:$PATH" bash "$relay" --dry-run --image "$digest" --mode direct >"$work/relay-dry-run.out"
grep -q DRY-RUN "$work/relay-dry-run.out"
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
powershell_runtime=
if command -v powershell.exe >/dev/null 2>&1; then
 powershell_runtime=powershell.exe
elif command -v powershell >/dev/null 2>&1; then
 powershell_runtime=powershell
elif command -v pwsh >/dev/null 2>&1; then
 powershell_runtime=pwsh
fi
if [ -n "$powershell_runtime" ]; then
 "$powershell_runtime" -NoProfile -NonInteractive -File "$repo/scripts/__tests__/nt_shared_console_acl_regression.ps1" -InstallerPath "$win"
 "$powershell_runtime" -NoProfile -NonInteractive -File "$repo/scripts/__tests__/nt_rustdesk_rollback_recovery_regression.ps1" -RecoveryPath "$repo/scripts/ninjatrader-console/Invoke-RustDeskRollbackRecovery.ps1" -InstallerPath "$win"
 python3 - "$win" "$repo" "$work/assert-enrollment-failure.ps1" <<'PY'
import pathlib
import sys
source,repo,target=sys.argv[1:]
text=pathlib.Path(source).read_text(encoding='utf-8')
helper=text[text.index('function New-RustDeskEnrollmentFailure'):text.index('function Get-NonReparseRegularFile')]
with open(target,'w',encoding='utf-8') as output:
 output.write(helper)
 output.write("$failure=New-RustDeskEnrollmentFailure -Stage 'Stage' -ExceptionType 'Exception' -RecoveryDisposition 'Recovery'\n")
 output.write("if($failure -isnot [System.InvalidOperationException]){ exit 1 }\n")
 output.write("if($failure.Message -cne 'RustDesk enrollment failure stage=Stage exceptionType=Exception recovery=Recovery'){ exit 1 }\n")
PY
 "$powershell_runtime" -NoProfile -NonInteractive -File "$work/assert-enrollment-failure.ps1"
 "$powershell_runtime" -NoProfile -Command "& '$win' -DryRun -ConsoleOperator ([System.Security.Principal.WindowsIdentity]::GetCurrent().Name) -ServerConfig encrypted-test -UnattendedPassword (ConvertTo-SecureString 'test' -AsPlainText -Force)" >"$work/shared-console-dry-run.out"
 grep -q DRY-RUN "$work/shared-console-dry-run.out"
 if "$powershell_runtime" -NoProfile -Command "& '$win' -DryRun -ConsoleOperator ([System.Security.Principal.WindowsIdentity]::GetCurrent().Name) -ServerConfig '' -UnattendedPassword (ConvertTo-SecureString 'test' -AsPlainText -Force)" >/dev/null 2>&1; then exit 1; fi
else
 printf '%s\n' 'SKIP: no PowerShell runtime available; Windows ACL regression not executed' >&2
 grep -q -- '\[string\]\$ConsoleOperator' "$win"; grep -q Resolve-ConsoleOperator "$win"; grep -q 'S-1-5-18' "$win"; grep -q 'New-ScheduledTaskTrigger -AtLogOn -User \$ConsoleOperatorIdentity.Account' "$win"; grep -q 'New-ScheduledTaskPrincipal -UserId \$ConsoleOperatorIdentity.Account -LogonType Interactive' "$win"; grep -q "Export-ScheduledTask -TaskName 'RalphSharedConsoleLeaseMonitor'" "$win"; grep -q "task:LogonType.*InteractiveToken" "$win"; grep -Fq 'function Resolve-ValidatedPythonApplication' "$win"; grep -Fq 'Get-Command python.exe -CommandType Application -All -ErrorAction Stop' "$win"; grep -Fq '$PythonExe=Resolve-ValidatedPythonApplication -ExpectedOperatorSid $ConsoleOperatorIdentity.Sid' "$win"; grep -Fq '$action=New-ScheduledTaskAction -Execute $PythonExe -Argument $expectedArguments' "$win"; grep -Fq "task:Command',\$taskNamespaces).InnerText -ne \$PythonExe" "$win"; ! grep -Fq "New-ScheduledTaskAction -Execute 'python.exe'" "$win"; ! grep -q 'task.Principal.UserId' "$win"; ! grep -q 'Get-CimInstance Win32_ComputerSystem' "$win"; grep -q -- '--silent-install' "$win"; grep -q -- '--config \$ServerConfig' "$win"; grep -q 'monitor --interval 0.1' "$win"; grep -q NoAutoRebootWithLoggedOnUsers "$win"; ! grep -q RelayKey "$win"; ! grep -Eqi 'Restart-Computer|shutdown.exe|Stop-Computer' "$win"
fi
# Static seam: the LocalService application-config store is a file handoff, never a service identity or scheduled-task workaround.
grep -Fq 'ProfileList\$($ConsoleOperatorIdentity.Sid)' "$win"
grep -Fq "AppData\Roaming\RustDesk\config\RustDesk2.toml" "$win"
grep -Fq 'ServiceProfiles\LocalService\AppData\Roaming\RustDesk\config' "$win"
grep -Fq 'sc.exe qc RustDesk' "$win"
grep -Fq "\$serviceIdentity -notin @('LocalSystem','NT AUTHORITY\SYSTEM')" "$win"
grep -Fq 'RustDesk service identity must be LocalSystem (NT AUTHORITY\SYSTEM)' "$win"
! grep -Fq 'RustDesk service identity must be NT AUTHORITY\LocalService' "$win"
! grep -Fq 'ServiceProfiles\SystemProfile\AppData\Roaming\RustDesk\config' "$win"
grep -Fq "Wait-RustDeskServiceState -ExpectedState 'Stopped'" "$win"
grep -Fq 'function Publish-RustDeskConfigAtomically([string]$StagePath,[string]$DestinationPath)' "$win"
grep -Fq 'RalphSharedConsoleRustDeskPublishNative' "$win"
grep -Fq 'MOVEFILE_REPLACE_EXISTING' "$win"
grep -Fq 'MOVEFILE_WRITE_THROUGH' "$win"
grep -Fq 'Publish-RustDeskConfigAtomically -StagePath $stagePath -DestinationPath $localServiceRustDeskConfig' "$win"
grep -Fq 'Publish-RustDeskConfigAtomically -StagePath $restoreStage -DestinationPath $DestinationPath' "$win"
! grep -Eq '\[System\.IO\.File\]::(Replace|Move)\(' "$win"
grep -Fq 'Assert-RustDeskPrivateRelayConfig -Path $localServiceRustDeskConfig' "$win"
grep -Fq 'rs-ny\.rustdesk\.com' "$win"
grep -Fq 'function Get-RustDeskConfigEndpoint([string]$Config,[string]$Setting)' "$win"
grep -Fq "\$PrivateRelayHost='100.92.182.40'" "$win"
grep -Fq "Get-RustDeskConfigEndpoint -Config \$config -Setting 'custom-rendezvous-server'" "$win"
grep -Fq "Get-RustDeskConfigEndpoint -Config \$config -Setting 'relay-server'" "$win"
grep -Fq 'does not target the reviewed private relay' "$win"
grep -Fq '$RustDeskId=Get-RustDeskReadyId -Executable $RustDeskExe' "$win"
grep -Fq 'if($serviceWasStopped){' "$win"
grep -Fq 'Stop-RustDeskServiceForRollback' "$win"
grep -Fq 'Restore-RustDeskConfig -RollbackPath $rollbackPath -ExpectedHash $priorConfigHash' "$win"
grep -Fq 'function New-RustDeskHardenedAcl' "$win"
grep -Fq '$acl.SetOwner($system)' "$win"
grep -Fq 'New-RustDeskHardenedAcl -IsDirectory $IsDirectory' "$win"
! grep -Fq "@('S-1-5-18','S-1-5-32-544','S-1-5-19')" "$win"
! grep -Eq "New-ScheduledTask(Principal|Action|Trigger).*LocalService|Register-ScheduledTask.*LocalService" "$win"
! grep -E "Write-(Host|Output).*\$(ServerConfig|plain)|Write-(Host|Output).*Hash" "$win"
# The interactive task must pin the application resolved in the canonical
# Administrator context; a bare python.exe cannot depend on scheduler PATH.
grep -Fq 'function Resolve-ValidatedPythonApplication' "$win"
grep -Fq 'Get-Command python.exe -CommandType Application -All -ErrorAction Stop' "$win"
grep -Fq 'foreach($application in $applications)' "$win"
! grep -Fq '$applications.Count -ne 1' "$win"
grep -Fq "Get-NonReparseRegularFile -Path \$absolutePath -Description 'resolved python.exe application'" "$win"
grep -Fq '$PythonExe=Resolve-ValidatedPythonApplication -ExpectedOperatorSid $ConsoleOperatorIdentity.Sid' "$win"
grep -Fq '$action=New-ScheduledTaskAction -Execute $PythonExe -Argument $expectedArguments' "$win"
grep -Fq "task:Command',\$taskNamespaces).InnerText -ne \$PythonExe" "$win"
! grep -Fq "New-ScheduledTaskAction -Execute 'python.exe'" "$win"
python3 - "$win" <<'PY'
import pathlib
import sys
text = pathlib.Path(sys.argv[1]).read_text(encoding="utf-8")
resolution = text.index("$PythonExe=Resolve-ValidatedPythonApplication -ExpectedOperatorSid $ConsoleOperatorIdentity.Sid")
action = text.index("$action=New-ScheduledTaskAction -Execute $PythonExe -Argument $expectedArguments")
registration = text.index("Register-ScheduledTask -TaskName 'RalphSharedConsoleLeaseMonitor'")
assert resolution < action < registration
assert "New-ScheduledTaskAction -Execute 'python.exe'" not in text
PY
# Static recovery seam: pre-replacement failures restart only the unchanged config; post-replacement failures require verified rollback.
python3 - "$win" "$repo" <<'PY'
import pathlib
import re
import sys
text=pathlib.Path(sys.argv[1]).read_text(encoding='utf-8')
repo=pathlib.Path(sys.argv[2])
assert repo.is_absolute()
start=text.index('$serviceWasStopped=$false'); transaction=text[start:text.index('  } finally',start)]
assert '$replacementAttempted=$false' in transaction
assert '$preserveRollbackSnapshot=$false' in transaction
replacement=transaction[transaction.index("$failureStage='ReplacementAttempt'"):transaction.index("$failureStage='FinalDirectoryAcl'")]
assert re.search(r'\$replacementAttempted=\$true\s*\n\s*Publish-RustDeskConfigAtomically -StagePath \$stagePath -DestinationPath \$localServiceRustDeskConfig',replacement)
assert '[System.IO.File]::Replace(' not in text and '[System.IO.File]::Move(' not in text
pre=transaction[transaction.index('if(-not $replacementAttempted)'):transaction.index('$restored=$false')]
assert "Start-Service -Name RustDesk -ErrorAction Stop" in pre
assert "Wait-RustDeskServiceState -ExpectedState 'Running'" in pre
assert 'Restore-RustDeskConfig' not in pre
post=transaction[transaction.index('$restored=$false'):]
assert "if(-not $hadPriorConfig -or $null -eq $rollbackPath -or $null -eq $priorConfigHash)" in post
assert 'Restore-RustDeskConfig -RollbackPath $rollbackPath -ExpectedHash $priorConfigHash' in post
assert '$preserveRollbackSnapshot=$replacementAttempted -and -not $rollbackRestored' in post
finally_block=text[text.index('  } finally',start):text.index("  }\n} 'install or reconcile RustDesk",start)]
assert 'if(-not $preserveRollbackSnapshot -and $null -ne $rollbackPath' in finally_block
helper=text[text.index('function New-RustDeskEnrollmentFailure'):text.index('function Get-NonReparseRegularFile')]
assert '[System.InvalidOperationException]::new' in helper and 'RuntimeException' not in helper
assert "$failureExceptionType='UnknownException'" in transaction
assert 'if($null -ne $_ -and $null -ne $_.Exception){' in transaction
assert '.Message' not in transaction and '.Message' not in helper and 'throw $enrollmentFailure' not in transaction
acl=text[text.index('function New-RustDeskHardenedAcl'):text.index('function Get-RustDeskPublishRegularFile')]
setter=acl[acl.index('function Set-RustDeskHardenedAcl'):]
assert 'New-RustDeskHardenedAcl -IsDirectory $IsDirectory' in setter
assert 'Get-Acl -LiteralPath $Path' not in setter
assert 'RemoveAccessRuleAll' not in acl
assert "$system=[System.Security.Principal.SecurityIdentifier]::new('S-1-5-18')" in acl
assert '$acl.SetOwner($system)' in acl
assert '$acl.SetAccessRuleProtection($true,$false)' in acl
assert "@('S-1-5-18','S-1-5-32-544')" in acl
assert 'S-1-5-19' not in acl
assert "$inheritance=if($IsDirectory){ [System.Security.AccessControl.InheritanceFlags]'ContainerInherit, ObjectInherit' }else{ [System.Security.AccessControl.InheritanceFlags]::None }" in acl
assert text.index('& $RustDeskExe --password $plain') < text.index("$failureStage='ConfigDirectoryAcl'")
regression_path=repo / 'scripts' / '__tests__' / 'nt_shared_console_acl_regression.ps1'
assert regression_path.is_absolute()
regression=regression_path.read_text(encoding='utf-8')
assert 'New-RustDeskHardenedAcl -IsDirectory $isDirectory' in regression
assert 'AreAccessRulesProtected' in regression and 'AreAccessRulesCanonical' in regression
assert 'replacement ACL has $($rules.Count) ACEs; expected exactly two' in regression
assert 'replacement ACL is not owned by SYSTEM' in regression
recovery=(repo / 'scripts' / 'ninjatrader-console' / 'Invoke-RustDeskRollbackRecovery.ps1').read_text(encoding='utf-8')
recovery_regression=(repo / 'scripts' / '__tests__' / 'nt_rustdesk_rollback_recovery_regression.ps1').read_text(encoding='utf-8')
assert 'SnapshotAnchorMismatch' not in recovery
assert 'function Assert-InstallerRollbackSnapshotProvenance([string]$Path)' in recovery
assert '$maximumExceptions=16' in recovery
assert '[object]::ReferenceEquals($seenException,$current)' in recovery
assert '$current.InnerException' in recovery and '$current.ErrorRecord' in recovery
assert recovery.index('$destination=Get-RecoveryRegularFile -Path $destinationPath') < recovery.index('$snapshot=Get-InstallerRollbackSnapshot -ConfigDirectory $ConfigDirectory')
assert 'RuntimeWrappedSentinelWasNotClassified' in recovery_regression
assert "'FAIL:UnsafeObject'" in recovery_regression and 'MissingDestinationMutatedBeforeAnchor' in recovery_regression
assert 'AreAccessRulesProtected' in recovery and 'AreAccessRulesCanonical' in recovery
assert "@('S-1-5-18','S-1-5-32-544')" in recovery
assert 'GetOwner([System.Security.Principal.SecurityIdentifier]).Value -cne $system.Value' in recovery
assert 'S-1-5-19' not in recovery
assert 'function Get-RecoveryDirectChildren([string]$Directory)' in recovery
assert 'function New-RecoveryHardenedAcl([bool]$IsDirectory)' in recovery
assert 'function Set-RecoveryConfigAcl([string]$Path)' in recovery
recovery_acl=recovery[recovery.index('function Get-RecoveryDirectChildren'):recovery.index('function Set-RecoveryStageAcl')]
assert 'Get-ChildItem -LiteralPath $Directory -Force -ErrorAction Stop' in recovery_acl
assert '-Recurse' not in recovery_acl
assert '$child -isnot [System.IO.FileInfo]' in recovery_acl
assert '[System.IO.FileAttributes]::ReparsePoint' in recovery_acl
assert '[System.Security.AccessControl.DirectorySecurity]::new()' in recovery_acl
assert '[System.Security.AccessControl.FileSecurity]::new()' in recovery_acl
assert "@('S-1-5-18','S-1-5-32-544')" in recovery_acl
assert 'Set-Acl -LiteralPath $directory.FullName' in recovery_acl
assert 'Set-Acl -LiteralPath $current.FullName' in recovery_acl
assert '$productionDirectoryAcl={ param($Path) Set-RecoveryConfigAcl -Path $Path }' in recovery
assert 'RecoveryBoundaryAclDoesNotHaveExactlyTwoAces' in recovery_regression
assert 'RecoveryDirectDirectoryWasAccepted' in recovery_regression
assert 'RecoveryDirectReparseWasAccepted' in recovery_regression
assert '-AssertSnapshotProvenance $productionSnapshotProvenance' in recovery
stage_hash_check=recovery.index("if((Get-RecoveryHash -Path $stagePath) -cne $snapshotHash)")
publish=recovery.index('& $AtomicPublish $stagePath $destinationPath')
destination_hash_check=recovery.rindex("if((Get-RecoveryHash -Path $destinationPath) -cne $snapshotHash)")
service_start=recovery.index('& $ServiceAdapter.Start')
assert stage_hash_check < publish < destination_hash_check < service_start
assert 'fixture-rollback-A' in recovery_regression and 'fixture-attempted-replacement-B' in recovery_regression
assert "$env:OS -eq 'Windows_NT'" in recovery_regression
assert 'InstallerUsesLegacyFilePublication' in recovery_regression
assert 'RestoreDoesNotUseAtomicPublisher' in recovery_regression
assert 'PrimaryDoesNotMarkThenUseAtomicPublisher' in recovery_regression
assert 'Publish-RustDeskConfigAtomically -StagePath $installerStage -DestinationPath $installerDestination' in recovery_regression
assert 'InstallerPublishDidNotRemoveStage' in recovery_regression and 'InstallerPublishDestinationHashMismatch' in recovery_regression
PY
lease="$repo/scripts/ninjatrader-console/nt_ui_lease.py"; runbook="$repo/docs/NT_SHARED_CONSOLE.md"
grep -q 'VPS virtual-console' "$lease"; grep -q 'monitor_session' "$lease"; grep -q 'WTSGetActiveConsoleSessionId' "$lease"
grep -q 'NINJATRADER-JDR\\Administrator' "$runbook"; grep -q 'tscon.exe <authenticated-session-id> /dest:console' "$runbook"; grep -q 'macOS or iPhone RustDesk client' "$runbook"
grep -Fq 'must run as **LocalSystem**' "$runbook"; grep -Fq '%WINDIR%\ServiceProfiles\LocalService\AppData\Roaming\RustDesk\config\RustDesk2.toml' "$runbook"; grep -Fq 'LocalService does not own the Windows service' "$runbook"
for artifact in "$lease" "$win" "$runbook"; do ! grep -Eqi 'physical[-[:space:]]console' "$artifact"; done
# Static recovery-wrapper seam: no secret values or live controls are supplied to this check.
recovery="$repo/scripts/ninjatrader-console/Invoke-RalphSharedConsoleRecovery.ps1"
grep -Fxq "  Write-RecoveryMarker 'SAFE_RECOVERY_WRAPPER_READY'" "$recovery"
grep -Fxq "    Write-RecoveryMarker 'SAFE_RECOVERY_WRAPPER_INPUT_READY'" "$recovery"
grep -Fxq "    Write-RecoveryMarker 'SAFE_RECOVERY_RESULT FAIL:InputReadinessNotConfirmed'" "$recovery"
grep -Fxq "      Write-RecoveryMarker 'SAFE_RECOVERY_RESULT FAIL:PasswordConfirmationMismatch'" "$recovery"
grep -Fxq "        Write-RecoveryMarker 'SAFE_RECOVERY_RESULT PASS'" "$recovery"
grep -Fq 'function Trim-SurroundingReadinessArtifacts([string]$Acknowledgement)' "$recovery"
! grep -Fq 'Normalize-ReadinessAcknowledgement' "$recovery"
! grep -Fq 'NormalizationForm' "$recovery"
! grep -Fq '.Normalize(' "$recovery"
grep -Fq 'function Get-UnicodeScalarLength([string]$Value,[int]$Index)' "$recovery"
grep -Fq 'function Get-PreviousUnicodeScalarIndex([string]$Value,[int]$EndIndex)' "$recovery"
grep -Fq '[char]::IsHighSurrogate($Value[$Index])' "$recovery"
grep -Fq '[char]::IsLowSurrogate($Value[$index])' "$recovery"
grep -Fq 'function Test-SurroundingReadinessCharacter([string]$Value,[int]$Index)' "$recovery"
grep -Fq '[char]::IsWhiteSpace($Value[$Index])' "$recovery"
grep -Fq '[System.Globalization.CharUnicodeInfo]::GetUnicodeCategory($Value,$Index) -eq [System.Globalization.UnicodeCategory]::Format' "$recovery"
grep -Fq '$trimmedAcknowledgement=Trim-SurroundingReadinessArtifacts -Acknowledgement $acknowledgement' "$recovery"
grep -Fq "if(\$trimmedAcknowledgement -cne 'READY')" "$recovery"
! grep -Fq "if(\$acknowledgement -cne 'READY')" "$recovery"
! grep -Fq '.Trim(' "$recovery"
[ "$(grep -Fc 'Read-Host -AsSecureString' "$recovery")" -eq 3 ]
[ "$(grep -Fc '& $installerPath -ConsoleOperator' "$recovery")" -eq 1 ]
grep -Fq -- '-UnattendedPassword $installerPassword -ServerConfig $relayPlaintext *> $null' "$recovery"
grep -Fq 'foreach($secureValue in @($replacementSecret, $confirmationSecret, $encryptedRelaySecret, $installerPassword))' "$recovery"
grep -Fq '$secureValue.Dispose()' "$recovery"
grep -Fq '[System.GC]::WaitForPendingFinalizers()' "$recovery"
grep -Fq '$installerInvocationSucceeded = $?' "$recovery"
grep -Fq '$installerExitCode = $LASTEXITCODE' "$recovery"
grep -Fq "'SAFE_RECOVERY_RESULT FAIL:InstallerReturnedFailure'" "$recovery"
! grep -Eqi 'tscon|restart-computer|stop-computer|shutdown|reboot|stop-service|start-service|restart-service|set-service|sc\.exe|set-itemproperty|register-scheduledtask|clipboard' "$recovery"
grep -Fq '& \Users\Administrator\RalphSharedConsole\Invoke-RalphSharedConsoleRecovery.ps1' "$runbook"
grep -Fq 'SAFE_RECOVERY_WRAPPER_INPUT_READY' "$runbook"
grep -Fq 'delete the exposed old Keychain entry' "$runbook"
grep -Fq 'mandatory SHA-256 parity of the committed installer and wrapper across Mac, jump, and Windows' "$runbook"
if [ -n "$powershell_runtime" ]; then
 "$powershell_runtime" -NoProfile -NonInteractive -Command '$tokens=$null; $errors=$null; [void][System.Management.Automation.Language.Parser]::ParseFile($args[0],[ref]$tokens,[ref]$errors); if($errors.Count -ne 0){ exit 1 }' "$recovery"
 recovery_work="$work/recovery-wrapper"; mkdir -p "$recovery_work"
 cp "$recovery" "$recovery_work/Invoke-RalphSharedConsoleRecovery.ps1"
 cat >"$recovery_work/Install-RalphSharedConsole.ps1" <<'EOF'
param(
  [string]$ConsoleOperator,
  [System.Security.SecureString]$UnattendedPassword,
  [string]$ServerConfig
)
exit 23
EOF
 set +e
 printf '%s\n' READY new-password new-password config-placeholder | "$powershell_runtime" -NoProfile -File "$recovery_work/Invoke-RalphSharedConsoleRecovery.ps1" >"$work/recovery-failure.out" 2>&1
 recovery_status=$?
 set -e
 if [ "$recovery_status" -eq 0 ]; then echo 'nonzero sibling installer did not fail wrapper' >&2; exit 1; fi
 grep -Fxq 'SAFE_RECOVERY_RESULT FAIL:InstallerReturnedFailure' "$work/recovery-failure.out"
 if grep -Fq 'SAFE_RECOVERY_RESULT PASS' "$work/recovery-failure.out"; then echo 'unexpected PASS marker from failed recovery fixture' >&2; exit 1; fi
 cat >"$recovery_work/Install-RalphSharedConsole.ps1" <<'EOF'
param(
  [string]$ConsoleOperator,
  [System.Security.SecureString]$UnattendedPassword,
  [string]$ServerConfig
)
exit 0
EOF
 set +e
 printf '%s\n' READY new-password new-password config-placeholder | "$powershell_runtime" -NoProfile -File "$recovery_work/Invoke-RalphSharedConsoleRecovery.ps1" >"$work/recovery-success.out" 2>&1
 recovery_success_status=$?
 set -e
 if [ "$recovery_success_status" -ne 0 ]; then echo 'zero sibling installer did not complete wrapper successfully' >&2; exit 1; fi
 grep -Fxq 'SAFE_RECOVERY_RESULT PASS' "$work/recovery-success.out"
 if grep -Fq 'SAFE_RECOVERY_RESULT FAIL:' "$work/recovery-success.out"; then echo 'unexpected FAIL marker from successful recovery fixture' >&2; exit 1; fi
 cat >"$recovery_work/Install-RalphSharedConsole.ps1" <<'EOF'
param(
  [string]$ConsoleOperator,
  [System.Security.SecureString]$UnattendedPassword,
  [string]$ServerConfig
)
[System.IO.File]::WriteAllText($env:RECOVERY_INSTALLER_LOG,'invoked')
exit 0
EOF
 assert_stub_installer_invoked() {
  local installer_log=$1 fixture_name=$2
  if [ ! -f "$installer_log" ]; then echo "successful recovery fixture $fixture_name did not invoke the stub installer" >&2; exit 1; fi
  if ! python3 -c 'import pathlib,sys; raise SystemExit(pathlib.Path(sys.argv[1]).read_bytes() != b"invoked")' "$installer_log"; then echo "successful recovery fixture $fixture_name wrote an unexpected installer stub log" >&2; exit 1; fi
 }
 for acknowledgement in $' \tREADY\t ' "$(PYTHONIOENCODING=UTF-8 PYTHONUTF8=1 python3 -c 'import sys; sys.stdout.write(chr(0x2003) + "READY" + chr(0x2003))')" "$(PYTHONIOENCODING=UTF-8 PYTHONUTF8=1 python3 -c 'import sys; sys.stdout.write(chr(0xFEFF) + chr(0x200B) + "READY" + chr(0x200C) + chr(0xFEFF))')" "$(PYTHONIOENCODING=UTF-8 PYTHONUTF8=1 python3 -c 'import sys; sys.stdout.write(chr(0xE0001) + "READY" + chr(0xE0001))')"; do
  installer_log="$work/recovery-installer-invoked"
  rm -f "$installer_log"
  set +e
  printf '%s\n' "$acknowledgement" fixture-replacement fixture-replacement fixture-relay | RECOVERY_INSTALLER_LOG="$installer_log" "$powershell_runtime" -NoProfile -File "$recovery_work/Invoke-RalphSharedConsoleRecovery.ps1" >"$work/recovery-normalized-success.out" 2>&1
  recovery_normalized_success_status=$?
  set -e
  if [ "$recovery_normalized_success_status" -ne 0 ]; then echo 'normalized READY fixture did not complete successfully' >&2; exit 1; fi
  grep -Fxq 'SAFE_RECOVERY_WRAPPER_INPUT_READY' "$work/recovery-normalized-success.out"
  grep -Fxq 'SAFE_RECOVERY_RESULT PASS' "$work/recovery-normalized-success.out"
  if grep -Fq 'SAFE_RECOVERY_RESULT FAIL:' "$work/recovery-normalized-success.out"; then echo 'unexpected FAIL marker from successful recovery fixture' >&2; exit 1; fi
  assert_stub_installer_invoked "$installer_log" normalized-surrounding-controls
 done
 assert_single_input_readiness_failure() {
  local output_path=$1 fixture_name=$2 marker_count result_count
  if ! grep -Fxq 'SAFE_RECOVERY_RESULT FAIL:InputReadinessNotConfirmed' "$output_path"; then
   echo "invalid READY fixture $fixture_name did not report input-readiness failure" >&2
   exit 1
  fi
  if ! marker_count=$(python3 - "$output_path" <<'PY'
import pathlib
import sys

print(pathlib.Path(sys.argv[1]).read_bytes().count(b'SAFE_RECOVERY_RESULT FAIL:'))
PY
  ); then
   echo "invalid READY fixture $fixture_name output could not be counted" >&2
   exit 1
  fi
  if [ "$marker_count" -ne 1 ]; then
   echo "invalid READY fixture $fixture_name reported $marker_count recovery failure markers; expected exactly one" >&2
   exit 1
  fi
  if ! result_count=$(python3 - "$output_path" <<'PY'
import pathlib
import sys

print(pathlib.Path(sys.argv[1]).read_bytes().count(b'SAFE_RECOVERY_RESULT'))
PY
  ); then
   echo "invalid READY fixture $fixture_name result markers could not be counted" >&2
   exit 1
  fi
  if [ "$result_count" -ne 1 ]; then
   echo "invalid READY fixture $fixture_name reported $result_count result markers; expected exactly one readiness failure" >&2
   exit 1
  fi
 }
 for fixture_name in fullwidth-ready mixed-fullwidth-ascii-ready whitespace-only punctuation junk wrong-case internal-space; do
  case "$fixture_name" in
   fullwidth-ready) acknowledgement=$(PYTHONIOENCODING=UTF-8 PYTHONUTF8=1 python3 -c 'import sys; sys.stdout.write("".join(chr(codepoint) for codepoint in (0xFF32, 0xFF25, 0xFF21, 0xFF24, 0xFF39)))') ;;
   mixed-fullwidth-ascii-ready) acknowledgement=$(PYTHONIOENCODING=UTF-8 PYTHONUTF8=1 python3 -c 'import sys; sys.stdout.write(chr(0xFF32) + "EADY")') ;;
   whitespace-only) acknowledgement=$' \t ' ;;
   punctuation) acknowledgement='READY!' ;;
   junk) acknowledgement='READY again' ;;
   wrong-case) acknowledgement='ready' ;;
   internal-space) acknowledgement='RE ADY' ;;
  esac
  installer_log="$work/recovery-installer-invoked-$fixture_name"
  rm -f "$installer_log"
  set +e
  printf '%s\n' "$acknowledgement" | RECOVERY_INSTALLER_LOG="$installer_log" "$powershell_runtime" -NoProfile -File "$recovery_work/Invoke-RalphSharedConsoleRecovery.ps1" >"$work/recovery-normalized-failure.out" 2>&1
  recovery_normalized_failure_status=$?
  set -e
  if [ "$recovery_normalized_failure_status" -eq 0 ]; then echo 'invalid READY fixture unexpectedly completed' >&2; exit 1; fi
  assert_single_input_readiness_failure "$work/recovery-normalized-failure.out" "$fixture_name"
  if grep -Eq 'SAFE_RECOVERY_WRAPPER_INPUT_READY|Enter NEW replacement|Confirm NEW replacement|Enter encrypted relay|SAFE_RECOVERY_RESULT PASS' "$work/recovery-normalized-failure.out"; then echo "invalid READY fixture $fixture_name reached a secret prompt or installer path" >&2; exit 1; fi
  if [ -e "$installer_log" ]; then echo "invalid READY fixture $fixture_name invoked the installer stub" >&2; exit 1; fi
 done
 # Internal BMP and supplementary-plane format controls must not be trimmed into an acknowledgement.
 for fixture_name in internal-zero-width-space internal-bom internal-supplementary-format-control; do
  case "$fixture_name" in
   internal-zero-width-space) acknowledgement=$(PYTHONIOENCODING=UTF-8 PYTHONUTF8=1 python3 -c 'import sys; sys.stdout.write("RE" + chr(0x200B) + "ADY")') ;;
   internal-bom) acknowledgement=$(PYTHONIOENCODING=UTF-8 PYTHONUTF8=1 python3 -c 'import sys; sys.stdout.write("RE" + chr(0xFEFF) + "ADY")') ;;
   internal-supplementary-format-control) acknowledgement=$(PYTHONIOENCODING=UTF-8 PYTHONUTF8=1 python3 -c 'import sys; sys.stdout.write("RE" + chr(0xE0001) + "ADY")') ;;
  esac
  installer_log="$work/recovery-installer-invoked-$fixture_name"
  rm -f "$installer_log"
  set +e
  printf '%s\n' "$acknowledgement" | RECOVERY_INSTALLER_LOG="$installer_log" "$powershell_runtime" -NoProfile -File "$recovery_work/Invoke-RalphSharedConsoleRecovery.ps1" >"$work/recovery-normalized-failure-$fixture_name.out" 2>&1
  recovery_normalized_failure_status=$?
  set -e
  if [ "$recovery_normalized_failure_status" -eq 0 ]; then echo "invalid READY fixture $fixture_name unexpectedly completed" >&2; exit 1; fi
  assert_single_input_readiness_failure "$work/recovery-normalized-failure-$fixture_name.out" "$fixture_name"
  if grep -Fxq 'SAFE_RECOVERY_WRAPPER_INPUT_READY' "$work/recovery-normalized-failure-$fixture_name.out"; then echo "invalid READY fixture $fixture_name reached input readiness" >&2; exit 1; fi
  if grep -Eq 'Enter NEW replacement|Confirm NEW replacement|Enter encrypted relay|SAFE_RECOVERY_RESULT PASS' "$work/recovery-normalized-failure-$fixture_name.out"; then echo "invalid READY fixture $fixture_name reached a secret prompt or installer path" >&2; exit 1; fi
  if [ -e "$installer_log" ]; then echo "invalid READY fixture $fixture_name invoked the installer stub" >&2; exit 1; fi
 done
fi
python3 -m pytest "$repo/scripts/__tests__/test_nt_shared_console.py" -q
echo 'stub harness passed: dry/non-dry relay render, failure stubs, and recovery static/behavioral seams caused no live actions'
