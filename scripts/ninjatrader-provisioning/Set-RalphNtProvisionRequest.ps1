[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][ValidateRange(1, 600)][int]$From,
    [Parameter(Mandatory = $true)][ValidateRange(1, 600)][int]$To,
    [ValidateRange(1, 50)][int]$BatchSize = 5,
    [switch]$DryRun,
    [switch]$Start,
    [string]$TaskName = 'RalphNtSimProvision',
    [string]$InstallDirectory = "$env:ProgramData\Ralph\NtProvisioning"
)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
if ($From -gt $To) { throw '--From must not exceed --To.' }
if (($To - $From + 1) -gt $BatchSize) { throw 'Requested range width must not exceed --BatchSize.' }
New-Item -ItemType Directory -Force -Path $InstallDirectory | Out-Null
$request = @{ schema_version = 1; mode = 'provision'; requested_at = (Get-Date).ToString('o'); from = $From; to = $To; batch_size = $BatchSize; dry_run = [bool]$DryRun }
$request | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $InstallDirectory 'request.json') -Encoding UTF8
Write-Output "Wrote bounded request SimRalph-$From through SimRalph-$To."
if ($Start) {
    schtasks.exe /Run /TN $TaskName | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "Failed to trigger scheduled task '$TaskName'." }
    Write-Output "Triggered $TaskName. It will run only in the logged-on operator's interactive desktop session."
}
