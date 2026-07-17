[CmdletBinding()]
param(
    # Capacity reporting is observation only; account creation is operator-owned.
    [Parameter(Mandatory = $true)][ValidateRange(1, 600)][int]$Stage,
    [Parameter(Mandatory = $true)][string]$AuditCommand,
    [ValidateSet('operator_managed', 'ui_automation')][string]$ProvisioningMode = 'operator_managed',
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
$auditLines = @($auditOutput | ForEach-Object { "$_" })
$auditScope = $null
$auditJson = $null
$auditContractValid = $false
$auditContractError = $null
if ($auditExit -eq 0) {
  try {
    $auditJson = ($auditLines -join [Environment]::NewLine) | ConvertFrom-Json -ErrorAction Stop
    $auditScope = [string]$auditJson.verification_scope
    if ($auditJson.read_only -ne $true) { throw 'audit result is not marked read_only' }
    if ($auditScope -notin @('provider_db', 'three_way')) { throw "unknown verification_scope '$auditScope'" }
    if ($auditJson.provider_db_agreement -ne $true) { throw 'successful audit did not report provider_db_agreement=true' }
    if ($auditScope -eq 'provider_db' -and $null -ne $auditJson.exact_agreement) {
      throw 'provider_db audit must not claim exact_agreement'
    }
    if ($auditScope -eq 'three_way' -and $auditJson.exact_agreement -ne $true) {
      throw 'three_way audit must report exact_agreement=true'
    }
    $auditContractValid = $true
  } catch {
    $auditContractError = $_.Exception.Message
  }
} else {
  $auditContractError = "audit command exited $auditExit"
}
$nt.Refresh()
$after = @{ working_set_mb = [math]::Round($nt.WorkingSet64 / 1MB, 1); cpu_s = $nt.CPU; handles = $nt.Handles }
$report = [ordered]@{
  schema_version = 1; stage = $Stage; provisioning_mode = $ProvisioningMode; captured_at = (Get-Date).ToString('o'); duration_s = [math]::Round(((Get-Date) - $start).TotalSeconds, 2)
  nt = @{ before = $before; after = $after; responsive = ($nt.Responding -eq $true) }
  audit = @{ exit_code = $auditExit; verification_scope = $auditScope; contract_valid = $auditContractValid; contract_error = $auditContractError; output = $auditLines }
  slo = @{ provider_db_agreement = ($auditContractValid -and $auditJson.provider_db_agreement -eq $true); exact_three_way_agreement = ($auditContractValid -and $auditScope -eq 'three_way' -and $auditJson.exact_agreement -eq $true); nt_responsive = ($nt.Responding -eq $true); pass = ($auditContractValid -and $nt.Responding -eq $true) }
  manual_checks = @('Record startup/reconnect duration and NT error/crash count.', 'Record CrossTrade /accounts, webhook, position, execution latency/error rate.', 'Confirm account list after provider reconnect.', 'Active-seat market-data and order canaries are explicitly deferred to #1095/#1100; this configured-capacity reporter does not direct Windows UI/computer-use actions.')
}
$path = Join-Path $OutputDirectory ("stage-$Stage-{0:yyyyMMdd-HHmmss}.json" -f (Get-Date))
$report | ConvertTo-Json -Depth 10 | Set-Content -LiteralPath $path -Encoding UTF8
if (-not $report.slo.pass) { throw "Stage $Stage failed SLOs; stop expansion. Report: $path" }
Write-Output "Stage $Stage passed baseline SLOs. Report: $path"
