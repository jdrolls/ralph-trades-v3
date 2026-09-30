# Fixed one-step UI Automation bridge for recorded, bounded copier view navigation.
[CmdletBinding()]
param(
 [Parameter(Mandatory=$true)][ValidateSet('snapshot','select','inspect')][string]$Operation,
 [Parameter(Mandatory=$true)][ValidateRange(1,2147483647)][int]$ExpectedProcessId,
 [Parameter(Mandatory=$true)][ValidateRange(1,2147483647)][int]$ExpectedSessionId,
 [Parameter(Mandatory=$true)][ValidatePattern('^[0-9]{16,19}$')][string]$ExpectedStartTicks,
 [Parameter(Mandatory=$true)][ValidateRange(1,9223372036854775807)][long]$WindowHandle,
 [string]$ParentRuntimeId='', [string]$TargetRuntimeId='', [string]$ExpectedMembershipDigest='',
 [ValidatePattern('^-?[0-9]+(,-?[0-9]+)*$')][string]$ExpectedRootRuntimeId='',
 [ValidatePattern('^-?[0-9]+(,-?[0-9]+)*$')][string]$ExpectedSelectedRuntimeId='',
 [ValidatePattern('^-?[0-9]+(,-?[0-9]+)*$')][string]$OriginalTabRuntimeId='',
 [switch]$RestoreOriginal
)
Set-StrictMode -Version Latest
$ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue'
$script:failureStage='root_identity'
try {
 if (-not [Environment]::UserInteractive -or (Get-Process -Id $PID).SessionId -ne $ExpectedSessionId) { throw 'identity' }
 function Assert-Target {
   $p=Get-Process -Id $ExpectedProcessId -ErrorAction Stop
   if ($p.ProcessName -cne 'NinjaTrader' -or $p.SessionId -ne $ExpectedSessionId -or $p.StartTime.ToUniversalTime().Ticks.ToString() -cne $ExpectedStartTicks) { throw 'identity' }
 }
 function Rid($e) { return [string]::Join(',', [int[]]$e.GetRuntimeId()) }
 function MembershipDigest($items) {
   $ids=@($items|ForEach-Object { Rid $_ })
   $json=ConvertTo-Json -InputObject $ids -Compress
   $sha=[Security.Cryptography.SHA256]::Create()
   return ([BitConverter]::ToString($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($json)))).Replace('-','').ToLowerInvariant()
 }
 function Owned($e) { if (-not $e -or $e.Current.ProcessId -ne $ExpectedProcessId) { throw 'foreign' } }
 Assert-Target
Add-Type -AssemblyName UIAutomationClient; Add-Type -AssemblyName UIAutomationTypes
Add-Type @'
using System;
using System.Runtime.InteropServices;
public static class RalphViewNative {
 [DllImport("user32.dll")] public static extern bool IsWindow(IntPtr hwnd);
 [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr hwnd);
 [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hwnd, out uint pid);
}
'@
 [uint32]$initialWindowPid=0
 [void][RalphViewNative]::GetWindowThreadProcessId([IntPtr]($WindowHandle -band 0xFFFFFFFFL),[ref]$initialWindowPid)
 if ($initialWindowPid -ne $ExpectedProcessId -or
     -not [RalphViewNative]::IsWindow([IntPtr]($WindowHandle -band 0xFFFFFFFFL)) -or
     -not [RalphViewNative]::IsWindowVisible([IntPtr]($WindowHandle -band 0xFFFFFFFFL))) { throw 'window_identity' }
 $root=[System.Windows.Automation.AutomationElement]::FromHandle([IntPtr]($WindowHandle -band 0xFFFFFFFFL))
 if (-not $root -or $root.Current.ProcessId -ne $ExpectedProcessId -or
     $root.Current.ControlType -ne [System.Windows.Automation.ControlType]::Window -or
     [long]([uint32]($root.Current.NativeWindowHandle -band 0xFFFFFFFFL)) -ne [long]($WindowHandle -band 0xFFFFFFFFL)) { throw 'window' }
 if ($ExpectedRootRuntimeId -and (Rid $root) -cne $ExpectedRootRuntimeId) { throw 'root_changed' }
 if ($RestoreOriginal -and ($Operation -cne 'select' -or -not $OriginalTabRuntimeId -or
                           $TargetRuntimeId -cne $OriginalTabRuntimeId)) { throw 'restore_target' }
 $walker=[System.Windows.Automation.TreeWalker]::ControlViewWalker
 $rootRuntimeId=Rid $root
 $windowCondition=New-Object -TypeName System.Windows.Automation.PropertyCondition -ArgumentList @([System.Windows.Automation.AutomationElement]::ControlTypeProperty,[System.Windows.Automation.ControlType]::Window)
 function Assert-SelectionAllowed {
   Assert-Target
   $script:failureStage='root_identity'
   [uint32]$windowProcessId=0
   [void][RalphViewNative]::GetWindowThreadProcessId([IntPtr]($WindowHandle -band 0xFFFFFFFFL),[ref]$windowProcessId)
   if ($windowProcessId -ne $ExpectedProcessId -or
       -not [RalphViewNative]::IsWindow([IntPtr]($WindowHandle -band 0xFFFFFFFFL)) -or
       -not [RalphViewNative]::IsWindowVisible([IntPtr]($WindowHandle -band 0xFFFFFFFFL))) { throw 'root_changed' }
   $liveRoot=[System.Windows.Automation.AutomationElement]::FromHandle([IntPtr]($WindowHandle -band 0xFFFFFFFFL))
   if (-not $liveRoot -or $liveRoot.Current.ProcessId -ne $ExpectedProcessId -or
       $liveRoot.Current.ControlType -ne [System.Windows.Automation.ControlType]::Window -or
       [long]([uint32]($liveRoot.Current.NativeWindowHandle -band 0xFFFFFFFFL)) -ne [long]($WindowHandle -band 0xFFFFFFFFL) -or
       (Rid $liveRoot) -cne $rootRuntimeId) { throw 'root_changed' }
   $rootEnabled=[bool]$liveRoot.Current.IsEnabled
   # Refuse same-process modal windows without closing or dismissing them.
   $script:failureStage='modal'
   $topWindows=[System.Windows.Automation.AutomationElement]::RootElement.FindAll(
       [System.Windows.Automation.TreeScope]::Children,$windowCondition)
   $modalFound=$false
   foreach($candidateWindow in $topWindows) {
     if ($candidateWindow.Current.ProcessId -ne $ExpectedProcessId -or
         (Rid $candidateWindow) -eq (Rid $root)) { continue }
     try {
       if ([bool]$candidateWindow.GetCurrentPattern([System.Windows.Automation.WindowPattern]::Pattern).Current.IsModal) {
         $modalFound=$true
       }
     } catch {
       throw 'modal_probe_failed'
     }
   }
   if (-not $rootEnabled) { throw 'root_disabled' }
   if ($modalFound) { throw 'owned_modal_window' }
   # The modal/window scan may take time; refresh all root and process identity
   # inputs after that scan, immediately before the selection-specific checks.
   $script:failureStage='root_identity'
   Assert-Target
   [uint32]$postModalPid=0
   [void][RalphViewNative]::GetWindowThreadProcessId([IntPtr]($WindowHandle -band 0xFFFFFFFFL),[ref]$postModalPid)
   $postModalRoot=[System.Windows.Automation.AutomationElement]::FromHandle([IntPtr]($WindowHandle -band 0xFFFFFFFFL))
   if ($postModalPid -ne $ExpectedProcessId -or
       -not [RalphViewNative]::IsWindow([IntPtr]($WindowHandle -band 0xFFFFFFFFL)) -or
       -not [RalphViewNative]::IsWindowVisible([IntPtr]($WindowHandle -band 0xFFFFFFFFL)) -or
       -not $postModalRoot -or $postModalRoot.Current.ProcessId -ne $ExpectedProcessId -or
       $postModalRoot.Current.ControlType -ne [System.Windows.Automation.ControlType]::Window -or
       [long]([uint32]($postModalRoot.Current.NativeWindowHandle -band 0xFFFFFFFFL)) -ne [long]($WindowHandle -band 0xFFFFFFFFL) -or
       (Rid $postModalRoot) -cne $rootRuntimeId -or
       ($ExpectedRootRuntimeId -and (Rid $postModalRoot) -cne $ExpectedRootRuntimeId) -or
       -not [bool]$postModalRoot.Current.IsEnabled) { throw 'root_changed' }
   $liveRoot=$postModalRoot
   if ($Operation -eq 'select') {
     $script:failureStage='membership'
     if (-not $ExpectedSelectedRuntimeId -or -not $ParentRuntimeId -or
         -not $ExpectedMembershipDigest) { throw 'selection_precondition' }
     $tabControlCondition=New-Object -TypeName System.Windows.Automation.PropertyCondition -ArgumentList @(
       [System.Windows.Automation.AutomationElement]::ControlTypeProperty,
       [System.Windows.Automation.ControlType]::Tab)
     $pinnedParents=@($liveRoot.FindAll([System.Windows.Automation.TreeScope]::Descendants,$tabControlCondition) |
       Where-Object { (Rid $_) -ceq $ParentRuntimeId })
     if ($pinnedParents.Count -ne 1) { throw 'parent_missing_or_ambiguous' }
     Assert-UnderPinnedRoot $pinnedParents[0]
     $freshChildren=$pinnedParents[0].FindAll([System.Windows.Automation.TreeScope]::Children,$tabCondition)
     if ($freshChildren.Count -lt 1 -or $freshChildren.Count -gt 128) { throw 'tab_bound' }
     $freshIds=@(); $freshSelected=@()
     foreach($freshChild in $freshChildren) {
       Owned $freshChild
       $freshIds+=,(Rid $freshChild)
       try {
         if ([bool]$freshChild.GetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern).Current.IsSelected) {
           $freshSelected+=,$freshChild
         }
       } catch { throw 'selection_pattern' }
     }
     if (@($freshIds|Select-Object -Unique).Count -ne $freshIds.Count -or
         (MembershipDigest $freshChildren) -cne $ExpectedMembershipDigest) { throw 'membership_changed' }
     if ($freshSelected.Count -ne 1 -or (Rid $freshSelected[0]) -cne $ExpectedSelectedRuntimeId) {
       throw 'selection_changed'
     }
     if (-not $RestoreOriginal) {
       $script:failureStage='selected_content'
       $selectedApex=$freshSelected[0].FindAll([System.Windows.Automation.TreeScope]::Descendants,$apexCondition)
       if ($selectedApex.Count -ne 1) { throw 'selected_content_unsupported' }
       Owned $selectedApex[0]
       $selectedOwner=OwningTabItem $selectedApex[0]
       if (-not $selectedOwner -or (Rid $selectedOwner) -cne $ExpectedSelectedRuntimeId) {
         throw 'selected_content_unsupported'
       }
     }
   }
 }
 $apexCondition=New-Object -TypeName System.Windows.Automation.PropertyCondition -ArgumentList @([System.Windows.Automation.AutomationElement]::ClassNameProperty,'ApexCopierTab')
 $tabCondition=New-Object -TypeName System.Windows.Automation.PropertyCondition -ArgumentList @([System.Windows.Automation.AutomationElement]::ControlTypeProperty,[System.Windows.Automation.ControlType]::TabItem)
 $script:failureStage='initial_inventory'
 $apexNodes=$root.FindAll([System.Windows.Automation.TreeScope]::Descendants,$apexCondition)
 if ($apexNodes.Count -gt 128) { throw 'apex_bound' }
 if (-not $ParentRuntimeId -and $apexNodes.Count -ne 1) { throw 'initial_apex_count' }
 function OwningTabItem($element) {
   $cursor=$element
   for ($depth=0; $depth -lt 17 -and $cursor; $depth++) {
     Owned $cursor
     if ($cursor.Current.ControlType -eq [System.Windows.Automation.ControlType]::TabItem) { return $cursor }
     $cursor=$walker.GetParent($cursor)
   }
   return $null
 }
 function Assert-UnderPinnedRoot($element) {
   $cursor=$element
   for ($depth=0; $depth -lt 64 -and $cursor; $depth++) {
     Owned $cursor
     if ((Rid $cursor) -ceq (Rid $root)) { return }
     $cursor=$walker.GetParent($cursor)
   }
   throw 'parent_outside_root'
 }
 $copierGroups=@(); $seenGroups=New-Object 'System.Collections.Generic.HashSet[string]'
 foreach($apexNode in $apexNodes) {
   Owned $apexNode
   $item=OwningTabItem $apexNode
   if (-not $item) { continue }
   $parent=$walker.GetParent($item)
   if (-not $parent -or $parent.Current.ControlType -ne [System.Windows.Automation.ControlType]::Tab) { continue }
   Owned $parent
   $parentId=Rid $parent; $itemId=Rid $item; $groupKey=$parentId + '|' + $itemId
   if (-not $seenGroups.Add($groupKey)) { continue }
   $children=$parent.FindAll([System.Windows.Automation.TreeScope]::Children,$tabCondition)
   if ($children.Count -gt 128) { throw 'tab_bound' }
   $candidate=@($children|Where-Object {(Rid $_) -ceq $itemId})
   if ($candidate.Count -ne 1) { throw 'candidate_membership' }
   $selectedChildren=@()
   foreach($child in $children) { Owned $child; try { if ([bool]$child.GetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern).Current.IsSelected) { $selectedChildren+=,$child } } catch { throw 'selection_pattern' } }
   if ($selectedChildren.Count -eq 1 -and (Rid $selectedChildren[0]) -ceq $itemId) {
     $copierGroups+=,@{selected=$item;parent=$parent;children=$children}
   }
 }
 if ($ParentRuntimeId) {
   $script:failureStage='pinned_parent'
   $pinned=New-Object 'System.Collections.Generic.Dictionary[string,object]'
   $allTabItems=$root.FindAll([System.Windows.Automation.TreeScope]::Descendants,$tabCondition)
   if ($allTabItems.Count -gt 512) { throw 'tab_tree_bound' }
   foreach($candidate in $allTabItems) {
     Owned $candidate
     $candidateParent=$walker.GetParent($candidate)
     if (-not $candidateParent -or $candidateParent.Current.ControlType -ne [System.Windows.Automation.ControlType]::Tab) { continue }
     Owned $candidateParent
     if ((Rid $candidateParent) -ceq $ParentRuntimeId) {
       Assert-UnderPinnedRoot $candidateParent
       $pinned[(Rid $candidateParent)]=$candidateParent
     }
   }
   if ($pinned.Count -ne 1) { throw 'parent_missing_or_ambiguous' }
   $parent=$pinned[$ParentRuntimeId]; $parentId=Rid $parent
 } else {
   if ($copierGroups.Count -ne 1) { throw 'selected_copier_tab' }
   $parent=$copierGroups[0].parent; $parentId=Rid $parent
   Assert-UnderPinnedRoot $parent
 }
 $children=$parent.FindAll([System.Windows.Automation.TreeScope]::Children,$tabCondition)
 if ($children.Count -gt 128) { throw 'tab_bound' }
 $records=@(); $memberElements=@{}
 foreach($item in $children) {
   Owned $item
   $isSelected=$false; try { $isSelected=[bool]$item.GetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern).Current.IsSelected } catch { throw 'selection_pattern' }
   $nested=$item.FindAll([System.Windows.Automation.TreeScope]::Descendants,$apexCondition)
   if ($nested.Count -gt 1) { throw 'copier_ambiguous' }
   $isCopier=$false
   if ($nested.Count -eq 1) {
     Owned $nested[0]
     $owner=OwningTabItem $nested[0]
     if ($owner -and (Rid $owner) -ceq (Rid $item)) { $isCopier=$true }
   }
   $itemId=Rid $item; $memberElements[$itemId]=$item
   $records+=,[ordered]@{id=$itemId;parent=$parentId;selected=$isSelected;copier=$isCopier;
                        classification=$(if($isCopier){'proven_copier'}else{'unclassified'});
                        class_name=[string]$item.Current.ClassName;name=[string]$item.Current.Name}
 }
 $selected=@($records|Where-Object {$_.selected})
 if ($selected.Count -ne 1) { throw 'selected_tab' }
 if (-not $ParentRuntimeId -and -not $selected[0].copier) { throw 'selected_copier_tab' }
 $script:failureStage='membership'
 $members=@($records|Where-Object {$_.parent -ceq $parentId})
 if ($members.Count -lt 1 -or $members.Count -gt 128) { throw 'tab_bound' }
 # Pin stable TabItem membership only; content proof can change when a view realizes.
 $jsonMembers=ConvertTo-Json -InputObject @($members|ForEach-Object {$_.id}) -Compress
 $sha=[Security.Cryptography.SHA256]::Create()
 $membershipDigest=([BitConverter]::ToString($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($jsonMembers)))).Replace('-','').ToLowerInvariant()
 if ($ParentRuntimeId -and $parentId -cne $ParentRuntimeId) { throw 'parent_changed' }
 if ($ExpectedMembershipDigest -and $ExpectedMembershipDigest -cne $membershipDigest) { throw 'membership_changed' }
 if ($Operation -eq 'select') {
   $matches=@($members|Where-Object {$_.id -ceq $TargetRuntimeId})
   if ($matches.Count -ne 1) { throw 'target_membership' }
   if ($selected[0].id -ceq $TargetRuntimeId) { throw 'target_already_selected' }
   if ($RestoreOriginal -and $OriginalTabRuntimeId -cne $TargetRuntimeId) { throw 'restore_target' }
   if (-not $memberElements.ContainsKey($TargetRuntimeId)) { throw 'target_ambiguous' }
   $target=$memberElements[$TargetRuntimeId]
   Owned $target
   Assert-SelectionAllowed
   $script:failureStage='select_dispatch'
   # The sole mutating UI operation: selection of this existing TabItem.
   $target.GetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern).Select()
   $script:failureStage='postselection'
   Assert-Target
   $nowSelected=@(); $watch=[Diagnostics.Stopwatch]::StartNew(); $targetContentProven=$false
   do {
     $nowSelected=@()
     foreach($item in $children) { Owned $item; try { if ([bool]$item.GetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern).Current.IsSelected) { $nowSelected+=,$item } } catch { throw 'selection_verify' } }
     if ($nowSelected.Count -eq 1 -and (Rid $nowSelected[0]) -ceq $TargetRuntimeId) {
       $targetApex=@()
       $targetNested=$nowSelected[0].FindAll([System.Windows.Automation.TreeScope]::Descendants,$apexCondition)
       foreach($apexNode in $targetNested) {
         Owned $apexNode
         $owner=OwningTabItem $apexNode
         if ($owner -and (Rid $owner) -ceq $TargetRuntimeId) { $targetApex+=,$apexNode }
       }
       if ($targetApex.Count -eq 1) { $targetContentProven=$true; break }
     }
     Start-Sleep -Milliseconds 100
   } while ($watch.Elapsed.TotalSeconds -lt 2)
   if ($nowSelected.Count -ne 1 -or (Rid $nowSelected[0]) -ne $TargetRuntimeId) { throw 'selection_verify' }
   # A TabItem whose content does not realize as exactly one owned copier view
   # is returned as unclassified; the Python controller then stops and may
   # restore the original view under the normal custody gate.
 }
 [uint32]$finalWindowPid=0
 [void][RalphViewNative]::GetWindowThreadProcessId([IntPtr]($WindowHandle -band 0xFFFFFFFFL),[ref]$finalWindowPid)
 $rootCheck=[System.Windows.Automation.AutomationElement]::FromHandle([IntPtr]($WindowHandle -band 0xFFFFFFFFL))
 if ($finalWindowPid -ne $ExpectedProcessId -or -not [RalphViewNative]::IsWindow([IntPtr]($WindowHandle -band 0xFFFFFFFFL)) -or
     -not [RalphViewNative]::IsWindowVisible([IntPtr]($WindowHandle -band 0xFFFFFFFFL)) -or
     -not $rootCheck -or $rootCheck.Current.ProcessId -ne $ExpectedProcessId -or
     $rootCheck.Current.ControlType -ne [System.Windows.Automation.ControlType]::Window -or
     [long]([uint32]($rootCheck.Current.NativeWindowHandle -band 0xFFFFFFFFL)) -ne [long]($WindowHandle -band 0xFFFFFFFFL) -or
     (Rid $rootCheck) -cne $rootRuntimeId -or
     ($ExpectedRootRuntimeId -and (Rid $rootCheck) -cne $ExpectedRootRuntimeId)) { throw 'root_changed' }
 Assert-Target
 $script:failureStage='membership'
 $finalTabCondition=New-Object -TypeName System.Windows.Automation.PropertyCondition -ArgumentList @(
   [System.Windows.Automation.AutomationElement]::ControlTypeProperty,
   [System.Windows.Automation.ControlType]::Tab)
 $finalParents=@($rootCheck.FindAll([System.Windows.Automation.TreeScope]::Descendants,$finalTabCondition) |
   Where-Object { (Rid $_) -ceq $parentId })
 if ($finalParents.Count -ne 1) { throw 'parent_missing_or_ambiguous' }
 Assert-UnderPinnedRoot $finalParents[0]
 $finalChildren=$finalParents[0].FindAll([System.Windows.Automation.TreeScope]::Children,$tabCondition)
 if ($finalChildren.Count -lt 1 -or $finalChildren.Count -gt 128 -or
     (MembershipDigest $finalChildren) -cne $membershipDigest) { throw 'membership_changed' }
 $children=$finalChildren
 $freshRecords=@()
 foreach($item in $children) { $isSelected=$false; try {$isSelected=[bool]$item.GetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern).Current.IsSelected} catch {throw 'selection_verify'}; $freshRecords+=,[ordered]@{id=(Rid $item);selected=$isSelected} }
 $freshSelection=@($freshRecords|Where-Object {$_.selected})
 if ($freshSelection.Count -ne 1) { throw 'selection_verify' }
 if ($Operation -eq 'inspect' -and [string]$freshSelection[0].id -cne $TargetRuntimeId) { throw 'inspect_target_not_selected' }
 $hmac=New-Object Security.Cryptography.HMACSHA256
 function Token([string]$v) { if ($v.Length -gt 256) { throw 'text_bound' }; return ([BitConverter]::ToString($hmac.ComputeHash([Text.Encoding]::UTF8.GetBytes($v)))).Replace('-','').ToLowerInvariant() }
 $freshMembers=@()
 foreach($item in $children) {
   Owned $item; $itemId=Rid $item
   $nestedNow=$item.FindAll([System.Windows.Automation.TreeScope]::Descendants,$apexCondition)
   if ($nestedNow.Count -gt 1) { throw 'copier_ambiguous' }
   $isCopier=$false
   if ($nestedNow.Count -eq 1) {
     Owned $nestedNow[0]
     $owner=OwningTabItem $nestedNow[0]
     if ($owner -and (Rid $owner) -ceq $itemId) { $isCopier=$true }
   }
   $freshMembers+=,[ordered]@{runtime_id=$itemId;tab_token=(Token ([string]$item.Current.Name));copier=$isCopier;
      classification=$(if($isCopier){'proven_copier'}else{'unclassified'});class_name=[string]$item.Current.ClassName;
      selected=($itemId -ceq [string]$freshSelection[0].id)}
 }
 $output=[ordered]@{ok=$true;operation=$Operation;process_id=$ExpectedProcessId;session_id=$ExpectedSessionId;start_ticks=$ExpectedStartTicks;window_handle=[long]($WindowHandle -band 0xFFFFFFFFL);root_runtime_id=(Rid $root);parent_runtime_id=$parentId;membership_digest=$membershipDigest;members=@($freshMembers);selected_runtime_id=[string]$freshSelection[0].id;captured_at=[DateTime]::UtcNow.ToString('o')}
 if ($Operation -eq 'inspect') {
   $script:failureStage='observation'
   if (-not $memberElements.ContainsKey($TargetRuntimeId)) { throw 'inspect_target_not_selected' }
   $tab=$memberElements[$TargetRuntimeId]
   $apex=@(); if ([string]$tab.Current.ClassName -ceq 'ApexCopierTab') {$apex+=,$tab}; $nested=$tab.FindAll([System.Windows.Automation.TreeScope]::Descendants,$apexCondition); foreach($n in $nested){Owned $n;$apex+=,$n}
   if ($apex.Count -ne 1) { throw 'apex_scope' }
   $accountCondition=New-Object -TypeName System.Windows.Automation.PropertyCondition -ArgumentList @([System.Windows.Automation.AutomationElement]::AutomationIdProperty,'accountSelector')
   $instrumentCondition=New-Object -TypeName System.Windows.Automation.PropertyCondition -ArgumentList @([System.Windows.Automation.AutomationElement]::AutomationIdProperty,'InstrumentSelector')
   $account=@($apex[0].FindAll([System.Windows.Automation.TreeScope]::Descendants,$accountCondition))
   $instrument=@($apex[0].FindAll([System.Windows.Automation.TreeScope]::Descendants,$instrumentCondition))
   if ($account.Count -ne 1 -or $instrument.Count -ne 1) { throw 'selector_ambiguous' }
   $masterText=''; $masterSelection=@($account[0].GetCurrentPattern([System.Windows.Automation.SelectionPattern]::Pattern).Current.GetSelection())
   if ($masterSelection.Count -gt 1) { throw 'selector_ambiguous' }
   if ($masterSelection.Count -eq 1) { Owned $masterSelection[0]; $masterText=[string]$masterSelection[0].Current.Name }
   $instrumentText=[string]$instrument[0].GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern).Current.Value
   $output.account_token=Token $masterText; $output.instrument_token=Token $instrumentText
   $output.reserved_source_match=($masterText -ceq 'SimRalph-Test')
   # Follower match comes only from actual controls inside the selected copier
   # tab, never from a tab label or account inferred from its name.
   $watch=[Diagnostics.Stopwatch]::StartNew(); $queue=New-Object 'System.Collections.Generic.Queue[object]'; $queue.Enqueue($apex[0]); $seen=New-Object 'System.Collections.Generic.HashSet[string]'; $followerMatch=$false; $nodes=0
   while($queue.Count -gt 0) {
     if ($watch.Elapsed.TotalSeconds -gt 3 -or $nodes -ge 128) { throw 'inspection_bound' }
     $node=$queue.Dequeue(); Owned $node; $rid=Rid $node; if (-not $seen.Add($rid)) { throw 'repeated_element' }; $nodes++
     $label=[string]$node.Current.Name; if ($label -ceq 'SimRalph-147') { $followerMatch=$true }
     try { if ([string]$node.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern).Current.Value -ceq 'SimRalph-147') { $followerMatch=$true } } catch {}
     $child=$walker.GetFirstChild($node); while($child) { Owned $child; $queue.Enqueue($child); if ($queue.Count -gt 128) { throw 'inspection_bound' }; $child=$walker.GetNextSibling($child) }
   }
   $output.reserved_follower_match=$followerMatch
   # Exact reviewed display strings only; unrelated contracts never match by
   # family, month, prefix, or regex.
   $output.reserved_instrument_match=($instrumentText -ceq 'ES 12-26' -or $instrumentText -ceq 'ES DEC26')
   $output.addon_version=$null; $output.addon_version_verified=$false
   $output.schema_header_tokens=@(); $output.filter_state='unknown'
   $output.authoritative_topology=$false; $output.complete=$false
 }
 $json=ConvertTo-Json -InputObject $output -Depth 8 -Compress
 if ([Text.Encoding]::UTF8.GetByteCount($json) -gt 131072) { throw 'output_bound' }
 [Console]::OutputEncoding=New-Object Text.UTF8Encoding($false); [Console]::Out.Write($json)
} catch {
 $allowedStages=@('root_identity','initial_inventory','pinned_parent','membership','modal',
   'selected_content','select_dispatch','postselection','observation')
 if ($script:failureStage -notin $allowedStages) { $script:failureStage='root_identity' }
 [Console]::Error.Write('view_navigation_failed:' + $script:failureStage)
 exit 1
}
