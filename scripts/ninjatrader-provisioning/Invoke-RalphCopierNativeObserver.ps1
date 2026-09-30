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
 [DllImport("user32.dll", SetLastError=true)] [return: MarshalAs(UnmanagedType.Bool)] public static extern bool IsWindow(IntPtr hwnd);
 [DllImport("user32.dll", SetLastError=true)] [return: MarshalAs(UnmanagedType.Bool)] public static extern bool IsWindowVisible(IntPtr hwnd);
}
'@
try {
 if (-not [Environment]::UserInteractive -or (Get-Process -Id $PID).SessionId -ne $ExpectedSessionId) { throw 'identity' }
 function Assert-Target {
   $target=Get-Process -Id $ExpectedProcessId -ErrorAction Stop
   if ($target.ProcessName -cne 'NinjaTrader' -or $target.SessionId -ne $ExpectedSessionId -or
       $target.StartTime.ToUniversalTime().Ticks.ToString() -cne $ExpectedStartTicks) { throw 'identity' }
 }
 Assert-Target
 Add-Type -AssemblyName UIAutomationClient; Add-Type -AssemblyName UIAutomationTypes
 $expectedHwnd=[IntPtr]($WindowHandle -band 0xFFFFFFFFL)
 $guardWatch=[Diagnostics.Stopwatch]::StartNew()
 function Get-RuntimeId($element) {
   if (-not $element) { throw 'root' }
   $parts=[int[]]$element.GetRuntimeId()
   if ($parts.Length -lt 1 -or $parts.Length -gt 32) { throw 'root' }
   return [string]::Join(',', $parts)
 }
 function Assert-FreshRoot([string]$expectedRuntimeId='') {
   if ($guardWatch.ElapsedMilliseconds -gt 2500) { throw 'root_guard_timeout' }
   Assert-Target
   if (-not [NativeMenuBridge]::IsWindow($expectedHwnd) -or
       -not [NativeMenuBridge]::IsWindowVisible($expectedHwnd)) { throw 'root' }
   $liveRoot=[System.Windows.Automation.AutomationElement]::FromHandle($expectedHwnd)
   if (-not $liveRoot -or $liveRoot.Current.ProcessId -ne $ExpectedProcessId -or
       $liveRoot.Current.ControlType -ne [System.Windows.Automation.ControlType]::Window -or
       (([long]$liveRoot.Current.NativeWindowHandle -band 0xFFFFFFFFL) -ne ($WindowHandle -band 0xFFFFFFFFL)) -or
       -not $liveRoot.Current.IsEnabled) { throw 'root' }
   $windowPid=[uint32]0
   [void][NativeMenuBridge]::GetWindowThreadProcessId($expectedHwnd,[ref]$windowPid)
   if ($windowPid -ne $ExpectedProcessId) { throw 'root' }
   $runtimeId=Get-RuntimeId $liveRoot
   if ($expectedRuntimeId -and $runtimeId -cne $expectedRuntimeId) { throw 'root_changed' }
   return $liveRoot
 }
 $root=Assert-FreshRoot
 $rootRuntimeId=Get-RuntimeId $root
 $windowCondition=New-Object System.Windows.Automation.PropertyCondition -ArgumentList @(
   [System.Windows.Automation.AutomationElement]::ControlTypeProperty,[System.Windows.Automation.ControlType]::Window)
 function Assert-NoOwnedModal {
   $topWindows=[System.Windows.Automation.AutomationElement]::RootElement.FindAll(
     [System.Windows.Automation.TreeScope]::Children,$windowCondition)
   if ($topWindows.Count -gt 64) { throw 'window_bound' }
   foreach($candidate in $topWindows) {
     if ($candidate.Current.ProcessId -ne $ExpectedProcessId -or
         (Get-RuntimeId $candidate) -ceq $rootRuntimeId) { continue }
     try {
       if ([bool]$candidate.GetCurrentPattern([System.Windows.Automation.WindowPattern]::Pattern).Current.IsModal) { throw 'modal' }
     } catch { throw 'modal_probe' }
   }
 }
 function Get-StructuralSignature {
   $liveRoot=Assert-FreshRoot $rootRuntimeId
   $walker=[System.Windows.Automation.TreeWalker]::ControlViewWalker
   $apexCondition=New-Object System.Windows.Automation.PropertyCondition -ArgumentList @(
     [System.Windows.Automation.AutomationElement]::ClassNameProperty,'ApexCopierTab')
   $tabItemCondition=New-Object System.Windows.Automation.PropertyCondition -ArgumentList @(
     [System.Windows.Automation.AutomationElement]::ControlTypeProperty,[System.Windows.Automation.ControlType]::TabItem)
   $apexNodes=$liveRoot.FindAll([System.Windows.Automation.TreeScope]::Descendants,$apexCondition)
   if ($apexNodes.Count -lt 1 -or $apexNodes.Count -gt 128) { throw 'structure' }
   $provenGroups=New-Object 'System.Collections.Generic.Dictionary[string,string]'
   foreach($apexNode in $apexNodes) {
     if ($apexNode.Current.ProcessId -ne $ExpectedProcessId) { throw 'foreign' }
     $cursor=$apexNode; $item=$null
     for ($depth=0; $depth -lt 17 -and $cursor; $depth++) {
       if ($cursor.Current.ProcessId -ne $ExpectedProcessId) { throw 'foreign' }
       if ($cursor.Current.ControlType -eq [System.Windows.Automation.ControlType]::TabItem) { $item=$cursor; break }
       $cursor=$walker.GetParent($cursor)
     }
     if (-not $item) { throw 'structure' }
     $parent=$walker.GetParent($item)
     if (-not $parent -or $parent.Current.ProcessId -ne $ExpectedProcessId -or
         $parent.Current.ControlType -ne [System.Windows.Automation.ControlType]::Tab) { throw 'structure' }
     $parentId=Get-RuntimeId $parent; $itemId=Get-RuntimeId $item
     $children=$parent.FindAll([System.Windows.Automation.TreeScope]::Children,$tabItemCondition)
     if ($children.Count -lt 1 -or $children.Count -gt 128) { throw 'tab_bound' }
     $seen=New-Object 'System.Collections.Generic.HashSet[string]'
     $selected=@(); $memberIds=@()
     foreach($child in $children) {
       if ($child.Current.ProcessId -ne $ExpectedProcessId) { throw 'foreign' }
       $childId=Get-RuntimeId $child
       if (-not $seen.Add($childId)) { throw 'membership' }
       $memberIds+=,$childId
       try { if ([bool]$child.GetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern).Current.IsSelected) { $selected+=,$child } }
       catch { throw 'selection_pattern' }
     }
     if ($selected.Count -ne 1 -or (Get-RuntimeId $selected[0]) -cne $itemId) { continue }
     $candidate=@($children | Where-Object { (Get-RuntimeId $_) -ceq $itemId })
     if ($candidate.Count -ne 1) { throw 'membership' }
     $selectedApex=@()
     if ([string]$item.Current.ClassName -ceq 'ApexCopierTab') { $selectedApex+=,$item }
     $nested=$item.FindAll([System.Windows.Automation.TreeScope]::Descendants,$apexCondition)
     foreach($node in $nested) { if ($node.Current.ProcessId -ne $ExpectedProcessId) { throw 'foreign' }; $selectedApex+=,$node }
     if ($selectedApex.Count -ne 1 -or (Get-RuntimeId $selectedApex[0]) -cne (Get-RuntimeId $apexNode)) { throw 'structure' }
     $key=$parentId + '|' + $itemId
     $orderedMembers=@($memberIds | Sort-Object -CaseSensitive)
     $provenGroups[$key]=($parentId + '|' + $itemId + '|' + [string]::Join(';',$orderedMembers))
   }
   if ($provenGroups.Count -ne 1) { throw 'selected_copier_tab' }
   $signature=($provenGroups.Values | Select-Object -First 1)
   # Hash structural identifiers in-process; none are emitted in public output.
   $sha=[Security.Cryptography.SHA256]::Create()
   try { return ([BitConverter]::ToString($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($signature)))).Replace('-','').ToLowerInvariant() }
   finally { $sha.Dispose() }
 }
 Assert-NoOwnedModal
 $structureBefore=Get-StructuralSignature
 $null=Assert-FreshRoot $rootRuntimeId
 $condition=New-Object System.Windows.Automation.PropertyCondition -ArgumentList @(
   [System.Windows.Automation.AutomationElement]::AutomationIdProperty,'RalphScopedObserve1617')
 $matches=@()
 $topWindows=[System.Windows.Automation.AutomationElement]::RootElement.FindAll(
   [System.Windows.Automation.TreeScope]::Children,$windowCondition)
 if ($topWindows.Count -gt 64) { throw 'window_bound' }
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
 $menuRuntimeId=Get-RuntimeId $matches[0]
 Assert-NoOwnedModal
 $structureBeforeInvoke=Get-StructuralSignature
 if ($structureBeforeInvoke -cne $structureBefore) { throw 'structure_changed' }
 $null=Assert-FreshRoot $rootRuntimeId
 if ($guardWatch.ElapsedMilliseconds -gt 2500) { throw 'root_guard_timeout' }
 $freshMatches=@()
 $freshTopWindows=[System.Windows.Automation.AutomationElement]::RootElement.FindAll(
   [System.Windows.Automation.TreeScope]::Children,$windowCondition)
 if ($freshTopWindows.Count -gt 64) { throw 'window_bound' }
 foreach($ownedWindow in $freshTopWindows) {
   if ($ownedWindow.Current.ProcessId -ne $ExpectedProcessId) { continue }
   $items=$ownedWindow.FindAll([System.Windows.Automation.TreeScope]::Descendants,$condition)
   foreach($item in $items) { $freshMatches+=,$item }
 }
 if ($freshMatches.Count -ne 1 -or
     $freshMatches[0].Current.ProcessId -ne $ExpectedProcessId -or
     $freshMatches[0].Current.ControlType -ne [System.Windows.Automation.ControlType]::MenuItem -or
     -not $freshMatches[0].Current.IsEnabled -or
     (Get-RuntimeId $freshMatches[0]) -cne $menuRuntimeId) { throw 'menu_changed' }
 $pattern=$freshMatches[0].GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern)
 $pattern.Invoke()
 [Console]::Out.Write('{"invoked":true}')
} catch {
 [Console]::Error.Write('native_observer_invoke_failed')
 exit 1
}
