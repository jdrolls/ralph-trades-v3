# Fixed, passive preflight. It never reads or changes lease state.
[CmdletBinding()]
param(
 [Parameter(Mandatory=$true)][ValidateRange(1,2147483647)][int]$ExpectedProcessId,
 [Parameter(Mandatory=$true)][ValidateRange(1,2147483647)][int]$ExpectedSessionId,
 [Parameter(Mandatory=$true)][ValidatePattern('^[0-9]{16,19}$')][string]$ExpectedStartTicks,
 [Parameter(Mandatory=$true)][ValidateRange(1,9223372036854775807)][long]$WindowHandle,
 [switch]$Scoped,
 [switch]$ViewNavigation,
 [switch]$ErrorInspection,
 [switch]$NativeObserver,
 [switch]$NativeCapture
)
Set-StrictMode -Version Latest
$ErrorActionPreference='Stop'
try {
 if (($ErrorInspection -and ($Scoped -or $ViewNavigation -or $NativeObserver -or $NativeCapture)) -or
     ($NativeObserver -and ($Scoped -or $ViewNavigation -or $NativeCapture)) -or
     ($NativeCapture -and ($Scoped -or $ViewNavigation))) { throw 'mutually_exclusive_manifest_modes' }
 Add-Type @'
using System;
using System.Runtime.InteropServices;
public static class RalphPassiveConsoleNative {
 [DllImport("kernel32.dll")] public static extern uint WTSGetActiveConsoleSessionId();
 [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hwnd, out uint pid);
 [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr hwnd);
}
'@
 if (-not [Environment]::UserInteractive -or (Get-Process -Id $PID).SessionId -ne $ExpectedSessionId -or
     [RalphPassiveConsoleNative]::WTSGetActiveConsoleSessionId() -ne $ExpectedSessionId) { throw 'console_identity_mismatch' }
 $target=Get-Process -Id $ExpectedProcessId -ErrorAction Stop
 if ($target.ProcessName -cne 'NinjaTrader' -or $target.Path -ine 'C:\Program Files\NinjaTrader 8\bin\NinjaTrader.exe' -or
     $target.SessionId -ne $ExpectedSessionId -or $target.StartTime.ToUniversalTime().Ticks.ToString() -cne $ExpectedStartTicks) { throw 'target_identity_mismatch' }
 [uint32]$windowPid=0
 [void][RalphPassiveConsoleNative]::GetWindowThreadProcessId([IntPtr]$WindowHandle,[ref]$windowPid)
 if ($windowPid -ne $ExpectedProcessId -or -not [RalphPassiveConsoleNative]::IsWindowVisible([IntPtr]$WindowHandle)) { throw 'window_identity_mismatch' }
 $root='C:\ProgramData\RalphSharedConsole'
 $allowed=@('S-1-5-18','S-1-5-32-544',[System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value)
 $paths=@($root,(Join-Path $root 'recordings'),(Join-Path $root 'artifacts'),
          (Join-Path $root 'ui-lease.json'),(Join-Path $root 'ui-lease.lock'),(Join-Path $root 'evidence-hmac.key'),
          (Join-Path $root 'passive-collector'),(Join-Path $root 'passive-collector\scripts'),
          (Join-Path $root 'passive-collector\scripts\ninjatrader-console'),
          (Join-Path $root 'passive-collector\scripts\ninjatrader-provisioning'))
 if ($NativeObserver) {
   $paths += @((Join-Path $root 'native-observer'),(Join-Path $root 'passive-collector\addons'))
 }
 $sourceNames=@('inspect_copier_structure.py','ninjatrader-provisioning\Inspect-RalphCopierStructure.ps1',
 'ninjatrader-console\collect_copier_structure.py','ninjatrader-console\Test-RalphPassiveCollector.ps1',
 'ninjatrader-console\nt_ui_lease.py','ninjatrader-console\record_computer_use.py','ninjatrader-console\nt_recovery_drill.py')
 if ($Scoped) {
   $sourceNames += @('inspect_scoped_copier_discovery.py',
     'ninjatrader-provisioning\Inspect-RalphScopedCopierDiscovery.ps1',
     'ninjatrader-console\collect_scoped_copier_discovery.py')
 }
 if ($ViewNavigation) {
   if (-not $Scoped) { throw 'view_navigation_requires_scoped_manifest' }
   $sourceNames += @('ninjatrader-console\collect_recorded_copier_view_navigation.py',
     'ninjatrader-provisioning\Inspect-RalphCopierViewNavigation.ps1')
 }
 if ($ErrorInspection) {
   $sourceNames += @('inspect_known_nt_error.py',
     'ninjatrader-provisioning\Inspect-RalphKnownNtError.ps1',
     'ninjatrader-console\collect_known_nt_error.py')
 }
 if ($NativeObserver) {
   $sourceNames += @('copier_native_observer_protocol.py',
     'inspect_copier_structure.py',
     'ninjatrader-console\collect_native_copier_observation.py',
     'ninjatrader-console\nt_ui_lease.py','ninjatrader-console\record_computer_use.py',
     'ninjatrader-console\nt_recovery_drill.py','ninjatrader-console\collect_copier_structure.py',
     'ninjatrader-console\Test-RalphPassiveCollector.ps1',
     'ninjatrader-provisioning\Invoke-RalphCopierNativeObserver.ps1')
   $paths += Join-Path (Join-Path $root 'passive-collector\addons') 'RalphCopierNativeObserver.cs'
 }
 if ($NativeCapture) {
   $sourceNames += @('copier_native_observer_protocol.py','copier_native_capture_v1.py',
     'copier_observation_store.py','migrate_2026-09-30_1617_native_capture_v1.sql',
     'ninjatrader-console\collect_native_copier_observation.py',
     'ninjatrader-console\collect_native_copier_preaction_capture.py',
     'ninjatrader-console\nt_ui_lease.py','ninjatrader-console\record_computer_use.py',
     'ninjatrader-console\nt_recovery_drill.py','ninjatrader-console\collect_copier_structure.py',
     'ninjatrader-console\Test-RalphPassiveCollector.ps1',
     'ninjatrader-provisioning\Invoke-RalphCopierNativeObserver.ps1')
   $paths += @((Join-Path $root 'native-observer'),(Join-Path $root 'passive-collector\addons'))
   $paths += (Join-Path (Join-Path $root 'passive-collector\addons') 'RalphCopierNativeObserver.cs')
   $paths += (Join-Path (Join-Path $root 'passive-collector\addons') 'RalphNativeCaptureSigner.cs')
 }
 foreach ($name in $sourceNames) { $paths += Join-Path (Join-Path $root 'passive-collector\scripts') $name }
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
 [Console]::Error.Write('passive_collector_preflight_failed')
 exit 1
}
