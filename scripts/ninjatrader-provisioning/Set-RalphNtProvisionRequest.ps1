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
$unavailableMessage = 'CAPABILITY_UNAVAILABLE: legacy simulation-account provisioning has no reviewed typed-capability executor.'
$request = @{ schema_version = 1; mode = 'provision'; capability_status = 'unavailable'; failure_reason = $unavailableMessage; requested_at = (Get-Date).ToString('o'); from = $From; to = $To; batch_size = $BatchSize; dry_run = [bool]$DryRun }
$request | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $InstallDirectory 'request.json') -Encoding UTF8
if ($Start) {
    [Console]::Error.WriteLine("$unavailableMessage Request was recorded but the interactive task was not triggered.")
    exit 3
}
[Console]::Error.WriteLine("$unavailableMessage Bounded request was recorded for audit only; use no task trigger.")
exit 3
