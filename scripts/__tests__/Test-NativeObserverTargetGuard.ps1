# Source-only PowerShell 5.1 regression for the exact process guard used by the
# native observer. It extracts and invokes only Assert-Target; no UI or NT API.
[CmdletBinding()]
param()
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$sourcePath = Join-Path (Split-Path -Parent $PSScriptRoot) 'ninjatrader-provisioning\Invoke-RalphCopierNativeObserver.ps1'
$tokens = $null
$parseErrors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($sourcePath, [ref]$tokens, [ref]$parseErrors)
if ($parseErrors.Count -ne 0) { throw 'observer_source_parse_failed' }
$matches = @($ast.FindAll({ param($node)
    $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
    $node.Name -ceq 'Assert-Target'
}, $true))
if ($matches.Count -ne 1) { throw 'observer_target_guard_definition_count' }

# Only the fixed guard function body is evaluated. The Get-Process function
# below shadows the cmdlet and supplies inert fixtures.
Invoke-Expression $matches[0].Extent.Text
$script:mockTarget = $null
function Get-Process {
    param([int]$Id, [string]$ErrorAction)
    return $script:mockTarget
}

$script:ExpectedProcessId = 21731
$script:ExpectedSessionId = 3
$expectedStart = [DateTime]::SpecifyKind([DateTime]::new(2026, 9, 30, 12, 0, 0), [DateTimeKind]::Utc)
$script:ExpectedStartTicks = $expectedStart.Ticks.ToString()
$script:mockTarget = [pscustomobject]@{
    ProcessName = 'NinjaTrader'
    SessionId = $ExpectedSessionId
    StartTime = $expectedStart
}
Assert-Target

foreach ($mutation in @(
    @{ Name = 'ProcessName'; Value = 'OtherProcess' },
    @{ Name = 'SessionId'; Value = 4 },
    @{ Name = 'StartTime'; Value = $expectedStart.AddSeconds(1) }
)) {
    $script:mockTarget = [pscustomobject]@{
        ProcessName = 'NinjaTrader'
        SessionId = $ExpectedSessionId
        StartTime = $expectedStart
    }
    $script:mockTarget.($mutation.Name) = $mutation.Value
    $refused = $false
    try { Assert-Target } catch {
        if ($_.Exception.Message -cne 'identity') { throw 'observer_guard_wrong_refusal' }
        $refused = $true
    }
    if (-not $refused) { throw 'observer_guard_accepted_changed_identity' }
}
Write-Output 'native_observer_target_guard_pass'
