# Attended, read-only scoped copier discovery. It never invokes, toggles,
# selects, scrolls, focuses, edits, or writes NinjaTrader state.
[CmdletBinding()]
param(
 [Parameter(Mandatory=$true)][ValidateRange(1,2147483647)][int]$ExpectedProcessId,
 [Parameter(Mandatory=$true)][ValidateRange(1,2147483647)][int]$ExpectedSessionId,
 [Parameter(Mandatory=$true)][ValidatePattern('^[0-9]{16,19}$')][string]$ExpectedStartTicks,
 [Parameter(Mandatory=$true)][ValidateRange(1,9223372036854775807)][long]$WindowHandle
)
Set-StrictMode -Version Latest
$ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue'
$failureStage='identity'
try {
 if (-not [Environment]::UserInteractive -or (Get-Process -Id $PID).SessionId -ne $ExpectedSessionId) { throw 'identity' }
 function Assert-Target {
   $p=Get-Process -Id $ExpectedProcessId -ErrorAction Stop
   if ($p.ProcessName -cne 'NinjaTrader' -or $p.SessionId -ne $ExpectedSessionId -or
       $p.StartTime.ToUniversalTime().Ticks.ToString() -cne $ExpectedStartTicks) { throw 'identity' }
 }
 function Normalize-Hwnd([long]$value) {
   return [long]([uint32]($value -band 0xFFFFFFFFL))
 }
 $WindowHandle=Normalize-Hwnd $WindowHandle
 Assert-Target
 $failureStage='automation_init'
 Add-Type -AssemblyName UIAutomationClient
 Add-Type -AssemblyName UIAutomationTypes
 $failureStage='window_binding'
 try { $root=[System.Windows.Automation.AutomationElement]::FromHandle([IntPtr]$WindowHandle) }
 catch { $failureStage='window_fromhandle_error'; throw }
 if (-not $root) { $failureStage='window_root_missing'; throw 'window' }
 try {
   $rootProcessId=[int]$root.Current.ProcessId
   $rootControlType=$root.Current.ControlType
 } catch { $failureStage='window_provider_read_error'; throw }
 if ($rootProcessId -ne $ExpectedProcessId) { $failureStage='window_process_mismatch'; throw 'window' }
 if ($rootControlType -ne [System.Windows.Automation.ControlType]::Window) {
   if ($rootControlType -eq [System.Windows.Automation.ControlType]::Pane) { $failureStage='window_control_type_pane' }
   elseif ($rootControlType -eq [System.Windows.Automation.ControlType]::Custom) { $failureStage='window_control_type_custom' }
   else { $failureStage='window_control_type_other' }
   throw 'window'
 }
 $hmac=New-Object System.Security.Cryptography.HMACSHA256
 $safeId='^[A-Za-z_#][A-Za-z0-9_.:#-]{0,127}$'
 $allowedClasses=@('ApexCopierTab','ScrollViewer','Text','Grid','TabItem','Tab','DataGrid','DataGridRow','Button','ComboBox','ListView','ListBox','ContentPresenter','Border')
 $allowedAutomationIds=@('accountSelector','InstrumentSelector')
 function Token([string]$v) { if ($v.Length -gt 256) { throw 'bound' }; return ([BitConverter]::ToString($hmac.ComputeHash([Text.Encoding]::UTF8.GetBytes($v)))).Replace('-','').ToLowerInvariant() }
 function Meta($e) {
   if ($e.Current.ProcessId -ne $ExpectedProcessId) { throw 'foreign' }
   $r=$e.Current.BoundingRectangle
   $b=@([double]$r.X,[double]$r.Y,[double]$r.Width,[double]$r.Height)
   if ($b | Where-Object { [double]::IsNaN($_) -or [double]::IsInfinity($_) }) { throw 'bounds' }
   $bounds=$null
   if (-not $e.Current.IsOffscreen -and $b[2] -gt 0 -and $b[3] -gt 0) {
     if ($b[0] -lt -10000 -or $b[0] -gt 10000 -or $b[1] -lt -10000 -or $b[1] -gt 10000 -or $b[2] -gt 10000 -or $b[3] -gt 10000) { throw 'bounds' }
     $bounds=[ordered]@{x=$b[0];y=$b[1];width=$b[2];height=$b[3]}
   }
   $class=$e.Current.ClassName; $aid=$e.Current.AutomationId
   if ($class -and ($class -notmatch $safeId -or $allowedClasses -notcontains $class)) { $class=$null }
   if ($aid -and ($aid -notmatch $safeId -or $allowedAutomationIds -notcontains $aid)) { $aid=$null }
   [ordered]@{control_type=$e.Current.ControlType.ProgrammaticName; class_name=$class;
     automation_id=$aid; name_token=Token ([string]$e.Current.Name); bounds=$bounds; enabled=[bool]$e.Current.IsEnabled;
     offscreen=[bool]$e.Current.IsOffscreen; patterns=@($e.GetSupportedPatterns()|ForEach-Object {$_.ProgrammaticName})}
 }
 function Optional-Id {
   param([string]$value,[string[]]$Allowed)
   if ([string]::IsNullOrEmpty($value) -or $value -notmatch $safeId -or $Allowed -notcontains $value) { return $null }
   return $value
 }
 function Assert-Owned($e) {
   if (-not $e -or $e.Current.ProcessId -ne $ExpectedProcessId) { throw 'foreign' }
 }
 function Walk-Bounded($start, [int]$limit) {
   $q=New-Object 'System.Collections.Generic.Queue[object]'; $q.Enqueue($start)
   $seen=@{}; $items=New-Object 'System.Collections.Generic.List[object]'
   while ($q.Count -gt 0) {
     if ($items.Count -ge $limit) { throw 'bound' }
     $e=$q.Dequeue(); Assert-Owned $e
     $id=[string]::Join(',', [int[]]$e.GetRuntimeId())
     if ($seen.ContainsKey($id)) { throw 'repeat' }
     $seen[$id]=$true; $items.Add($e)
     $c=$walker.GetFirstChild($e)
     while ($c) { $q.Enqueue($c); $c=$walker.GetNextSibling($c) }
   }
   return ,$items
 }
 $walker=[System.Windows.Automation.TreeWalker]::ControlViewWalker
 $failureStage='tab_discovery'
 $tabItemCondition=New-Object -TypeName System.Windows.Automation.PropertyCondition -ArgumentList @(
   [System.Windows.Automation.AutomationElement]::ControlTypeProperty,
   [System.Windows.Automation.ControlType]::TabItem)
 $apexCondition=New-Object -TypeName System.Windows.Automation.PropertyCondition -ArgumentList @(
   [System.Windows.Automation.AutomationElement]::ClassNameProperty, 'ApexCopierTab')
 $scrollCondition=New-Object -TypeName System.Windows.Automation.PropertyCondition -ArgumentList @(
   [System.Windows.Automation.AutomationElement]::ClassNameProperty, 'ScrollViewer')
 $accountCondition=New-Object -TypeName System.Windows.Automation.PropertyCondition -ArgumentList @(
   [System.Windows.Automation.AutomationElement]::AutomationIdProperty, 'accountSelector')
 $instrumentCondition=New-Object -TypeName System.Windows.Automation.PropertyCondition -ArgumentList @(
   [System.Windows.Automation.AutomationElement]::AutomationIdProperty, 'InstrumentSelector')
 $tabItems=$root.FindAll([System.Windows.Automation.TreeScope]::Descendants, $tabItemCondition)
 if ($tabItems.Count -gt 128) { throw 'tab_bound' }
 $copierTabs=@()
 foreach ($candidate in $tabItems) {
   Assert-Owned $candidate
   $parent=$walker.GetParent($candidate)
   if (-not $parent -or $parent.Current.ControlType -ne [System.Windows.Automation.ControlType]::Tab) { continue }
   Assert-Owned $parent
   try { $candidateSelected=$candidate.GetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern).Current.IsSelected } catch { $candidateSelected=$false }
   if (-not $candidateSelected) { continue }
   $siblings=$parent.FindAll([System.Windows.Automation.TreeScope]::Children, $tabItemCondition)
   if ($siblings.Count -gt 128) { throw 'tab_bound' }
   $groupSelected=@()
   foreach ($sibling in $siblings) {
     Assert-Owned $sibling
     try { $isSelected=$sibling.GetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern).Current.IsSelected } catch { $isSelected=$false }
     if ($isSelected) { $groupSelected += $sibling }
   }
   if ($groupSelected.Count -ne 1) { throw 'selected_tab' }
   $groupId=[string]::Join(',', [int[]]$groupSelected[0].GetRuntimeId())
   $candidateId=[string]::Join(',', [int[]]$candidate.GetRuntimeId())
   if ($groupId -cne $candidateId) { continue }
   $candidateApex=@()
   if ([string]$candidate.Current.ClassName -ceq 'ApexCopierTab') { $candidateApex += $candidate }
   $nestedApex=$candidate.FindAll([System.Windows.Automation.TreeScope]::Descendants, $apexCondition)
   foreach ($apexCandidate in $nestedApex) { Assert-Owned $apexCandidate; $candidateApex += $apexCandidate }
   if ($candidateApex.Count -gt 8) { throw 'apex_bound' }
   if ($candidateApex.Count -gt 1) { throw 'apex_tab' }
   if ($candidateApex.Count -eq 1) { $copierTabs += [ordered]@{tab=$candidate;apex=$candidateApex[0]} }
 }
 if ($copierTabs.Count -ne 1) { throw 'selected_tab' }
 $tab=$copierTabs[0].tab; $apex=@($copierTabs[0].apex)
 $failureStage='scope_discovery'
 $scrollMatches=$apex[0].FindAll([System.Windows.Automation.TreeScope]::Descendants, $scrollCondition)
 if ($scrollMatches.Count -gt 8) { throw 'scroll_bound' }
 foreach ($match in $scrollMatches) { Assert-Owned $match }
 if ($scrollMatches.Count -ne 1) { throw 'scroll_view' }
 $scroll=$scrollMatches[0]
 $master=$null; $masterExact=$false; $masterCount=0; $instrument=$null
 $accountMatches=$apex[0].FindAll([System.Windows.Automation.TreeScope]::Descendants, $accountCondition)
 if ($accountMatches.Count -ne 1) { throw 'selector_ambiguity' }
 $failureStage='account_selector'
 $account=$accountMatches[0]; Assert-Owned $account
 try { $sel=@($account.GetCurrentPattern([System.Windows.Automation.SelectionPattern]::Pattern).Current.GetSelection()); $masterCount=$sel.Count; if ($sel.Count -eq 1) { Assert-Owned $sel[0]; $selectedMasterName=[string]$sel[0].Current.Name; $master=Token $selectedMasterName; $masterExact=($selectedMasterName -ceq 'SimRalph-test') } } catch { throw 'selector_account' }
 $instrumentMatches=$apex[0].FindAll([System.Windows.Automation.TreeScope]::Descendants, $instrumentCondition)
 if ($instrumentMatches.Count -ne 1) { throw 'selector_ambiguity' }
 $failureStage='instrument_selector'
 $instrumentNode=$instrumentMatches[0]; Assert-Owned $instrumentNode
 try { $instrument=$instrumentNode.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern).Current.Value } catch { throw 'selector_instrument' }
 $failureStage='row_capture'
 $rows=@(); $rowItems=Walk-Bounded $scroll 96
 $followerLabelCount=0; $onStateCount=0; $offStateCount=0
 foreach ($c in $rowItems) {
   if ($c -eq $scroll) { continue }
   if ($rows.Count -ge 96) { throw 'bound' }
   $label=[string]$c.Current.Name; $state=$null; if ($label -ceq 'ON' -or $label -ceq 'OFF') { $state=$label }
   if ($label -ceq 'SimRalph-147') { $followerLabelCount++ }
   if ($state -ceq 'ON') { $onStateCount++ }
   if ($state -ceq 'OFF') { $offStateCount++ }
   $value=$null; try { $value=$c.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern).Current.Value } catch {}
   $class=Optional-Id ([string]$c.Current.ClassName) $allowedClasses; $aid=Optional-Id ([string]$c.Current.AutomationId) $allowedAutomationIds
   $r=$c.Current.BoundingRectangle; $b=@([double]$r.X,[double]$r.Y,[double]$r.Width,[double]$r.Height); $bounds=$null
   if (-not $c.Current.IsOffscreen -and $b[2] -gt 0 -and $b[3] -gt 0) { if ($b[0] -lt -10000 -or $b[0] -gt 10000 -or $b[1] -lt -10000 -or $b[1] -gt 10000 -or $b[2] -gt 10000 -or $b[3] -gt 10000) { throw 'bounds' }; $bounds=[ordered]@{x=$b[0];y=$b[1];width=$b[2];height=$b[3]} }
   $rows += [ordered]@{name_token=(Token $label); state=$state; class_name=$class; automation_id=$aid; value_token=if ($null -eq $value) {$null} else {Token $value}; bounds=$bounds}
 }
 $failureStage='identity_revalidation'
 Assert-Target
 if ($root.Current.NativeWindowHandle -ne $WindowHandle) { throw 'window' }
 $failureStage='serialization'
 $instrumentText=[string]$instrument
 $instrumentEs=$instrumentText -match '^ES(?:[ -].*)?$'
 $routeDiagnostic=[ordered]@{version=1;status='bounded_diagnostic_only';authoritative_route=$false;complete=$false;reserved_master_selected=[bool]$masterExact;es_instrument_selected=[bool]$instrumentEs;reserved_follower_label_count=[int]$followerLabelCount;on_state_count=[int]$onStateCount;off_state_count=[int]$offStateCount}
 $out=[ordered]@{version=1;status='scoped_discovery';authoritative_topology=$false;complete=$false;process_id=$ExpectedProcessId;session_id=$ExpectedSessionId;process_start_ticks=$ExpectedStartTicks;window_handle=$WindowHandle;selected_tab_class='ApexCopierTab';master_selection_count=$masterCount;master_selection_token=$master;instrument_token=if ($null -eq $instrument) {$null} else {Token $instrument};rows=@($rows);reserved_route_diagnostic=$routeDiagnostic;captured_at=[DateTime]::UtcNow.ToString('o')}
 $json=$out|ConvertTo-Json -Depth 8 -Compress; if ([Text.Encoding]::UTF8.GetByteCount($json) -gt 131072) { throw 'output' }; [Console]::Out.Write($json)
 $hmac.Dispose()
} catch { [Console]::Error.Write('scoped_copier_failure:' + $failureStage); exit 1 }
