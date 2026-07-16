[CmdletBinding()]
param([string]$OutputPath = "$env:ProgramData\Ralph\NtProvisioning\nt-ui-inspection.json", [switch]$OpenAccountContext, [switch]$DesktopRoot, [string]$LookupAccountName, [switch]$EnumerateAccounts, [switch]$ProbeAccountGrid)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
if (-not [Environment]::UserInteractive) { throw 'UI inspection requires the logged-on interactive desktop session.' }
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
Add-Type -AssemblyName System.Windows.Forms
Add-Type @'
using System.Runtime.InteropServices;
public static class RalphMouse {
  [DllImport("user32.dll")] public static extern bool SetCursorPos(int X, int Y);
  [DllImport("user32.dll")] public static extern void mouse_event(uint flags, uint dx, uint dy, int data, System.UIntPtr extraInfo);
}
'@
$process = Get-Process NinjaTrader -ErrorAction Stop | Where-Object { $_.MainWindowHandle -ne 0 } | Select-Object -First 1
if (-not $process) { throw 'NinjaTrader Control Center is not visible.' }
$root = [System.Windows.Automation.AutomationElement]::FromHandle($process.MainWindowHandle)
if ($DesktopRoot) { $root = [System.Windows.Automation.AutomationElement]::RootElement }
if ($OpenAccountContext) {
    $gridCondition = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::AutomationIdProperty, 'AccountsGrid')
    $grid = $root.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $gridCondition)
    if (-not $grid) { throw 'AccountsGrid was not found.' }
    $cellCondition = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::AutomationIdProperty, 'RecordRow47_Display name')
    $target = $grid.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $cellCondition)
    if (-not $target) { $target = $grid }
    $rect = $target.Current.BoundingRectangle
    if ($rect.Width -le 0 -or $rect.Height -le 0) { throw 'AccountsGrid has no visible bounds.' }
    [RalphMouse]::SetCursorPos([int]($rect.Left + ($rect.Width / 2)), [int]($rect.Top + ($rect.Height / 2))) | Out-Null
        [RalphMouse]::mouse_event(0x0008, 0, 0, 0, [UIntPtr]::Zero)
        [RalphMouse]::mouse_event(0x0010, 0, 0, 0, [UIntPtr]::Zero)
    Start-Sleep -Milliseconds 750
}
if ($LookupAccountName) {
    $gridCondition = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::AutomationIdProperty, 'AccountsGrid')
    $grid = $root.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $gridCondition)
    if (-not $grid) { throw 'AccountsGrid was not found.' }
    $recordsCondition = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::NameProperty, 'Records')
    $records = $grid.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $recordsCondition)
    if (-not $records) { throw 'AccountsGrid Records DataGrid was not found.' }
    $container = $null
    if (-not $records.TryGetCurrentPattern([System.Windows.Automation.ItemContainerPattern]::Pattern, [ref]$container)) { throw 'AccountsGrid Records does not expose ItemContainerPattern.' }
    $item = $container.FindItemByProperty($null, [System.Windows.Automation.AutomationElement]::NameProperty, $LookupAccountName)
    $lookup = [ordered]@{ requested_name = $LookupAccountName; found = [bool]$item }
    if ($item) { $lookup.item_name = $item.Current.Name; $lookup.item_automation_id = $item.Current.AutomationId; $lookup.item_control_type = $item.Current.ControlType.ProgrammaticName }
    [ordered]@{ captured_at = (Get-Date).ToString('o'); process_id = $process.Id; lookup = $lookup } | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $OutputPath -Encoding UTF8
    Write-Output "Wrote $OutputPath with lookup result."
    exit 0
}
if ($EnumerateAccounts) {
    $gridCondition = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::AutomationIdProperty, 'AccountsGrid')
    $grid = $root.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $gridCondition)
    if (-not $grid) { throw 'AccountsGrid was not found.' }
    $recordsCondition = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::NameProperty, 'Records')
    $records = $grid.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $recordsCondition)
    if (-not $records) { throw 'AccountsGrid Records DataGrid was not found.' }
    $container = $null
    if (-not $records.TryGetCurrentPattern([System.Windows.Automation.ItemContainerPattern]::Pattern, [ref]$container)) { throw 'AccountsGrid Records does not expose ItemContainerPattern.' }
    $names = New-Object 'System.Collections.Generic.HashSet[string]'
    $rect = $grid.Current.BoundingRectangle
    if ($rect.Width -le 0 -or $rect.Height -le 0) { throw 'AccountsGrid has no clickable visible bounds.' }
    [RalphMouse]::SetCursorPos([int]($rect.Left + ($rect.Width / 2)), [int]($rect.Top + ($rect.Height / 2))) | Out-Null
    # UIA scroll and SendKeys both prove unreliable against NT's virtualized
    # grid in a scheduled interactive task. Mouse-wheel scrolling on the
    # visible grid is the same input path as an operator and remains bounded.
    [RalphMouse]::mouse_event(0x0800, 0, 0, 1200, [UIntPtr]::Zero)
    Start-Sleep -Milliseconds 400
    $lastPage = $null; $stable = 0
    for ($page = 0; $page -lt 100; $page++) {
        $pageNames = @()
        foreach ($element in $records.FindAll([System.Windows.Automation.TreeScope]::Descendants, [System.Windows.Automation.Condition]::TrueCondition)) {
            if ($element.Current.Name -match '^SimRalph(?:-\d+)?$') { [void]$names.Add($element.Current.Name); $pageNames += $element.Current.Name }
        }
        # Join requires a concrete string array. An empty visible page is a
        # legitimate intermediate state for NT's virtualized grid, not an
        # inspection failure.
        $pageKey = [string]::Join("`n", [string[]]@($pageNames | Sort-Object -Unique))
        if ($pageKey -eq $lastPage) { $stable++; if ($stable -ge 2) { break } } else { $stable = 0; $lastPage = $pageKey }
        [RalphMouse]::mouse_event(0x0800, 0, 0, -360, [UIntPtr]::Zero)
        Start-Sleep -Milliseconds 400
    }
    [ordered]@{ captured_at = (Get-Date).ToString('o'); process_id = $process.Id; enumeration = @{ stable = ($stable -ge 2); simralph_names = @($names | Sort-Object) } } | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $OutputPath -Encoding UTF8
    Write-Output "Wrote $OutputPath with bounded grid enumeration."
    exit 0
}
if ($ProbeAccountGrid) {
    $gridCondition = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::AutomationIdProperty, 'AccountsGrid')
    $grid = $root.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $gridCondition)
    if (-not $grid) { throw 'AccountsGrid was not found.' }
    $recordsCondition = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::NameProperty, 'Records')
    $records = $grid.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $recordsCondition)
    if (-not $records) { throw 'AccountsGrid Records DataGrid was not found.' }
    $gridPattern = $null
    $hasGrid = $records.TryGetCurrentPattern([System.Windows.Automation.GridPattern]::Pattern, [ref]$gridPattern)
    $probe = [ordered]@{ has_grid_pattern = $hasGrid }
    if ($hasGrid) {
        $probe.row_count = $gridPattern.Current.RowCount
        $probe.column_count = $gridPattern.Current.ColumnCount
        $sample = @()
        foreach ($row in @(1, [math]::Max(1, $gridPattern.Current.RowCount - 1))) {
            foreach ($column in @(1, 2)) {
                $cell = $gridPattern.GetItem($row, $column)
                if ($cell) {
                    $sample += @{ row = $row; column = $column; name = $cell.Current.Name; automation_id = $cell.Current.AutomationId; descendants = @($cell.FindAll([System.Windows.Automation.TreeScope]::Descendants, [System.Windows.Automation.Condition]::TrueCondition) | ForEach-Object { $_.Current.Name } | Where-Object { $_ }) }
                } else {
                    $sample += @{ row = $row; column = $column; missing = $true }
                }
            }
        }
        $probe.samples = $sample
    }
    [ordered]@{ captured_at = (Get-Date).ToString('o'); process_id = $process.Id; grid_probe = $probe } | ConvertTo-Json -Depth 7 | Set-Content -LiteralPath $OutputPath -Encoding UTF8
    Write-Output "Wrote $OutputPath with grid probe."
    exit 0
}
$all = $root.FindAll([System.Windows.Automation.TreeScope]::Descendants, [System.Windows.Automation.Condition]::TrueCondition)
$matches = @($all | ForEach-Object {
    $c = $_.Current
    $scroll = $null
    $hasScroll = $_.TryGetCurrentPattern([System.Windows.Automation.ScrollPattern]::Pattern, [ref]$scroll)
    $itemContainer = $null
    $hasItemContainer = $_.TryGetCurrentPattern([System.Windows.Automation.ItemContainerPattern]::Pattern, [ref]$itemContainer)
    if ($c.Name -match 'account|simulat|new|add|control center|records' -or $c.AutomationId -match 'account|simulat|new|add' -or $hasScroll -or $hasItemContainer) {
        $row = [ordered]@{ name = $c.Name; automation_id = $c.AutomationId; control_type = $c.ControlType.ProgrammaticName; class_name = $c.ClassName; has_scroll_pattern = $hasScroll; has_item_container_pattern = $hasItemContainer }
        if ($hasScroll) { $row.scroll = @{ horizontal_percent = $scroll.Current.HorizontalScrollPercent; horizontal_view_size = $scroll.Current.HorizontalViewSize; vertical_percent = $scroll.Current.VerticalScrollPercent; vertical_view_size = $scroll.Current.VerticalViewSize } }
        $row
    }
})
[ordered]@{ captured_at = (Get-Date).ToString('o'); process_id = $process.Id; matches = $matches } | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $OutputPath -Encoding UTF8
Write-Output "Wrote $OutputPath with $($matches.Count) matching UI elements."
