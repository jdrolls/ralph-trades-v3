[CmdletBinding()]
param(
    [string]$TaskName = 'RalphNtSimProvision',
    [string]$InstallDirectory = "$env:ProgramData\Ralph\NtProvisioning"
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

New-Item -ItemType Directory -Force -Path $InstallDirectory | Out-Null
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'Provision-SimRalphAccounts.ps1') -Destination $InstallDirectory -Force
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'simulation-defaults.json') -Destination $InstallDirectory -Force
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'Invoke-RalphNtProvisionRequest.ps1') -Destination $InstallDirectory -Force
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'Set-RalphNtProvisionRequest.ps1') -Destination $InstallDirectory -Force
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'Inspect-NinjaTraderUi.ps1') -Destination $InstallDirectory -Force
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'Recover-RalphNtProvisionDialog.ps1') -Destination $InstallDirectory -Force
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'probe_nt_pywinauto.py') -Destination $InstallDirectory -Force
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'provision_nt_pywinauto.py') -Destination $InstallDirectory -Force
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'probe_nt_ahk_menu.py') -Destination $InstallDirectory -Force

# Interactive intentionally has no password. On Windows PowerShell 5.1 this is
# the ScheduledTasks enum for “Run only when user is logged on.” Run only in the logged-on
# operator desktop session; SSH can trigger the task but can never drive its UI.
$action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$InstallDirectory\Invoke-RalphNtProvisionRequest.ps1`""
$currentIdentity = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $currentIdentity -LogonType Interactive -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Hours 2) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName $TaskName -Action $action -Principal $principal -Settings $settings -Force | Out-Null
Write-Output "Installed $TaskName. It runs only in the logged-on operator desktop session. SSH may trigger it with schtasks /Run but cannot drive the UI directly."
