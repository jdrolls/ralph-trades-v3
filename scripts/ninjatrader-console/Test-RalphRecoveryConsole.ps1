# Fixed passive active-console/code/evidence ACL preflight; no lease or GUI mutation.
Set-StrictMode -Version Latest
$ErrorActionPreference='Stop'
try {
 Add-Type @'
using System;
using System.Runtime.InteropServices;
public static class RalphRecoveryConsoleNative {
 [DllImport("kernel32.dll")] public static extern uint WTSGetActiveConsoleSessionId();
}
'@
 if (-not [Environment]::UserInteractive -or (Get-Process -Id $PID).SessionId -le 0 -or
     [RalphRecoveryConsoleNative]::WTSGetActiveConsoleSessionId() -ne (Get-Process -Id $PID).SessionId) { throw 'console_identity_mismatch' }
 $root='C:\ProgramData\RalphSharedConsole'
 $allowed=@('S-1-5-18','S-1-5-32-544',[System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value)
 $worker='C:\ProgramData\RalphAttendedRecovery'
 $paths=@($root,(Join-Path $root 'recordings'),(Join-Path $root 'artifacts'),
 (Join-Path $root 'ui-lease.json'),(Join-Path $root 'ui-lease.lock'),(Join-Path $root 'evidence-hmac.key'),
 $worker,(Join-Path $worker 'bin'),(Join-Path $worker 'bin\ninjatrader-console'),(Join-Path $worker 'worker-source-sha256.json'))
 $sourceNames=@('ninjatrader_recovery_worker.py','ninjatrader_recovery_transport.py','ninjatrader_recovery_executor.py','ninjatrader_recovery_packet_io.py','ninjatrader_console_session.py','incident_operational_capability.py','incident_responder_authority.py','incident_remediation.py','ninjatrader-console\nt_ui_lease.py','ninjatrader-console\nt_recovery_drill.py','ninjatrader-console\record_computer_use.py','ninjatrader-console\Test-RalphRecoveryConsole.ps1')
 foreach ($name in $sourceNames) { $paths += Join-Path (Join-Path $worker 'bin') $name }
 foreach ($path in $paths) {
   if (-not (Test-Path -LiteralPath $path)) {
     if ($path -in @((Join-Path $root 'recordings'),(Join-Path $root 'artifacts'))) { continue }
     throw 'required_protected_path_missing'
   }
   $item=Get-Item -LiteralPath $path -Force
   if (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) { throw 'reparse_path' }
   if ($path -eq (Join-Path $root 'evidence-hmac.key') -and ($item.PSIsContainer -or $item.Length -ne 32)) { throw 'invalid_evidence_key' }
   $acl=Get-Acl -LiteralPath $path
   if (-not $acl.AreAccessRulesCanonical -or $acl.GetOwner([System.Security.Principal.SecurityIdentifier]).Value -notin $allowed) { throw 'unsafe_acl_owner' }
   $rules=@($acl.GetAccessRules($true,$true,[System.Security.Principal.SecurityIdentifier]))
   if ($rules.Count -lt 1) { throw 'empty_acl' }
   foreach ($rule in $rules) {
     if ($rule.AccessControlType -ne [System.Security.AccessControl.AccessControlType]::Allow -or
         $rule.IdentityReference.Value -notin $allowed) { throw 'unsafe_acl_entry' }
   }
   if ($path -eq $root -and (-not $acl.AreAccessRulesProtected -or $acl.GetOwner([System.Security.Principal.SecurityIdentifier]).Value -ne 'S-1-5-18')) { throw 'unprotected_root' }
 }
 [Console]::Out.Write('{"console_and_acl_verified":true}')
} catch {
 [Console]::Error.Write('recovery_console_preflight_failed')
 exit 1
}
