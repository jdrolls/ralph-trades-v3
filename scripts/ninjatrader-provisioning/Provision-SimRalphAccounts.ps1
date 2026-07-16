<#
Creates a bounded SimRalph-N range through NinjaTrader's visible UI only.

This is deliberately an interactive-desktop script. It never reads or writes
NinjaTrader.sqlite, calls Account.DbAdd(), uses undocumented NinjaTrader
assemblies, or uses order-entry controls. A
Scheduled Task using InteractiveToken is the only supported remote launcher.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][ValidateRange(1, 600)][int]$From,
    [Parameter(Mandatory = $true)][ValidateRange(1, 600)][int]$To,
    [ValidateRange(1, 50)][int]$BatchSize = 5,
    [switch]$DryRun,
    [string]$StateDirectory = "$env:ProgramData\Ralph\NtProvisioning",
    [string]$DefaultsPath = "$PSScriptRoot\simulation-defaults.json"
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

if ($From -gt $To) { throw '--From must not exceed --To.' }
if (($To - $From + 1) -gt $BatchSize) { throw 'Requested range width must not exceed --BatchSize.' }
if ([Environment]::UserInteractive -ne $true) {
    throw 'Refusing to run outside an interactive Windows session. Trigger the RalphNtSimProvision task only while the operator is logged on.'
}
if (-not (Test-Path -LiteralPath $DefaultsPath)) { throw "Simulation defaults file not found: $DefaultsPath" }

Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
Add-Type -AssemblyName System.Windows.Forms
Add-Type @'
using System;
using System.Runtime.InteropServices;
public static class RalphNtMouse {
  [DllImport("user32.dll")] public static extern bool SetCursorPos(int X, int Y);
  [DllImport("user32.dll")] public static extern void mouse_event(uint flags, uint dx, uint dy, uint data, UIntPtr extraInfo);
}
'@

$reservedNames = @('SimRalph-test')
$checkpointPath = Join-Path $StateDirectory 'checkpoint.json'
$resultPath = Join-Path $StateDirectory ("result-{0:yyyyMMdd-HHmmss}.json" -f (Get-Date))
$failureDir = Join-Path $StateDirectory 'failures'
New-Item -ItemType Directory -Force -Path $StateDirectory, $failureDir | Out-Null

function Write-JsonAtomic([string]$Path, [object]$Value) {
    $tmp = "$Path.tmp"
    $Value | ConvertTo-Json -Depth 10 | Set-Content -LiteralPath $tmp -Encoding UTF8
    Move-Item -LiteralPath $tmp -Destination $Path -Force
}

function Save-Screenshot([string]$Reason) {
    try {
        $file = Join-Path $failureDir ("failure-{0:yyyyMMdd-HHmmss}-{1}.png" -f (Get-Date), ($Reason -replace '[^a-zA-Z0-9_-]', '_'))
        $bounds = [System.Windows.Forms.Screen]::PrimaryScreen.Bounds
        $bitmap = New-Object Drawing.Bitmap $bounds.Width, $bounds.Height
        $graphics = [Drawing.Graphics]::FromImage($bitmap)
        $graphics.CopyFromScreen($bounds.Location, [Drawing.Point]::Empty, $bounds.Size)
        $bitmap.Save($file, [Drawing.Imaging.ImageFormat]::Png)
        $graphics.Dispose(); $bitmap.Dispose()
        return $file
    } catch {
        return $null
    }
}

function Fail-Closed([string]$Message) {
    $screenshot = Save-Screenshot $Message
    $script:result.status = 'failed'
    $script:result.failure = @{ message = $Message; screenshot = $screenshot; at = (Get-Date).ToString('o') }
    Write-JsonAtomic $resultPath $script:result
    throw "$Message Screenshot: $screenshot"
}

function Get-NinjaTraderWindow {
    $process = Get-Process NinjaTrader -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowHandle -ne 0 } | Select-Object -First 1
    if (-not $process) { Fail-Closed 'NinjaTrader Control Center is not running or has no visible desktop window.' }
    return [System.Windows.Automation.AutomationElement]::FromHandle($process.MainWindowHandle)
}

function Find-Ui([System.Windows.Automation.AutomationElement]$Root, [string]$Name, [int]$Seconds = 10) {
    $end = (Get-Date).AddSeconds($Seconds)
    do {
        $condition = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::NameProperty, $Name)
        $found = $Root.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $condition)
        if (-not $found) {
            # WPF context menus are top-level popups, not descendants of the
            # Control Center window that opened them.
            $found = [System.Windows.Automation.AutomationElement]::RootElement.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $condition)
        }
        if ($found) { return $found }
        Start-Sleep -Milliseconds 250
    } while ((Get-Date) -lt $end)
    return $null
}

function Find-Window([System.Windows.Automation.AutomationElement]$Root, [string]$Name, [int]$Seconds = 10) {
    $end = (Get-Date).AddSeconds($Seconds)
    do {
        $byName = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::NameProperty, $Name)
        $byWindow = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::Window)
        $found = $Root.FindFirst([System.Windows.Automation.TreeScope]::Descendants, (New-Object System.Windows.Automation.AndCondition($byName, $byWindow)))
        if (-not $found) { $found = [System.Windows.Automation.AutomationElement]::RootElement.FindFirst([System.Windows.Automation.TreeScope]::Descendants, (New-Object System.Windows.Automation.AndCondition($byName, $byWindow))) }
        if ($found) { return $found }
        Start-Sleep -Milliseconds 250
    } while ((Get-Date) -lt $end)
    return $null
}

function Invoke-Ui([System.Windows.Automation.AutomationElement]$Element, [string]$Description) {
    $pattern = $null
    if ($Element.TryGetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern, [ref]$pattern)) { $pattern.Invoke(); return }
    if ($Element.TryGetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern, [ref]$pattern)) { $pattern.Select(); return }
    Fail-Closed "UI element '$Description' does not support Invoke or SelectionItem."
}

function Get-VisibleAccountNames([System.Windows.Automation.AutomationElement]$Root) {
    # NT8 builds differ: some expose account rows as DataItem, others expose only
    # their child Text/ListItem controls. Scan the visible automation tree rather
    # than assuming one WPF control type.
    return @($Root.FindAll([System.Windows.Automation.TreeScope]::Descendants, [System.Windows.Automation.Condition]::TrueCondition) |
        ForEach-Object { $_.Current.Name } |
        Where-Object { $_ -match '^SimRalph(?:-\d+)?$' } |
        Sort-Object -Unique)
}

function Get-AllAccountNames([System.Windows.Automation.AutomationElement]$Root) {
    # AccountsGrid virtualizes rows: its automation tree contains only the rows
    # currently on screen. A visible-row scan made a just-created SimRalph-52
    # look absent when it sorted outside the viewport. Walk the grid with normal
    # focused Page Down actions, harvesting every *visible* page. This remains normal
    # UI automation; no NT database or internal account API is touched.
    $gridCondition = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::AutomationIdProperty, 'AccountsGrid')
    $grid = $Root.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $gridCondition)
    if (-not $grid) { Fail-Closed 'AccountsGrid is not visible; cannot safely enumerate existing account names.' }
    $names = New-Object 'System.Collections.Generic.HashSet[string]'
    try {
        # UIA ScrollPattern.SetScrollPercent intermittently blocks on NT's
        # virtualized AccountGrid. Use the normal operator action instead:
        # focus the visible grid, go to the first page, and page down while
        # harvesting each visible viewport. This is bounded and fail-closed if
        # the focused grid stops changing before it has reached its final page.
        # Neither the AccountGrid wrapper nor its virtualized Records DataGrid
        # accepts UIA SetFocus on the installed build. A normal left-click on
        # the visible grid is the supported operator action and establishes the
        # keyboard target for Home/Page Down.
        $rect = $grid.Current.BoundingRectangle
        if ($rect.Width -le 0 -or $rect.Height -le 0) { Fail-Closed 'AccountsGrid has no clickable visible bounds.' }
        [RalphNtMouse]::SetCursorPos([int]($rect.Left + ($rect.Width / 2)), [int]($rect.Top + ($rect.Height / 2))) | Out-Null
        [RalphNtMouse]::mouse_event(0x0002, 0, 0, 0, [UIntPtr]::Zero) # left down
        [RalphNtMouse]::mouse_event(0x0004, 0, 0, 0, [UIntPtr]::Zero) # left up
        Start-Sleep -Milliseconds 150
        [System.Windows.Forms.SendKeys]::SendWait('^{HOME}')
        Start-Sleep -Milliseconds 250
        $unchangedPages = 0
        $previousPage = $null
        for ($page = 0; $page -lt 100; $page++) {
            # Limit the UIA walk to AccountsGrid. Walking the whole NT desktop
            # also traverses chart/add-on trees and can take minutes per page.
            $pageNames = @(Get-VisibleAccountNames $grid)
            $pageKey = [string]::Join("`n", $pageNames)
            foreach ($name in $pageNames) { [void]$names.Add($name) }
            if ($pageKey -eq $previousPage) {
                $unchangedPages++
                if ($unchangedPages -ge 2) { break }
            } else {
                $unchangedPages = 0
                $previousPage = $pageKey
            }
            [System.Windows.Forms.SendKeys]::SendWait('{PGDN}')
            Start-Sleep -Milliseconds 250
        }
        if ($unchangedPages -lt 2) { Fail-Closed 'AccountsGrid did not reach a stable final page within 100 Page Down actions.' }
    } catch {
        Fail-Closed "AccountsGrid keyboard enumeration failed: $($_.Exception.Message)"
    }
    return @($names | Sort-Object)
}

function Open-AccountsPage([System.Windows.Automation.AutomationElement]$Root) {
    $accounts = Find-Ui $Root 'Accounts'
    if (-not $accounts) { Fail-Closed "Could not find the visible 'Accounts' UI control. Do not continue after an unexpected NinjaTrader layout." }
    Invoke-Ui $accounts 'Accounts'
    Start-Sleep -Milliseconds 500
}

function Open-AccountContextMenu([System.Windows.Automation.AutomationElement]$Root) {
    # NT exposes “Add Simulation Account...” only in the Accounts grid's
    # visible right-click menu. The menu is a top-level WPF popup, so invoke it
    # with the same normal desktop action an operator uses, then discover the
    # menu item through UI Automation below.
    $gridCondition = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::AutomationIdProperty, 'AccountsGrid')
    $grid = $Root.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $gridCondition)
    if (-not $grid) { Fail-Closed 'AccountsGrid is not visible; cannot open its Add Simulation Account menu.' }
    $rect = $grid.Current.BoundingRectangle
    if ($rect.Width -le 0 -or $rect.Height -le 0) { Fail-Closed 'AccountsGrid has no clickable visible bounds.' }
    [RalphNtMouse]::SetCursorPos([int]($rect.Left + ($rect.Width / 2)), [int]($rect.Top + ($rect.Height / 2))) | Out-Null
    [RalphNtMouse]::mouse_event(0x0008, 0, 0, 0, [UIntPtr]::Zero) # right down
    [RalphNtMouse]::mouse_event(0x0010, 0, 0, 0, [UIntPtr]::Zero) # right up
    Start-Sleep -Milliseconds 500
}

function Add-SimulationAccount([System.Windows.Automation.AutomationElement]$Root, [string]$Name, [object]$Defaults) {
    # This intentionally uses visible labels rather than undocumented NT APIs. A changed
    # label/layout is a stop condition, not an excuse to guess at a control.
    $dialog = Find-Window $Root 'Add Simulation Account'
    if (-not $dialog) { $dialog = Find-Window $Root 'Simulation Account' }
    if (-not $dialog) { $dialog = Find-Window $Root 'Account' }
    if (-not $dialog) {
        $add = Find-Ui $Root 'Add Simulation Account...'
        if (-not $add) {
            Open-AccountContextMenu $Root
            $add = Find-Ui $Root 'Add Simulation Account...'
        }
        if (-not $add) { Fail-Closed "Could not find visible 'Add Simulation Account...' control after opening the Accounts grid context menu." }
        Invoke-Ui $add 'Add Simulation Account...'
        $dialog = Find-Window $Root 'Account'
    }
    if (-not $dialog) { Fail-Closed 'Simulation account dialog did not appear.' }
    $nameCondition = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::AutomationIdProperty, 'AccountWrapperPropertyGridEditorName')
    $nameBox = $dialog.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $nameCondition)
    if (-not $nameBox) { Fail-Closed 'Account name input is not visible in Add Simulation Account dialog.' }
    $valuePattern = $null
    if (-not $nameBox.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern, [ref]$valuePattern)) { Fail-Closed 'Account name input cannot accept a value.' }
    # NinjaTrader owns the ``Sim`` prefix for simulation-account display
    # names. The visible canonical name remains SimRalph-N, but the form
    # editor must receive its suffix (Ralph-N) to avoid SimSimRalph-N.
    if (-not $Name.StartsWith('Sim')) { Fail-Closed "Simulation account '$Name' lacks the required Sim prefix." }
    $valuePattern.SetValue($Name.Substring(3))
    foreach ($setting in $Defaults.settings.PSObject.Properties) {
        $control = Find-Ui $dialog $setting.Name
        if (-not $control) { Fail-Closed "Approved default '$($setting.Name)' is not visible in the dialog." }
        $controlValue = $null
        if (-not $control.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern, [ref]$controlValue)) { Fail-Closed "Approved default '$($setting.Name)' is not writable." }
        $controlValue.SetValue([string]$setting.Value)
    }
    $ok = Find-Ui $dialog 'OK'
    if (-not $ok) { Fail-Closed 'Add Simulation Account dialog has no visible OK button.' }
    Invoke-Ui $ok 'OK'
    Start-Sleep -Milliseconds 750
    $errorDialog = Find-Window $Root 'Error' 2
    if ($errorDialog) { Fail-Closed "NinjaTrader displayed an error after requesting '$Name'; no retry will be attempted while the dialog is open." }
    if ((Get-AllAccountNames $Root) -notcontains $Name) { Fail-Closed "NinjaTrader did not show newly created account '$Name'." }
}

$defaults = Get-Content -LiteralPath $DefaultsPath -Raw | ConvertFrom-Json
if (-not $defaults.PSObject.Properties.Match('settings')) { throw "Defaults file must contain a 'settings' object." }
$script:result = [ordered]@{
    schema_version = 1; started_at = (Get-Date).ToString('o'); status = 'running';
    requested_range = @{ from = $From; to = $To; batch_size = $BatchSize; dry_run = [bool]$DryRun }
    created = @(); skipped_existing = @(); reserved = $reservedNames; failures = @(); nt_accounts = @()
}

try {
    $root = Get-NinjaTraderWindow
    Open-AccountsPage $root
    $existing = Get-AllAccountNames $root
    foreach ($n in $reservedNames) { if ($n -in $existing) { $script:result.reserved += $n } }
    foreach ($i in $From..$To) {
        $name = "SimRalph-$i"
        if ($name -in $reservedNames) { Fail-Closed "Refusing reserved account name '$name'." }
        if ($name -in $existing) { $script:result.skipped_existing += $name; continue }
        if ($DryRun) { $script:result.created += @{ name = $name; dry_run = $true }; continue }
        Add-SimulationAccount $root $name $defaults
        $script:result.created += @{ name = $name; at = (Get-Date).ToString('o') }
        $existing += $name
        $script:result.nt_accounts = @(Get-AllAccountNames $root)
        Write-JsonAtomic $checkpointPath $script:result
    }
    $script:result.status = 'complete'; $script:result.completed_at = (Get-Date).ToString('o')
    $script:result.nt_accounts = @(Get-AllAccountNames $root)
    Write-JsonAtomic $checkpointPath $script:result
    Write-JsonAtomic $resultPath $script:result
    Write-Output "COMPLETE result=$resultPath checkpoint=$checkpointPath"
} catch {
    if ($script:result.status -ne 'failed') { Fail-Closed $_.Exception.Message }
    exit 2
}
