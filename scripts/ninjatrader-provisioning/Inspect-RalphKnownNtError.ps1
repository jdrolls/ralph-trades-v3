# Fixed read-only window inventory. It never invokes a control or sends UI input.
[CmdletBinding()]
param(
 [Parameter(Mandatory=$true)][ValidateRange(1,2147483647)][int]$ExpectedProcessId,
 [Parameter(Mandatory=$true)][ValidateRange(1,2147483647)][int]$ExpectedSessionId,
 [Parameter(Mandatory=$true)][ValidatePattern('^[0-9]{16,19}$')][string]$ExpectedStartTicks,
 [Parameter(Mandatory=$true)][ValidateRange(1,9223372036854775807)][long]$WindowHandle,
 [Parameter(Mandatory=$false)][ValidateRange(1,4294967295)][long]$CandidateWindowHandle
)
Set-StrictMode -Version Latest
$ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue'
$failureStage='initial_identity'
try {
 if (-not [Environment]::UserInteractive -or (Get-Process -Id $PID).SessionId -ne $ExpectedSessionId) { throw 'identity' }
 $target=Get-Process -Id $ExpectedProcessId -ErrorAction Stop
 if ($target.ProcessName -cne 'NinjaTrader' -or $target.SessionId -ne $ExpectedSessionId -or
     $target.StartTime.ToUniversalTime().Ticks.ToString() -cne $ExpectedStartTicks) { throw 'identity' }
 $WindowHandle=[long]([uint32]($WindowHandle -band 0xFFFFFFFFL))
 if ($PSBoundParameters.ContainsKey('CandidateWindowHandle')) {
   if ($CandidateWindowHandle -gt 4294967295) { throw 'candidate_window_identity' }
   $CandidateWindowHandle=[long]([uint32]($CandidateWindowHandle -band 0xFFFFFFFFL))
   if ($CandidateWindowHandle -eq 0) { throw 'candidate_window_identity' }
 }
 Add-Type -AssemblyName UIAutomationClient
 Add-Type -AssemblyName UIAutomationTypes
 Add-Type @'
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
public static class RalphKnownErrorNative {
 public const uint GW_OWNER = 4;
 public delegate bool EnumProc(IntPtr hwnd, IntPtr state);
 public static readonly List<IntPtr> Handles = new List<IntPtr>();
 public static uint TargetPid;
 [DllImport("user32.dll")] public static extern bool EnumWindows(EnumProc cb, IntPtr state);
 [DllImport("user32.dll")] public static extern IntPtr GetWindow(IntPtr hwnd, uint cmd);
 [DllImport("user32.dll")] public static extern bool IsWindow(IntPtr hwnd);
 [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr hwnd);
 [DllImport("user32.dll")] public static extern bool IsWindowEnabled(IntPtr hwnd);
 [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hwnd, out uint pid);
 [DllImport("user32.dll", CharSet=CharSet.Unicode, SetLastError=true)] public static extern int GetWindowText(IntPtr hwnd, System.Text.StringBuilder text, int maxCount);
 [DllImport("user32.dll", CharSet=CharSet.Unicode, SetLastError=true)] public static extern int GetWindowTextLength(IntPtr hwnd);
 [DllImport("user32.dll", CharSet=CharSet.Unicode, SetLastError=true)] public static extern int GetClassName(IntPtr hwnd, System.Text.StringBuilder text, int maxCount);
 public static bool Visit(IntPtr hwnd, IntPtr state) {
   uint pid; GetWindowThreadProcessId(hwnd, out pid);
   if (pid == TargetPid && IsWindowVisible(hwnd)) {
     if (Handles.Count >= 256) return false;
     Handles.Add(hwnd);
   }
   return true;
 }
 public static IntPtr[] Enumerate(uint pid) {
   Handles.Clear(); TargetPid=pid;
   EnumProc callback = new EnumProc(Visit);
   if (!EnumWindows(callback, IntPtr.Zero)) throw new InvalidOperationException();
   return Handles.ToArray();
 }
}
'@
 function HwndValue([IntPtr]$handle) { return [long]([uint32]($handle.ToInt64() -band 0xFFFFFFFFL)) }
 function Read-NativeTitle([IntPtr]$handle) {
   $length=[RalphKnownErrorNative]::GetWindowTextLength($handle)
   if ($length -lt 0 -or $length -gt 256) { throw 'candidate_title_bound' }
   $builder=New-Object Text.StringBuilder 258
   $copied=[RalphKnownErrorNative]::GetWindowText($handle,$builder,$builder.Capacity)
   if ($copied -lt 0 -or $copied -gt 256 -or $copied -ne $length) { throw 'candidate_title_read' }
   return $builder.ToString()
 }
 function Read-NativeClass([IntPtr]$handle) {
   $builder=New-Object Text.StringBuilder 258
   $copied=[RalphKnownErrorNative]::GetClassName($handle,$builder,$builder.Capacity)
   if ($copied -lt 0 -or $copied -gt 256) { throw 'candidate_class_read' }
   return $builder.ToString()
 }
 function Fixed-CandidateTitle([string]$title) {
   $form='none'; $boundary='not_applicable'
   $prefix=''
   if ($title.StartsWith('ApexCopierv10.7.3',[StringComparison]::Ordinal)) {
     $form='compact'; $prefix='ApexCopierv10.7.3'
   } elseif ($title.StartsWith('Apex Copier v10.7.3',[StringComparison]::Ordinal)) {
     $form='spaced'; $prefix='Apex Copier v10.7.3'
   } else {
     return [pscustomobject]@{form=$form;boundary=$boundary}
   }
   $suffix=$title.Substring($prefix.Length)
   if ($suffix.Length -eq 0) { $boundary='end' }
   elseif ($suffix.StartsWith(' - ',[StringComparison]::Ordinal)) { $boundary='space_dash_space' }
   elseif ($suffix.StartsWith(' (',[StringComparison]::Ordinal)) { $boundary='space_open_parenthesis' }
   elseif ($suffix.StartsWith(' ',[StringComparison]::Ordinal)) { $boundary='space' }
   else { $boundary='other' }
   return [pscustomobject]@{form=$form;boundary=$boundary}
 }
 function Fixed-ClassKind([string]$className) {
   if ($className -ceq 'ApexCopierWindow') { return 'apex_copier_window' }
   if ($className -ceq 'Window') { return 'window' }
   if ($className -ceq 'ControlCenter') { return 'control_center' }
   if ($className.Length -eq 0) { return 'unavailable' }
   return 'other'
 }
 function RuntimeIdKey($element) {
   $runtimeId=$element.GetRuntimeId()
   if (-not $runtimeId -or $runtimeId.Length -lt 1 -or $runtimeId.Length -gt 32) { throw 'runtime_id_unavailable' }
   $parts=New-Object 'System.Collections.Generic.List[string]'
   foreach ($part in $runtimeId) { $parts.Add(([int]$part).ToString([Globalization.CultureInfo]::InvariantCulture)) }
   return [string]::Join('.', [string[]]$parts.ToArray())
 }
 function Fixed-WindowKind([string]$title) {
   if ($title -ceq 'ApexCopierv10.7.3' -or $title -ceq 'Apex Copier v10.7.3') { return 'apex_copier_v10_7_3' }
   if ($title -ceq 'Control Center') { return 'control_center' }
   if ($title -ceq 'Error') { return 'error' }
   return 'other'
 }
 function Fixed-TitleForm([string]$title, [string]$kind) {
   if ($kind -eq 'apex_copier_v10_7_3') {
     if ($title -ceq 'ApexCopierv10.7.3') { return 'compact' }
     if ($title -ceq 'Apex Copier v10.7.3') { return 'spaced' }
   }
   if ($kind -eq 'control_center') { return 'control_center' }
   return 'none'
 }
 [uint32]$passedPid=0
 [void][RalphKnownErrorNative]::GetWindowThreadProcessId([IntPtr]$WindowHandle,[ref]$passedPid)
 if ($passedPid -ne $ExpectedProcessId -or -not [RalphKnownErrorNative]::IsWindow([IntPtr]$WindowHandle) -or
     -not [RalphKnownErrorNative]::IsWindowVisible([IntPtr]$WindowHandle)) { throw 'passed_window_identity' }
 # Per-capture random key prevents UI text tokens from becoming a stable
 # cross-capture oracle. The recorder independently authenticates its artifact.
 $hmacKey=New-Object byte[] 32
 $rng=[Security.Cryptography.RandomNumberGenerator]::Create()
 $rng.GetBytes($hmacKey); $rng.Dispose()
 $hmac=New-Object System.Security.Cryptography.HMACSHA256(,$hmacKey)
 function Token([string]$text) {
   if ($text.Length -gt 2048) { throw 'text_bound' }
   $bytes=[Text.Encoding]::UTF8.GetBytes('app-ui-unknown-v1:' + $text)
   return ([BitConverter]::ToString($hmac.ComputeHash($bytes))).Replace('-','').ToLowerInvariant()
 }
 $failureStage='window_inventory'
 $nativeWindows=@([RalphKnownErrorNative]::Enumerate([uint32]$ExpectedProcessId))
 if ($nativeWindows.Count -lt 1 -or $nativeWindows.Count -gt 256) { throw 'window_count_bound' }
 $records=New-Object 'System.Collections.Generic.List[object]'
 $passedRecord=$null; $apexRecords=New-Object 'System.Collections.Generic.List[object]'
 $controlRecords=New-Object 'System.Collections.Generic.List[object]'
 foreach ($hwnd in $nativeWindows) {
   [uint32]$windowProcessId=0; [void][RalphKnownErrorNative]::GetWindowThreadProcessId($hwnd,[ref]$windowProcessId)
   if ($windowProcessId -ne $ExpectedProcessId -or -not [RalphKnownErrorNative]::IsWindowVisible($hwnd)) { throw 'window_inventory_changed' }
   $element=$null; $title=''; $metadataAvailable=$false
   try {
     $element=[System.Windows.Automation.AutomationElement]::FromHandle($hwnd)
     if ($element -and $element.Current.ProcessId -eq $ExpectedProcessId -and
         $element.Current.ControlType -eq [System.Windows.Automation.ControlType]::Window -and
         [long]([uint32]($element.Current.NativeWindowHandle -band 0xFFFFFFFFL)) -eq (HwndValue $hwnd)) {
       $title=[string]$element.Current.Name
       if ($title.Length -gt 256) { throw 'title_bound' }
       $metadataAvailable=$true
     } else { $element=$null }
   } catch { $element=$null; $title=''; $metadataAvailable=$false }
   $kind=if($metadataAvailable){Fixed-WindowKind $title}else{'other'}
   $record=[pscustomobject]@{hwnd=$hwnd;element=$element;title=$title;kind=$kind;metadata=$metadataAvailable}
   $records.Add($record)
   if ($kind -eq 'apex_copier_v10_7_3') { $apexRecords.Add($record) }
   if ($kind -eq 'control_center') { $controlRecords.Add($record) }
   if ((HwndValue $hwnd) -eq $WindowHandle) { $passedRecord=$record }
 }
 if (-not $passedRecord) { throw 'passed_window_not_in_inventory' }
 $scopeRecord=$null; $scopeKind='none'
 if ($passedRecord.kind -eq 'apex_copier_v10_7_3') {
   if ($apexRecords.Count -eq 1) { $scopeRecord=$apexRecords[0]; $scopeKind='apex_copier_v10_7_3' }
   elseif ($apexRecords.Count -gt 1) { $scopeKind='ambiguous' }
 } elseif ($passedRecord.kind -eq 'control_center') {
   if ($controlRecords.Count -eq 1) { $scopeRecord=$controlRecords[0]; $scopeKind='control_center' }
   elseif ($controlRecords.Count -gt 1) { $scopeKind='ambiguous' }
 } else {
   if ($apexRecords.Count -eq 1) { $scopeRecord=$apexRecords[0]; $scopeKind='apex_copier_v10_7_3' }
   elseif ($apexRecords.Count -eq 0 -and $controlRecords.Count -eq 1) { $scopeRecord=$controlRecords[0]; $scopeKind='control_center' }
   elseif ($apexRecords.Count -gt 1 -or $controlRecords.Count -gt 1) { $scopeKind='ambiguous' }
 }
 $scopeVerified=($null -ne $scopeRecord)
 $passedIsScope=($scopeVerified -and (HwndValue $passedRecord.hwnd) -eq (HwndValue $scopeRecord.hwnd))
 $rootStatus='unsupported'
 if ($passedIsScope) { $rootStatus='verified' }
 elseif ($scopeKind -eq 'ambiguous') { $rootStatus='ambiguous' }
 $walker=[System.Windows.Automation.TreeWalker]::ControlViewWalker
 $outputWindows=New-Object 'System.Collections.Generic.List[object]'
 $errorWindowCount=0
 $failureStage='error_inspection'
 foreach ($record in $records) {
   $isScope=($scopeVerified -and (HwndValue $record.hwnd) -eq (HwndValue $scopeRecord.hwnd))
   $ownerProven=$false
   if ($scopeVerified -and -not $isScope) {
     $owner=[RalphKnownErrorNative]::GetWindow($record.hwnd,[RalphKnownErrorNative]::GW_OWNER); $seen=@{}
     for ($depth=0; $owner -ne [IntPtr]::Zero -and $depth -lt 16; $depth++) {
       $ownerValue=HwndValue $owner
       if ($seen.ContainsKey($ownerValue)) { break }; $seen[$ownerValue]=$true
       [uint32]$ownerPid=0; [void][RalphKnownErrorNative]::GetWindowThreadProcessId($owner,[ref]$ownerPid)
       if ($ownerPid -ne $ExpectedProcessId) { break }
       if ($ownerValue -eq (HwndValue $scopeRecord.hwnd)) { $ownerProven=$true; break }
       $owner=[RalphKnownErrorNative]::GetWindow($owner,[RalphKnownErrorNative]::GW_OWNER)
     }
   }
   $modalStatus='unavailable'
   if ($record.metadata) {
     try {
       $modal=[bool]$record.element.GetCurrentPattern([System.Windows.Automation.WindowPattern]::Pattern).Current.IsModal
       $modalStatus=if($modal){'modal'}else{'nonmodal'}
     } catch { $modalStatus='unavailable' }
   }
   $titleToken=if($record.metadata){Token $record.title}else{$null}
   $okProbe='not_applicable'; $okPresent=$false; $okEnabled=$false
   $classification='unknown'; $accountToken=$null; $messageToken=$null; $okCount=0
   if ($record.kind -eq 'error' -and $record.metadata) {
     $errorWindowCount++
     if ($errorWindowCount -gt 16) { throw 'error_window_bound' }
     $okProbe='unavailable'
     try {
       $queue=New-Object 'System.Collections.Generic.Queue[object]'; $queue.Enqueue($record.element)
       $seenRuntimeIds=@{}; $rootRuntimeKey=RuntimeIdKey $record.element
       $seenRuntimeIds[$rootRuntimeKey]=$true
       $parts=New-Object 'System.Collections.Generic.List[string]'; $okCount=0; $nodes=0
       while ($queue.Count -gt 0) {
         if ($nodes -ge 256 -or $queue.Count -gt 256) { throw 'control_bound' }
         $node=$queue.Dequeue(); $nodes++
         if ($node.Current.ProcessId -ne $ExpectedProcessId) { throw 'foreign_control' }
         if ($node.Current.ControlType -eq [System.Windows.Automation.ControlType]::Text) {
           $text=[string]$node.Current.Name
           if ($text.Length -gt 256) { throw 'text_bound' }
           if ($text.Length) { $parts.Add($text) }
         }
         if ($node.Current.ControlType -eq [System.Windows.Automation.ControlType]::Button -and
             [string]$node.Current.Name -ceq 'OK') {
           $okCount++; if ([bool]$node.Current.IsEnabled) { $okEnabled=$true }
         }
         $child=$walker.GetFirstChild($node); $siblingCount=0
         while ($child) {
           $siblingCount++
           if ($siblingCount -gt 256 -or ($nodes + $queue.Count + 1) -gt 256) { throw 'control_bound' }
           if ($child.Current.ProcessId -ne $ExpectedProcessId) { throw 'foreign_control' }
           $runtimeKey=RuntimeIdKey $child
           if ($seenRuntimeIds.ContainsKey($runtimeKey)) { throw 'repeated_runtime_id' }
           $seenRuntimeIds[$runtimeKey]=$true
           $queue.Enqueue($child)
           $child=$walker.GetNextSibling($child)
         }
       }
       if ($okCount -gt 32) { throw 'button_bound' }
       $message=[string]::Join("`r`n",[string[]]$parts.ToArray())
       if ($message.Length -gt 2048) { throw 'text_bound' }
       $messageToken=Token $message; $okPresent=($okCount -gt 0); $okProbe='inspected'
       $match=[regex]::Match($message,'^(?<account>[A-Za-z0-9][A-Za-z0-9_-]{0,63}), Order can be placed by administrators only(?:\r\naffected Order: Buy 2 Market)?$')
       if ($match.Success) { $classification='known_administrators_only_order_error'; $accountToken=Token $match.Groups['account'].Value }
     } catch {
       $okProbe='unavailable'; $okPresent=$false; $okEnabled=$false
       $classification='unknown'; $accountToken=$null; $messageToken=$null
     }
   }
   $outputWindows.Add([ordered]@{
     window_kind=$record.kind; is_passed_window=((HwndValue $record.hwnd) -eq $WindowHandle)
     is_scope_root=$isScope; is_visible=$true
     window_enabled=[bool][RalphKnownErrorNative]::IsWindowEnabled($record.hwnd)
     window_metadata_available=[bool]$record.metadata; window_token=$titleToken
     title_is_fixed_error=($record.kind -eq 'error'); modal_status=$modalStatus
     owner_chain_proven=$ownerProven; button_probe_status=$okProbe
     ok_button_present=$okPresent; ok_button_enabled=($okCount -eq 1 -and $okEnabled -and $okPresent)
     classification=$classification; account_token=$accountToken; message_token=$messageToken
   })
 }
 $candidateMetadata=$null; $candidateRecord=$null; $candidateRawTitle=$null
 $candidateRawNativeClass=$null; $candidateRawUiaClass=$null; $candidateRawUiaName=$null
 if ($PSBoundParameters.ContainsKey('CandidateWindowHandle')) {
   $failureStage='candidate_native_identity'
   $candidateHwnd=[IntPtr]$CandidateWindowHandle
   [uint32]$candidatePid=0; [void][RalphKnownErrorNative]::GetWindowThreadProcessId($candidateHwnd,[ref]$candidatePid)
   if ($candidatePid -ne $ExpectedProcessId -or -not [RalphKnownErrorNative]::IsWindow($candidateHwnd) -or
       -not [RalphKnownErrorNative]::IsWindowVisible($candidateHwnd)) { throw 'candidate_window_identity' }
   $failureStage='candidate_uia_identity'
   $candidateElement=[System.Windows.Automation.AutomationElement]::FromHandle($candidateHwnd)
   if (-not $candidateElement -or $candidateElement.Current.ProcessId -ne $ExpectedProcessId -or
       $candidateElement.Current.ControlType -ne [System.Windows.Automation.ControlType]::Window -or
       [long]([uint32]($candidateElement.Current.NativeWindowHandle -band 0xFFFFFFFFL)) -ne $CandidateWindowHandle) {
     throw 'candidate_uia_identity'
   }
   $failureStage='candidate_title_read'
   $candidateRawTitle=Read-NativeTitle $candidateHwnd
   $candidateRawUiaName=[string]$candidateElement.Current.Name
   if ($candidateRawUiaName.Length -gt 256) { throw 'candidate_metadata_bound' }
   $failureStage='candidate_class_read'
   $candidateRawNativeClass=Read-NativeClass $candidateHwnd
   $candidateRawUiaClass=[string]$candidateElement.Current.ClassName
   if ($candidateRawUiaClass.Length -gt 256) { throw 'candidate_metadata_bound' }
   $candidateUiaNameLength=$candidateRawUiaName.Length
   $candidateUiaTitle=Fixed-CandidateTitle $candidateRawUiaName
   $failureStage='candidate_tree'
   $candidateRootRuntime=RuntimeIdKey $candidateElement
   $candidateApexCount=0; $candidateApexOwnedTabCount=0
   $compactTitleTextCount=0; $spacedTitleTextCount=0; $candidateNodes=0
   $candidateTreeStatus='unavailable'; $candidateTreeFailure='provider_error'; $candidateTreeCountsScope='none'
   try {
   $candidateStarted=[Diagnostics.Stopwatch]::StartNew()
   $candidateQueue=New-Object 'System.Collections.Generic.Queue[object]'
   $candidateQueue.Enqueue($candidateElement)
   $candidateSeen=@{}; $candidateSeen[$candidateRootRuntime]=$true
   $candidateWalker=[System.Windows.Automation.TreeWalker]::ControlViewWalker
   while ($candidateQueue.Count -gt 0) {
     if ($candidateStarted.Elapsed.TotalSeconds -ge 2.5) { $candidateTreeStatus='bounded_prefix'; $candidateTreeFailure='time_bound'; break }
     if ($candidateNodes -ge 256) { $candidateTreeStatus='bounded_prefix'; $candidateTreeFailure='node_bound'; break }
     $node=$candidateQueue.Dequeue()
     $priorApexCount=$candidateApexCount; $priorOwnedCount=$candidateApexOwnedTabCount
     $priorCompactCount=$compactTitleTextCount; $priorSpacedCount=$spacedTitleTextCount
     if ($node.Current.ProcessId -ne $ExpectedProcessId) { throw 'candidate_foreign_control' }
     $failureStage='candidate_tree_text_bound'
     $nodeClass=[string]$node.Current.ClassName; $nodeName=[string]$node.Current.Name
     if ($nodeClass.Length -gt 256 -or $nodeName.Length -gt 256) { throw 'candidate_text_bound' }
     $failureStage='candidate_tree'
     if ($nodeClass -ceq 'ApexCopierTab') {
       $candidateApexCount++
       if ($candidateApexCount -gt 128) { throw 'candidate_tree_provider_error' }
       $cursor=$node; $ownsTabItem=$false; $reachesCandidateRoot=$false
       $ancestorSeen=@{}; $ancestorSeen[(RuntimeIdKey $node)]=$true
       $failureStage='candidate_parent'
       for ($depth=0; $depth -lt 64 -and $cursor; $depth++) {
         if ($candidateStarted.Elapsed.TotalSeconds -ge 2.5) { throw 'candidate_tree_time_bound' }
         $cursor=$candidateWalker.GetParent($cursor)
         if (-not $cursor) { break }
         if ($cursor.Current.ProcessId -ne $ExpectedProcessId) { throw 'candidate_foreign_parent' }
         $ancestorRuntime=RuntimeIdKey $cursor
         if ($ancestorSeen.ContainsKey($ancestorRuntime)) { throw 'candidate_repeated_ancestor' }
         $ancestorSeen[$ancestorRuntime]=$true
         if ($ancestorRuntime -ceq $candidateRootRuntime) { $reachesCandidateRoot=$true; break }
         if ($cursor.Current.ControlType -eq [System.Windows.Automation.ControlType]::TabItem) { $ownsTabItem=$true }
       }
       if (-not $reachesCandidateRoot) { throw 'candidate_parent_bound' }
       $failureStage='candidate_tree'
       if ($ownsTabItem -and $reachesCandidateRoot) { $candidateApexOwnedTabCount++ }
     }
     if ($node.Current.ControlType -eq [System.Windows.Automation.ControlType]::Text) {
       if ($nodeName -ceq 'ApexCopierv10.7.3') { $compactTitleTextCount++ }
       if ($nodeName -ceq 'Apex Copier v10.7.3') { $spacedTitleTextCount++ }
     }
     $failureStage='candidate_tree'
     $child=$candidateWalker.GetFirstChild($node); $candidateSiblings=0
     while ($child) {
       if ($candidateStarted.Elapsed.TotalSeconds -ge 2.5) { throw 'candidate_tree_time_bound' }
       $candidateSiblings++
       if ($candidateSiblings -gt 256 -or ($candidateNodes + $candidateQueue.Count + 2) -gt 256) { throw 'candidate_tree_node_bound' }
       if ($child.Current.ProcessId -ne $ExpectedProcessId) { throw 'candidate_foreign_control' }
       $runtimeId=RuntimeIdKey $child
       if ($candidateSeen.ContainsKey($runtimeId)) { throw 'candidate_repeated_runtime_id' }
       $candidateSeen[$runtimeId]=$true; $candidateQueue.Enqueue($child)
       $child=$candidateWalker.GetNextSibling($child)
     }
     $candidateNodes++
   }
   if ($candidateQueue.Count -eq 0 -and $candidateTreeFailure -eq 'provider_error') {
     $candidateTreeStatus='complete'; $candidateTreeFailure='none'; $candidateTreeCountsScope='complete_tree'
   } elseif ($candidateTreeStatus -eq 'bounded_prefix') { $candidateTreeCountsScope='processed_prefix' }
   } catch {
     $candidateTreeStatus='unavailable'; $candidateTreeFailure='provider_error'; $candidateTreeCountsScope='none'
     switch -Exact ($_.Exception.Message) {
       'candidate_tree_time_bound' {
         $candidateTreeStatus='bounded_prefix'; $candidateTreeFailure='time_bound'; $candidateTreeCountsScope='processed_prefix'
         $candidateApexCount=$priorApexCount; $candidateApexOwnedTabCount=$priorOwnedCount
         $compactTitleTextCount=$priorCompactCount; $spacedTitleTextCount=$priorSpacedCount
       }
       'candidate_tree_node_bound' {
         $candidateTreeStatus='bounded_prefix'; $candidateTreeFailure='node_bound'; $candidateTreeCountsScope='processed_prefix'
         $candidateApexCount=$priorApexCount; $candidateApexOwnedTabCount=$priorOwnedCount
         $compactTitleTextCount=$priorCompactCount; $spacedTitleTextCount=$priorSpacedCount
       }
       'candidate_repeated_runtime_id' { $candidateTreeFailure='repeated_runtime_id' }
       'candidate_foreign_control' { $candidateTreeFailure='foreign_process' }
       'candidate_foreign_parent' { $candidateTreeFailure='foreign_process' }
       'candidate_parent_bound' { $candidateTreeFailure='invalid_parent' }
       'candidate_repeated_ancestor' { $candidateTreeFailure='invalid_parent' }
     }
     if ($candidateTreeStatus -eq 'unavailable') {
       $candidateApexCount=$null; $candidateApexOwnedTabCount=$null
       $compactTitleTextCount=$null; $spacedTitleTextCount=$null; $candidateNodes=$null
     }
   }
   if ($candidateTreeStatus -eq 'unavailable') {
     $candidateApexCount=$null; $candidateApexOwnedTabCount=$null
     $compactTitleTextCount=$null; $spacedTitleTextCount=$null; $candidateNodes=$null
   }
   $failureStage='candidate_class_read'
   $candidateOwner=[RalphKnownErrorNative]::GetWindow($candidateHwnd,[RalphKnownErrorNative]::GW_OWNER)
   $candidateOwnerPresent=($candidateOwner -ne [IntPtr]::Zero); $candidateOwnerSameProcess=$false
   if ($candidateOwnerPresent) {
     [uint32]$candidateOwnerPid=0; [void][RalphKnownErrorNative]::GetWindowThreadProcessId($candidateOwner,[ref]$candidateOwnerPid)
     $candidateOwnerSameProcess=($candidateOwnerPid -eq $ExpectedProcessId)
   }
   $candidateNativeTitle=Fixed-CandidateTitle $candidateRawTitle
   $nativeClassKind=Fixed-ClassKind $candidateRawNativeClass
   $uiaClassKind=Fixed-ClassKind $candidateRawUiaClass
   $nativeClassToken=if ($nativeClassKind -eq 'other') {Token $candidateRawNativeClass}else{$null}
   $uiaClassToken=if ($uiaClassKind -eq 'other') {Token $candidateRawUiaClass}else{$null}
   $candidateMetadata=[ordered]@{
     window_handle=$CandidateWindowHandle; native_visible=$true; native_process_matches=$true
     native_owner_present=$candidateOwnerPresent; native_owner_same_process=$candidateOwnerSameProcess
     uia_metadata_available=$true; uia_process_matches=$true; uia_window_type_matches=$true; uia_hwnd_matches=$true
     uia_name_empty=($candidateUiaNameLength -eq 0); uia_name_length=$candidateUiaNameLength
     native_title_length=$candidateRawTitle.Length
     native_title_form=$candidateNativeTitle.form
     native_title_boundary=$candidateNativeTitle.boundary
     uia_name_title_form=$candidateUiaTitle.form
     uia_name_title_boundary=$candidateUiaTitle.boundary
     native_class_kind=$nativeClassKind
     native_class_token=$nativeClassToken
     uia_class_kind=$uiaClassKind
     uia_class_token=$uiaClassToken
     apex_copier_tab_count=$candidateApexCount
     apex_copier_tab_with_owning_tab_item_count=$candidateApexOwnedTabCount
     compact_title_text_match_count=$compactTitleTextCount
     spaced_title_text_match_count=$spacedTitleTextCount
     traversed_node_count=$candidateNodes
     tree_probe_status=$candidateTreeStatus
     tree_failure=$candidateTreeFailure
     tree_counts_scope=$candidateTreeCountsScope
   }
   $candidateRecord=[pscustomobject]@{hwnd=$candidateHwnd;element=$candidateElement;runtime_id=$candidateRootRuntime}
 }
 $failureStage='final_identity'
 if ($outputWindows.Count -ne $nativeWindows.Count) { throw 'window_inventory_incomplete' }
 $freshTarget=Get-Process -Id $ExpectedProcessId -ErrorAction Stop
 if ($freshTarget.ProcessName -cne 'NinjaTrader' -or $freshTarget.SessionId -ne $ExpectedSessionId -or
     $freshTarget.StartTime.ToUniversalTime().Ticks.ToString() -cne $ExpectedStartTicks) { throw 'identity_changed' }
 foreach ($check in @($passedRecord,$scopeRecord)) {
   if (-not $check) { continue }
   [uint32]$checkPid=0; [void][RalphKnownErrorNative]::GetWindowThreadProcessId($check.hwnd,[ref]$checkPid)
   if ($checkPid -ne $ExpectedProcessId -or -not [RalphKnownErrorNative]::IsWindowVisible($check.hwnd)) { throw 'root_changed' }
   $freshElement=[System.Windows.Automation.AutomationElement]::FromHandle($check.hwnd)
   if (-not $freshElement -or $freshElement.Current.ProcessId -ne $ExpectedProcessId -or
       [long]([uint32]($freshElement.Current.NativeWindowHandle -band 0xFFFFFFFFL)) -ne (HwndValue $check.hwnd) -or
       [string]$freshElement.Current.Name -cne $check.title) { throw 'root_changed' }
 }
 if ($candidateRecord) {
   [uint32]$candidateFreshPid=0; [void][RalphKnownErrorNative]::GetWindowThreadProcessId($candidateRecord.hwnd,[ref]$candidateFreshPid)
   if ($candidateFreshPid -ne $ExpectedProcessId -or -not [RalphKnownErrorNative]::IsWindow($candidateRecord.hwnd) -or
       -not [RalphKnownErrorNative]::IsWindowVisible($candidateRecord.hwnd)) { throw 'candidate_changed' }
   $freshOwner=[RalphKnownErrorNative]::GetWindow($candidateRecord.hwnd,[RalphKnownErrorNative]::GW_OWNER)
   $freshOwnerPresent=($freshOwner -ne [IntPtr]::Zero); $freshOwnerSameProcess=$false
   if ($freshOwnerPresent) {
     [uint32]$freshOwnerPid=0; [void][RalphKnownErrorNative]::GetWindowThreadProcessId($freshOwner,[ref]$freshOwnerPid)
     $freshOwnerSameProcess=($freshOwnerPid -eq $ExpectedProcessId)
   }
   if ($freshOwnerPresent -ne $candidateMetadata.native_owner_present -or
       $freshOwnerSameProcess -ne $candidateMetadata.native_owner_same_process) { throw 'candidate_changed' }
   $freshCandidate=[System.Windows.Automation.AutomationElement]::FromHandle($candidateRecord.hwnd)
   $freshNativeTitleText=Read-NativeTitle $candidateRecord.hwnd
   $freshNativeTitle=Fixed-CandidateTitle $freshNativeTitleText
   $freshNativeClass=Read-NativeClass $candidateRecord.hwnd; $freshNativeClassKind=Fixed-ClassKind $freshNativeClass
   $freshNativeClassToken=if ($freshNativeClassKind -eq 'other') {Token $freshNativeClass}else{$null}
   $freshUiaName=[string]$freshCandidate.Current.Name
   $freshUiaClass=[string]$freshCandidate.Current.ClassName; $freshUiaClassKind=Fixed-ClassKind $freshUiaClass
   $freshUiaClassToken=if ($freshUiaClassKind -eq 'other') {Token $freshUiaClass}else{$null}
   if (-not $freshCandidate -or $freshCandidate.Current.ProcessId -ne $ExpectedProcessId -or
       $freshCandidate.Current.ControlType -ne [System.Windows.Automation.ControlType]::Window -or
       [long]([uint32]($freshCandidate.Current.NativeWindowHandle -band 0xFFFFFFFFL)) -ne $CandidateWindowHandle -or
       (RuntimeIdKey $freshCandidate) -cne $candidateRecord.runtime_id -or
       $freshNativeTitleText.Length -ne $candidateMetadata.native_title_length -or
       $freshUiaName.Length -ne $candidateMetadata.uia_name_length -or
       (Fixed-CandidateTitle $freshUiaName).form -cne $candidateMetadata.uia_name_title_form -or
       (Fixed-CandidateTitle $freshUiaName).boundary -cne $candidateMetadata.uia_name_title_boundary -or
       $freshNativeTitle.form -cne $candidateMetadata.native_title_form -or
       $freshNativeTitle.boundary -cne $candidateMetadata.native_title_boundary -or
       $freshNativeClassKind -cne $candidateMetadata.native_class_kind -or
       $freshNativeClassToken -cne $candidateMetadata.native_class_token -or
       $freshUiaClassKind -cne $candidateMetadata.uia_class_kind -or
       $freshUiaClassToken -cne $candidateMetadata.uia_class_token) { throw 'candidate_changed' }
 }
 foreach ($check in $records) {
   [uint32]$checkPid=0; [void][RalphKnownErrorNative]::GetWindowThreadProcessId($check.hwnd,[ref]$checkPid)
   if ($checkPid -ne $ExpectedProcessId -or -not [RalphKnownErrorNative]::IsWindowVisible($check.hwnd)) { throw 'window_changed' }
 }
 $failureStage='output'
 $result=[ordered]@{
   version=1; status='bounded_read_only_inspection'; authoritative=$false; complete=$false
   process_id=$ExpectedProcessId; session_id=$ExpectedSessionId; process_start_ticks=$ExpectedStartTicks
   window_handle=$WindowHandle; root_kind=$passedRecord.kind; root_status=$rootStatus
   scope_root_kind=$scopeKind; scope_root_verified=$scopeVerified; root_is_verified=$passedIsScope
   scope_root_hwnd=if($scopeVerified){HwndValue $scopeRecord.hwnd}else{$null}
   scope_root_title_kind=if($scopeVerified){$scopeKind}else{$scopeKind}
   scope_root_title_form=if($scopeVerified){Fixed-TitleForm $scopeRecord.title $scopeKind}elseif($scopeKind -eq 'ambiguous'){'ambiguous'}else{'none'}
   candidate_metadata=$candidateMetadata
   root_enabled=[bool][RalphKnownErrorNative]::IsWindowEnabled([IntPtr]$WindowHandle)
   window_count=$outputWindows.Count; windows=@($outputWindows.ToArray())
   captured_at=(Get-Date).ToUniversalTime().ToString('o')
 }
 $json=ConvertTo-Json -InputObject $result -Depth 6 -Compress
 if ([Text.Encoding]::UTF8.GetByteCount($json) -gt 131072) { throw 'output_bound' }
 [Console]::OutputEncoding=New-Object Text.UTF8Encoding($false); [Console]::Out.Write($json)
} catch {
 $allowedStages=@('initial_identity','window_inventory','error_inspection','candidate_native_identity',
   'candidate_uia_identity','candidate_title_read','candidate_class_read','candidate_tree',
   'candidate_tree_text_bound','candidate_parent','final_identity','output')
 if ($failureStage -notin $allowedStages) { $failureStage='initial_identity' }
 [Console]::Error.Write('known_nt_error_inspection_failed:' + $failureStage)
 exit 1
}
