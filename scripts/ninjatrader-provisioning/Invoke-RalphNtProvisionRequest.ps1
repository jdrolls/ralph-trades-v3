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
        'pywinauto-provision',
        'ahk-menu-probe',
        'ahk-select-add-probe',
        'open-accounts-context',
        'create-from-open-menu',
        'complete-open-account-dialog',
        'dismiss-reconnect-notice',
        'capture-desktop',
        'probe-connections-menu',
        'provision'
    )
    $deniedLifecycleModes = @('restart-ninjatrader-ui', 'reconnect-tradify-ui')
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
    if ($deniedLifecycleModes -contains $mode) {
        $denialMessage = 'DENIED: automated provider lifecycle requests are not permitted.'
        "[$(Get-Date -Format o)] $denialMessage" | Add-Content -LiteralPath $logPath -Encoding UTF8
        [Console]::Error.WriteLine($denialMessage)
        exit 2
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
    if ($mode -eq 'pywinauto-provision') {
        foreach ($field in @('from', 'to')) { if (-not $request.PSObject.Properties.Match($field)) { throw "pywinauto provision request is missing $field." } }
        if ($request.from -lt 1 -or $request.to -gt 600 -or $request.from -gt $request.to -or ($request.to - $request.from + 1) -gt 50) { throw 'pywinauto provision range is invalid.' }
        $python = 'C:\Users\Administrator\AppData\Local\Programs\Python\Python312\python.exe'
        $nt = Get-Process NinjaTrader -ErrorAction Stop | Where-Object { $_.MainWindowHandle -ne 0 } | Select-Object -First 1
        if (-not $nt) { throw 'NinjaTrader has no visible Control Center window.' }
        $script = Join-Path $InstallDirectory 'provision_nt_pywinauto.py'
        cmd.exe /c "`"$python`" `"$script`" --pid $($nt.Id) --from $($request.from) --to $($request.to) >> `"$logPath`" 2>&1"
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
    if ($mode -eq 'create-from-open-menu') {
        if (-not $request.PSObject.Properties.Match('name')) { throw 'create-from-open-menu request is missing name.' }
        $python = 'C:\Users\Administrator\AppData\Local\Programs\Python\Python312\python.exe'
        cmd.exe /c "`"$python`" `"$(Join-Path $InstallDirectory 'create_nt_sim_from_open_menu.py')`" $($request.name) >> `"$logPath`" 2>&1"
        exit $LASTEXITCODE
    }
    if ($mode -eq 'complete-open-account-dialog') {
        if (-not $request.PSObject.Properties.Match('name')) { throw 'complete-open-account-dialog request is missing name.' }
        $python = 'C:\Users\Administrator\AppData\Local\Programs\Python\Python312\python.exe'
        cmd.exe /c "`"$python`" `"$(Join-Path $InstallDirectory 'complete_nt_sim_dialog.py')`" $($request.name) >> `"$logPath`" 2>&1"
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
    if ($mode -ne 'provision') { throw 'Allowlisted mode has no child dispatch.' }
    foreach ($field in @('from', 'to', 'batch_size', 'dry_run')) {
        if (-not $request.PSObject.Properties.Match($field)) { throw "Request is missing '$field'." }
    }
    if ($request.from -lt 1 -or $request.to -gt 600 -or $request.from -gt $request.to -or $request.batch_size -lt 1 -or $request.batch_size -gt 50 -or ($request.to - $request.from + 1) -gt $request.batch_size) {
        throw 'Request range is invalid. Refusing to start UI automation.'
    }
    $args = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', (Join-Path $InstallDirectory 'Provision-SimRalphAccounts.ps1'), '-From', $request.from, '-To', $request.to, '-BatchSize', $request.batch_size, '-DefaultsPath', (Join-Path $InstallDirectory 'simulation-defaults.json'))
    if ([bool]$request.dry_run) { $args += '-DryRun' }
    & powershell.exe @args *>> $logPath
    exit $LASTEXITCODE
} catch {
    "[$(Get-Date -Format o)] ERROR: $($_ | Out-String)" | Add-Content -LiteralPath $logPath -Encoding UTF8
    exit 1
}
