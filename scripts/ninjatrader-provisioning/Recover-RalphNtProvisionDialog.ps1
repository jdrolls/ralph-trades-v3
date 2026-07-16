<#
Closes the known duplicate/error dialog and its parent Add Simulation Account
window after a fail-closed provisioning attempt. This is a UI-only recovery
tool; it never creates, modifies, or deletes an account.
#>
[CmdletBinding()]
param([string]$OutputPath = "$env:ProgramData\Ralph\NtProvisioning\recovery-last-run.json")
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
if (-not [Environment]::UserInteractive) { throw 'Recovery requires the logged-on interactive desktop session.' }
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes

function Find-Window([string]$Name) {
    $byName = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::NameProperty, $Name)
    $byWindow = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::Window)
    return [System.Windows.Automation.AutomationElement]::RootElement.FindFirst([System.Windows.Automation.TreeScope]::Descendants, (New-Object System.Windows.Automation.AndCondition($byName, $byWindow)))
}
function Invoke-NamedButton([System.Windows.Automation.AutomationElement]$Root, [string]$Name) {
    $condition = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::NameProperty, $Name)
    $button = $Root.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $condition)
    if (-not $button) { throw "Expected '$Name' button was not visible." }
    $invoke = $null
    if (-not $button.TryGetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern, [ref]$invoke)) { throw "'$Name' button cannot be invoked." }
    $invoke.Invoke()
}

$result = [ordered]@{ schema_version = 1; started_at = (Get-Date).ToString('o'); closed_error = $false; closed_account_dialog = $false }
$errorDialog = Find-Window 'Error'
if ($errorDialog) { Invoke-NamedButton $errorDialog 'OK'; $result.closed_error = $true; Start-Sleep -Milliseconds 300 }
$account = Find-Window 'Account'
if ($account) { Invoke-NamedButton $account 'Cancel'; $result.closed_account_dialog = $true }
$result.completed_at = (Get-Date).ToString('o')
$result | ConvertTo-Json | Set-Content -LiteralPath $OutputPath -Encoding UTF8
Write-Output ($result | ConvertTo-Json -Compress)
