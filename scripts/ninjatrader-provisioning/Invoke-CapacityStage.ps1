[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][ValidateSet(5, 50, 100, 200, 400, 600)][int]$Stage,
    [Parameter(Mandatory = $true)][string]$AuditCommand,
    [string]$OutputDirectory = "$env:ProgramData\Ralph\NtProvisioning\capacity"
)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
New-Item -ItemType Directory -Force -Path $OutputDirectory | Out-Null
$start = Get-Date
$nt = Get-Process NinjaTrader -ErrorAction Stop | Select-Object -First 1
$before = @{ working_set_mb = [math]::Round($nt.WorkingSet64 / 1MB, 1); cpu_s = $nt.CPU; handles = $nt.Handles }
$auditOutput = Invoke-Expression $AuditCommand 2>&1
$auditExit = $LASTEXITCODE
$nt.Refresh()
$after = @{ working_set_mb = [math]::Round($nt.WorkingSet64 / 1MB, 1); cpu_s = $nt.CPU; handles = $nt.Handles }
$report = [ordered]@{
  schema_version = 1; stage = $Stage; captured_at = (Get-Date).ToString('o'); duration_s = [math]::Round(((Get-Date) - $start).TotalSeconds, 2)
  nt = @{ before = $before; after = $after; responsive = ($nt.Responding -eq $true) }
  audit = @{ exit_code = $auditExit; output = @($auditOutput | ForEach-Object { "$_" }) }
  slo = @{ exact_three_way_agreement = ($auditExit -eq 0); nt_responsive = ($nt.Responding -eq $true); pass = ($auditExit -eq 0 -and $nt.Responding -eq $true) }
  manual_checks = @('Record startup/reconnect duration and NT error/crash count.', 'Record CrossTrade /accounts, webhook, position, execution latency/error rate.', 'Confirm account list after provider reconnect.', 'Run one disposable-account UI-created sim order smoke test; do not count it as certification evidence.', 'Confirm only allocated seats originate orders/subscriptions; test idle-seat market-data warmup.')
}
$path = Join-Path $OutputDirectory ("stage-$Stage-{0:yyyyMMdd-HHmmss}.json" -f (Get-Date))
$report | ConvertTo-Json -Depth 10 | Set-Content -LiteralPath $path -Encoding UTF8
if (-not $report.slo.pass) { throw "Stage $Stage failed SLOs; stop expansion. Report: $path" }
Write-Output "Stage $Stage passed baseline SLOs. Report: $path"
