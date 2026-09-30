# One fixed InvokePattern bridge for the AddOn's read-only menu command.
[CmdletBinding()]
param(
 [Parameter(Mandatory=$true)][ValidateRange(1,2147483647)][int]$ExpectedProcessId,
 [Parameter(Mandatory=$true)][ValidateRange(1,2147483647)][int]$ExpectedSessionId,
 [Parameter(Mandatory=$true)][ValidatePattern('^[0-9]{16,19}$')][string]$ExpectedStartTicks,
 [Parameter(Mandatory=$true)][ValidateRange(1,9223372036854775807)][long]$WindowHandle
)
Set-StrictMode -Version Latest
$ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue'
Add-Type @'
using System;
using System.Runtime.InteropServices;
public static class NativeMenuBridge {
 [DllImport("user32.dll", SetLastError=true)] public static extern uint GetWindowThreadProcessId(IntPtr hwnd, out uint pid);
}
'@
try {
 if (-not [Environment]::UserInteractive -or (Get-Process -Id $PID).SessionId -ne $ExpectedSessionId) { throw 'identity' }
 $target=Get-Process -Id $ExpectedProcessId -ErrorAction Stop
 if ($target.ProcessName -cne 'NinjaTrader' -or $target.SessionId -ne $ExpectedSessionId -or
     $target.StartTime.ToUniversalTime().Ticks.ToString() -cne $ExpectedStartTicks) { throw 'identity' }
 Add-Type -AssemblyName UIAutomationClient; Add-Type -AssemblyName UIAutomationTypes
 $root=[System.Windows.Automation.AutomationElement]::FromHandle([IntPtr]($WindowHandle -band 0xFFFFFFFFL))
 if (-not $root) {
   [Console]::Error.Write('native_observer_root_binding_unverified'); exit 12
 }
 if ([string]$root.Current.Name -cne 'ApexCopierv10.7.3') {
   [Console]::Error.Write('native_observer_root_binding_unverified'); exit 12
 }
 if ($root.Current.ProcessId -ne $ExpectedProcessId -or
     $root.Current.ControlType -ne [System.Windows.Automation.ControlType]::Window -or
     -not $root.Current.IsEnabled) { throw 'root' }
 $windowCondition=New-Object System.Windows.Automation.PropertyCondition -ArgumentList @(
   [System.Windows.Automation.AutomationElement]::ControlTypeProperty,[System.Windows.Automation.ControlType]::Window)
 $topWindows=[System.Windows.Automation.AutomationElement]::RootElement.FindAll(
   [System.Windows.Automation.TreeScope]::Children,$windowCondition)
 foreach($candidate in $topWindows) {
   if ($candidate.Current.ProcessId -ne $ExpectedProcessId -or
       [string]::Join(',', [int[]]$candidate.GetRuntimeId()) -ceq [string]::Join(',', [int[]]$root.GetRuntimeId())) { continue }
   try {
     if ([bool]$candidate.GetCurrentPattern([System.Windows.Automation.WindowPattern]::Pattern).Current.IsModal) { throw 'modal' }
   } catch { throw 'modal_probe' }
 }
 $windowThread=[uint32]0
 [void][NativeMenuBridge]::GetWindowThreadProcessId([IntPtr]$WindowHandle,[ref]$windowThread)
 if ($windowThread -ne $ExpectedProcessId) { throw 'root' }
 $condition=New-Object System.Windows.Automation.PropertyCondition -ArgumentList @(
   [System.Windows.Automation.AutomationElement]::AutomationIdProperty,'RalphScopedObserve1617')
 $matches=@()
 foreach($ownedWindow in $topWindows) {
   if ($ownedWindow.Current.ProcessId -ne $ExpectedProcessId) { continue }
   $items=$ownedWindow.FindAll([System.Windows.Automation.TreeScope]::Descendants,$condition)
   foreach($item in $items) {
     if ($item.Current.ProcessId -ne $ExpectedProcessId) { throw 'foreign' }
     $matches+=,$item
   }
 }
 if ($matches.Count -ne 1 -or $matches[0].Current.ControlType -ne [System.Windows.Automation.ControlType]::MenuItem -or
     -not $matches[0].Current.IsEnabled) { throw 'menu' }
 $pattern=$matches[0].GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern)
 $pattern.Invoke()
 [Console]::Out.Write('{"invoked":true}')
} catch {
 [Console]::Error.Write('native_observer_invoke_failed')
 exit 1
}
