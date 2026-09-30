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
 function Walk-Raw-Bounded($start, [int]$limit) {
   $q=New-Object 'System.Collections.Generic.Queue[object]'
   $q.Enqueue([pscustomobject]@{element=$start;parent_index=$null;depth=0})
   $seen=@{}; $items=New-Object 'System.Collections.Generic.List[object]'
   while ($q.Count -gt 0) {
     if ($items.Count -ge $limit) { throw 'raw_bound' }
     $entry=$q.Dequeue(); $e=$entry.element; Assert-Owned $e
     $id=[string]::Join(',', [int[]]$e.GetRuntimeId())
     if ($seen.ContainsKey($id)) { throw 'raw_repeat' }
     $seen[$id]=$true
     $index=$items.Count
     $items.Add([pscustomobject]@{element=$e;parent_index=$entry.parent_index;depth=$entry.depth})
     $c=$rawWalker.GetFirstChild($e)
     while ($c) {
       if (($items.Count + $q.Count) -ge $limit) { throw 'raw_bound' }
       $q.Enqueue([pscustomobject]@{element=$c;parent_index=$index;depth=($entry.depth + 1)})
       $c=$rawWalker.GetNextSibling($c)
     }
   }
   return ,$items
 }
 function Safe-Control-Type($e) {
   $name=[string]$e.Current.ControlType.ProgrammaticName
   switch ($name) {
     'ControlType.Window' {'Window'; return}
     'ControlType.Pane' {'Pane'; return}
     'ControlType.Custom' {'Custom'; return}
     'ControlType.Button' {'Button'; return}
     'ControlType.CheckBox' {'CheckBox'; return}
     'ControlType.RadioButton' {'RadioButton'; return}
     'ControlType.Text' {'Text'; return}
     'ControlType.Edit' {'Edit'; return}
     'ControlType.ComboBox' {'ComboBox'; return}
     'ControlType.Tab' {'Tab'; return}
     'ControlType.TabItem' {'TabItem'; return}
     'ControlType.Group' {'Group'; return}
     'ControlType.DataGrid' {'DataGrid'; return}
     'ControlType.DataItem' {'DataItem'; return}
     'ControlType.Row' {'Row'; return}
     'ControlType.Table' {'Table'; return}
     'ControlType.Header' {'Header'; return}
     'ControlType.HeaderItem' {'HeaderItem'; return}
     'ControlType.List' {'List'; return}
     'ControlType.ListItem' {'ListItem'; return}
     'ControlType.Tree' {'Tree'; return}
     'ControlType.TreeItem' {'TreeItem'; return}
     'ControlType.Menu' {'Menu'; return}
     'ControlType.MenuItem' {'MenuItem'; return}
     'ControlType.ToolBar' {'ToolBar'; return}
     'ControlType.ScrollBar' {'ScrollBar'; return}
     'ControlType.Separator' {'Separator'; return}
     'ControlType.Image' {'Image'; return}
     'ControlType.Hyperlink' {'Hyperlink'; return}
     'ControlType.Document' {'Document'; return}
     default {'Other'; return}
   }
 }
 function Safe-Patterns($e) {
   $safe=New-Object 'System.Collections.Generic.List[string]'
   foreach ($p in $e.GetSupportedPatterns()) {
     $label=$null
     switch ([string]$p.ProgrammaticName) {
       'InvokePatternIdentifiers.Pattern' {$label='Invoke'}
       'TogglePatternIdentifiers.Pattern' {$label='Toggle'}
       'SelectionPatternIdentifiers.Pattern' {$label='Selection'}
       'SelectionItemPatternIdentifiers.Pattern' {$label='SelectionItem'}
       'ValuePatternIdentifiers.Pattern' {$label='Value'}
       'RangeValuePatternIdentifiers.Pattern' {$label='RangeValue'}
       'TextPatternIdentifiers.Pattern' {$label='Text'}
       'LegacyIAccessiblePatternIdentifiers.Pattern' {$label='LegacyIAccessible'}
       'ExpandCollapsePatternIdentifiers.Pattern' {$label='ExpandCollapse'}
       'GridPatternIdentifiers.Pattern' {$label='Grid'}
       'GridItemPatternIdentifiers.Pattern' {$label='GridItem'}
       'TablePatternIdentifiers.Pattern' {$label='Table'}
       'TableItemPatternIdentifiers.Pattern' {$label='TableItem'}
       'ScrollPatternIdentifiers.Pattern' {$label='Scroll'}
       'ScrollItemPatternIdentifiers.Pattern' {$label='ScrollItem'}
       'WindowPatternIdentifiers.Pattern' {$label='Window'}
     }
     if ($label -and -not $safe.Contains($label)) { $safe.Add($label) }
   }
   return $safe.ToArray()
 }
 function Raw-Meta($entry) {
   $e=$entry.element; $name=[string]$e.Current.Name
   $value=$null
   try { $value=$e.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern).Current.Value } catch {}
   $class=[string]$e.Current.ClassName; $aid=[string]$e.Current.AutomationId
   $className=$null; $classToken=$null
   if ($class -and $allowedClasses -contains $class) { $className=$class }
   elseif ($class) { $classToken=Token $class }
   $automationId=$null; $automationIdToken=$null
   if ($aid -and $allowedAutomationIds -contains $aid) { $automationId=$aid }
   elseif ($aid) { $automationIdToken=Token $aid }
   $valueText=if ($null -eq $value) {''} else {[string]$value}
   $knownTexts=@($name,$valueText)
   $state=$null; if ($knownTexts -ccontains 'ON') {$state='ON'} elseif ($knownTexts -ccontains 'OFF') {$state='OFF'}
   $nameKind='other'
   if ($name.Length -eq 0) {$nameKind='empty'}
   elseif ([string]::IsNullOrWhiteSpace($name)) {$nameKind='whitespace_only'}
   elseif ($name -ceq 'ON') {$nameKind='exact_on'}
   elseif ($name -ceq 'OFF') {$nameKind='exact_off'}
   elseif ($name.Trim() -ceq 'ON') {$nameKind='space_padded_on'}
   elseif ($name.Trim() -ceq 'OFF') {$nameKind='space_padded_off'}
   $es=$false; foreach ($candidateText in $knownTexts) { if ($candidateText -match '^ES(?:[ -].*)?$') { $es=$true } }
   $knownMarker=$null
   if ($knownTexts -ccontains 'SimRalph-Test') {$knownMarker='reserved_master'}
   elseif ($knownTexts -ccontains 'SimRalph-147') {$knownMarker='reserved_follower'}
   elseif ($es) {$knownMarker='es_instrument'}
   [ordered]@{
     parent_index=$entry.parent_index; depth=[int]$entry.depth
     control_type=(Safe-Control-Type $e); class_name=$className; class_token=$classToken
     automation_id=$automationId; automation_id_token=$automationIdToken
     name_token=(Token $name); value_token=if ($null -eq $value) {$null} else {Token ([string]$value)}
     known_marker=$knownMarker; safe_name_kind=$nameKind
     state=$state; patterns=@(Safe-Patterns $e)
   }
 }
 function Tab-Meta($e) {
   $name=[string]$e.Current.Name; $class=[string]$e.Current.ClassName; $aid=[string]$e.Current.AutomationId
   $className=$null; $classToken=$null
   if ($class -and $allowedClasses -contains $class) {$className=$class} elseif ($class) {$classToken=Token $class}
   $automationId=$null; $automationIdToken=$null
   if ($aid -and $allowedAutomationIds -contains $aid) {$automationId=$aid} elseif ($aid) {$automationIdToken=Token $aid}
   $selected=$null; $selectionAvailable=$false
   try {$selected=[bool]$e.GetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern).Current.IsSelected; $selectionAvailable=$true} catch {}
   [ordered]@{name_token=(Token $name);control_type=(Safe-Control-Type $e);class_name=$className;class_token=$classToken;
     automation_id=$automationId;automation_id_token=$automationIdToken;selection_pattern_available=$selectionAvailable;
     selected=$selected;patterns=@(Safe-Patterns $e)}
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
 $tabInventory=@(); foreach ($tabItem in $tabItems) { Assert-Owned $tabItem; $tabInventory += Tab-Meta $tabItem }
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
 try { $sel=@($account.GetCurrentPattern([System.Windows.Automation.SelectionPattern]::Pattern).Current.GetSelection()); $masterCount=$sel.Count; if ($sel.Count -eq 1) { Assert-Owned $sel[0]; $selectedMasterName=[string]$sel[0].Current.Name; $master=Token $selectedMasterName; $masterExact=($selectedMasterName -ceq 'SimRalph-Test') } } catch { throw 'selector_account' }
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
 $failureStage='raw_view_capture'
 $rawWalker=[System.Windows.Automation.TreeWalker]::RawViewWalker
 $rawEntries=Walk-Raw-Bounded $scroll 256
 $rawView=@(); foreach ($entry in $rawEntries) { $rawView += Raw-Meta $entry }
 $failureStage='identity_revalidation'
 Assert-Target
 if ($root.Current.NativeWindowHandle -ne $WindowHandle) { throw 'window' }
 $failureStage='serialization'
 $instrumentText=[string]$instrument
 $instrumentEs=$instrumentText -match '^ES(?:[ -].*)?$'
 $rawMasterCount=@($rawView | Where-Object {$_.known_marker -ceq 'reserved_master'}).Count
 $rawFollowerCount=@($rawView | Where-Object {$_.known_marker -ceq 'reserved_follower'}).Count
 $rawEsCount=@($rawView | Where-Object {$_.known_marker -ceq 'es_instrument'}).Count
 $rawOnCount=@($rawView | Where-Object {$_.state -ceq 'ON'}).Count
 $rawOffCount=@($rawView | Where-Object {$_.state -ceq 'OFF'}).Count
 $routeDiagnostic=[ordered]@{version=1;status='bounded_diagnostic_only';authoritative_route=$false;complete=$false;reserved_master_selected=[bool]$masterExact;es_instrument_selected=[bool]$instrumentEs;reserved_follower_label_count=[int]$followerLabelCount;on_state_count=[int]$onStateCount;off_state_count=[int]$offStateCount;raw_reserved_master_label_count=[int]$rawMasterCount;raw_reserved_follower_label_count=[int]$rawFollowerCount;raw_es_instrument_label_count=[int]$rawEsCount;raw_on_state_count=[int]$rawOnCount;raw_off_state_count=[int]$rawOffCount}
 $out=[ordered]@{version=1;status='scoped_discovery';authoritative_topology=$false;complete=$false;process_id=$ExpectedProcessId;session_id=$ExpectedSessionId;process_start_ticks=$ExpectedStartTicks;window_handle=$WindowHandle;selected_tab_class='ApexCopierTab';master_selection_count=$masterCount;master_selection_token=$master;instrument_token=if ($null -eq $instrument) {$null} else {Token $instrument};rows=@($rows);raw_view=@($rawView);tab_inventory=@($tabInventory);reserved_route_diagnostic=$routeDiagnostic;captured_at=[DateTime]::UtcNow.ToString('o')}
 $json=$out|ConvertTo-Json -Depth 8 -Compress; if ([Text.Encoding]::UTF8.GetByteCount($json) -gt 131072) { throw 'output' }; [Console]::Out.Write($json)
 $hmac.Dispose()
} catch { [Console]::Error.Write('scoped_copier_failure:' + $failureStage); exit 1 }
