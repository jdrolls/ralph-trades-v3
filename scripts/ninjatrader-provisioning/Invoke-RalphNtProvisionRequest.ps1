[CmdletBinding()]
param([string]$InstallDirectory = "$env:ProgramData\Ralph\NtProvisioning")
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$requestPath = Join-Path $InstallDirectory 'request.json'
$logPath = Join-Path $InstallDirectory 'task-last-run.log'
try {
    "[$(Get-Date -Format o)] task start" | Set-Content -LiteralPath $logPath -Encoding UTF8
    if (-not (Test-Path -LiteralPath $requestPath)) { throw "No provisioning request at $requestPath" }
    $request = Get-Content -LiteralPath $requestPath -Raw | ConvertFrom-Json
    $modeProperty = $request.PSObject.Properties['mode']
    $allowedModes = @(
        'inspect',
        'inspect-context',
        'inspect-dialog',
        'recover-dialog',
        'lookup-account',
        'enumerate-accounts',
        'probe-account-grid',
        'pywinauto-probe',
        'ahk-menu-probe',
        'ahk-select-add-probe',
        'open-accounts-context',
        'dismiss-reconnect-notice',
        'capture-desktop',
        'probe-connections-menu'
    )
    $typedLifecycleModes = @{
        'restart-ninjatrader-ui' = 'ninjatrader_launch'
        'reconnect-tradify-ui' = 'provider_reconnect'
    }
    if (
        -not $modeProperty -or
        $null -eq $modeProperty.Value -or
        $modeProperty.Value.GetType() -ne [string]
    ) {
        $denialMessage = 'DENIED: provisioning mode must be an explicitly allowlisted scalar string.'
        "[$(Get-Date -Format o)] $denialMessage" | Add-Content -LiteralPath $logPath -Encoding UTF8
        [Console]::Error.WriteLine($denialMessage)
        exit 2
    }
    $mode = $modeProperty.Value
    if ($typedLifecycleModes.ContainsKey($mode)) {
        # Lifecycle is intentionally not a generic PowerShell capability.  A
        # deployment must hand this exact request to the reviewed capability
        # service, which verifies HMAC grant, lease, owner, replay key and risk
        # gates. This historical wrapper has no such operational adapter.
        foreach ($field in @('capability_request_id', 'grant_id', 'lease_id', 'incident_id', 'proposal_idempotency_key', 'step_idempotency_key', 'owner_id', 'replay_key', 'host', 'signature')) {
            if (-not $request.PSObject.Properties.Match($field) -or $null -eq $request.$field -or $request.$field.GetType() -ne [string] -or [string]::IsNullOrWhiteSpace($request.$field)) {
                $denialMessage = 'DENIED: lifecycle request is missing an authenticated typed capability field.'
                "[$(Get-Date -Format o)] $denialMessage" | Add-Content -LiteralPath $logPath -Encoding UTF8
                [Console]::Error.WriteLine($denialMessage)
                exit 2
            }
        }
        $operationProperty = $request.PSObject.Properties['operation']
        if (-not $operationProperty -or $null -eq $operationProperty.Value -or $operationProperty.Value.GetType() -ne [string] -or [string]::IsNullOrWhiteSpace($operationProperty.Value)) {
            $denialMessage = 'DENIED: lifecycle operation must be an explicitly allowlisted scalar string.'
            "[$(Get-Date -Format o)] $denialMessage" | Add-Content -LiteralPath $logPath -Encoding UTF8
            [Console]::Error.WriteLine($denialMessage)
            exit 2
        }
        if ($request.operation -cne $typedLifecycleModes[$mode]) {
            $denialMessage = 'DENIED: lifecycle mode and typed operation do not exactly match.'
            "[$(Get-Date -Format o)] $denialMessage" | Add-Content -LiteralPath $logPath -Encoding UTF8
            [Console]::Error.WriteLine($denialMessage)
            exit 2
        }
        $unavailableMessage = 'CAPABILITY_UNAVAILABLE: no reviewed Windows typed-capability executor is installed.'
        "[$(Get-Date -Format o)] $unavailableMessage" | Add-Content -LiteralPath $logPath -Encoding UTF8
        [Console]::Error.WriteLine($unavailableMessage)
        exit 3
    }
    if ($allowedModes -notcontains $mode) {
        $denialMessage = 'DENIED: provisioning mode is not explicitly allowlisted.'
        "[$(Get-Date -Format o)] $denialMessage" | Add-Content -LiteralPath $logPath -Encoding UTF8
        [Console]::Error.WriteLine($denialMessage)
        exit 2
    }
    if ($mode -eq 'inspect') {
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $InstallDirectory 'Inspect-NinjaTraderUi.ps1') *>> $logPath
        exit $LASTEXITCODE
    }
    if ($mode -eq 'inspect-context') {
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $InstallDirectory 'Inspect-NinjaTraderUi.ps1') -OpenAccountContext *>> $logPath
        exit $LASTEXITCODE
    }
    if ($mode -eq 'inspect-dialog') {
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $InstallDirectory 'Inspect-NinjaTraderUi.ps1') -DesktopRoot *>> $logPath
        exit $LASTEXITCODE
    }
    if ($mode -eq 'recover-dialog') {
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $InstallDirectory 'Recover-RalphNtProvisionDialog.ps1') *>> $logPath
        exit $LASTEXITCODE
    }
    if ($mode -eq 'lookup-account') {
        if (-not $request.PSObject.Properties.Match('name')) { throw 'Lookup request is missing name.' }
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $InstallDirectory 'Inspect-NinjaTraderUi.ps1') -LookupAccountName $request.name *>> $logPath
        exit $LASTEXITCODE
    }
    if ($mode -eq 'enumerate-accounts') {
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $InstallDirectory 'Inspect-NinjaTraderUi.ps1') -EnumerateAccounts *>> $logPath
        exit $LASTEXITCODE
    }
    if ($mode -eq 'probe-account-grid') {
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $InstallDirectory 'Inspect-NinjaTraderUi.ps1') -ProbeAccountGrid *>> $logPath
        exit $LASTEXITCODE
    }
    if ($mode -eq 'pywinauto-probe') {
        $python = 'C:\Users\Administrator\AppData\Local\Programs\Python\Python312\python.exe'
        if (-not (Test-Path -LiteralPath $python)) { throw "pywinauto Python runtime is missing: $python" }
        $nt = Get-Process NinjaTrader -ErrorAction Stop | Where-Object { $_.MainWindowHandle -ne 0 } | Select-Object -First 1
        if (-not $nt) { throw 'NinjaTrader has no visible Control Center window.' }
        $probe = Join-Path $InstallDirectory 'probe_nt_pywinauto.py'
        cmd.exe /c "`"$python`" `"$probe`" $($nt.Id) >> `"$logPath`" 2>&1"
        exit $LASTEXITCODE
    }
    if ($mode -eq 'ahk-menu-probe') {
        $python = 'C:\Users\Administrator\AppData\Local\Programs\Python\Python312\python.exe'
        $nt = Get-Process NinjaTrader -ErrorAction Stop | Where-Object { $_.MainWindowHandle -ne 0 } | Select-Object -First 1
        if (-not $nt) { throw 'NinjaTrader has no visible Control Center window.' }
        $script = Join-Path $InstallDirectory 'probe_nt_ahk_menu.py'
        cmd.exe /c "`"$python`" `"$script`" $($nt.Id) >> `"$logPath`" 2>&1"
        exit $LASTEXITCODE
    }
    if ($mode -eq 'ahk-select-add-probe') {
        $python = 'C:\Users\Administrator\AppData\Local\Programs\Python\Python312\python.exe'
        $nt = Get-Process NinjaTrader -ErrorAction Stop | Where-Object { $_.MainWindowHandle -ne 0 } | Select-Object -First 1
        if (-not $nt) { throw 'NinjaTrader has no visible Control Center window.' }
        cmd.exe /c "`"$python`" `"$(Join-Path $InstallDirectory 'probe_nt_ahk_select.py')`" $($nt.Id) >> `"$logPath`" 2>&1"
        exit $LASTEXITCODE
    }
    if ($mode -eq 'open-accounts-context') {
        $python = 'C:\Users\Administrator\AppData\Local\Programs\Python\Python312\python.exe'
        $nt = Get-Process NinjaTrader -ErrorAction Stop | Where-Object { $_.MainWindowHandle -ne 0 } | Select-Object -First 1
        cmd.exe /c "`"$python`" `"$(Join-Path $InstallDirectory 'open_nt_accounts_context.py')`" $($nt.Id) >> `"$logPath`" 2>&1"
        exit $LASTEXITCODE
    }
    if ($mode -eq 'dismiss-reconnect-notice') {
        $python = 'C:\Users\Administrator\AppData\Local\Programs\Python\Python312\python.exe'
        cmd.exe /c "`"$python`" `"$(Join-Path $InstallDirectory 'dismiss_nt_notice.py')`" >> `"$logPath`" 2>&1"
        exit $LASTEXITCODE
    }
    if ($mode -eq 'capture-desktop') {
        $python = 'C:\Users\Administrator\AppData\Local\Programs\Python\Python312\python.exe'
        cmd.exe /c "`"$python`" `"$(Join-Path $InstallDirectory 'capture_nt_desktop.py')`" >> `"$logPath`" 2>&1"
        exit $LASTEXITCODE
    }
    if ($mode -eq 'probe-connections-menu') {
        $python = 'C:\Users\Administrator\AppData\Local\Programs\Python\Python312\python.exe'
        $nt = Get-Process NinjaTrader -ErrorAction Stop | Select-Object -First 1
        cmd.exe /c "`"$python`" `"$(Join-Path $InstallDirectory 'probe_nt_connections_menu.py')`" $($nt.Id) >> `"$logPath`" 2>&1"
        exit $LASTEXITCODE
    }
    throw 'Allowlisted mode has no child dispatch.'
} catch {
    "[$(Get-Date -Format o)] ERROR: $($_ | Out-String)" | Add-Content -LiteralPath $logPath -Encoding UTF8
    exit 1
}
