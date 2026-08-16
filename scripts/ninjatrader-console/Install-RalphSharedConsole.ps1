#requires -Version 5.1
[CmdletBinding()]
param(
    [Parameter(Mandatory=$true)][string]$RustDeskInstaller,
    [Parameter(Mandatory=$true)][string]$ServerConfig,
    [Parameter(Mandatory=$true)][SecureString]$UnattendedPassword,
    [Parameter(Mandatory=$true)][string]$ConsoleOperator,
    [string]$StateRoot = "$env:ProgramData\Ralph\SharedConsole",
    [switch]$DryRun
)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 2.0

function Fail([string]$Message) { throw "Ralph shared console: $Message" }
function Plan([string]$Message) { Write-Output ("{0}: {1}" -f $(if ($DryRun) {'DRY-RUN'} else {'APPLY'}), $Message) }
function Invoke-NativeChecked([string]$File, [string[]]$Arguments) {
    $captured = @(& $File @Arguments 2>&1)
    $exitCode = $LASTEXITCODE
    if ($exitCode -ne 0) { Fail "$File exited $exitCode" }
    return $captured
}
function Resolve-Operator([string]$Identity) {
    if ($Identity -notmatch '^[A-Za-z0-9_.-]{1,64}\\[A-Za-z0-9_.-]{1,64}$') { Fail 'ConsoleOperator must be DOMAIN\account safe ASCII' }
    $account = New-Object System.Security.Principal.NTAccount($Identity)
    $sid = $account.Translate([System.Security.Principal.SecurityIdentifier])
    if (-not $sid.Value) { Fail 'ConsoleOperator did not resolve to a SID' }
    return @{ Account = $account.Value; Sid = $sid.Value }
}
function Resolve-XmlSid([string]$Identity) {
    if ($Identity -match '^S-1-') { return (New-Object System.Security.Principal.SecurityIdentifier($Identity)).Value }
    return (New-Object System.Security.Principal.NTAccount($Identity)).Translate([System.Security.Principal.SecurityIdentifier]).Value
}
function Assert-PowerSettingZero([string]$SubGroup, [string]$Setting) {
    $output = powercfg.exe /query SCHEME_CURRENT $SubGroup $Setting | Out-String
    if ($LASTEXITCODE -ne 0) { Fail "power setting query failed: $SubGroup/$Setting" }
    $zeroValues = [regex]::Matches($output, 'Current (?:AC|DC) Power Setting Index:\s+0x00000000', 'IgnoreCase').Count
    if ($zeroValues -ne 2) { Fail "AC/DC power setting is not disabled: $SubGroup/$Setting" }
}
function Assert-TaskXml([string]$XmlText, [hashtable]$Identity, [string]$Python, [string]$LeaseScript) {
    [xml]$xml = $XmlText
    $ns = New-Object System.Xml.XmlNamespaceManager($xml.NameTable)
    $ns.AddNamespace('t', 'http://schemas.microsoft.com/windows/2004/02/mit/task')
    $principal = $xml.SelectSingleNode('//t:Principals/t:Principal', $ns)
    $trigger = $xml.SelectSingleNode('//t:Triggers/t:LogonTrigger', $ns)
    $action = $xml.SelectSingleNode('//t:Actions/t:Exec', $ns)
    $settings = $xml.SelectSingleNode('//t:Settings', $ns)
    if (-not $principal -or -not $trigger -or -not $action -or -not $settings) { Fail 'lease task XML is incomplete' }
    $principalSid = Resolve-XmlSid $principal.UserId
    if ($principalSid -ne $Identity.Sid) { Fail 'lease task principal SID mismatch' }
    if ($principal.LogonType -ne 'InteractiveToken') { Fail 'lease task XML is not interactive-token scoped' }
    if ($principal.RunLevel -ne 'HighestAvailable') { Fail 'lease task is not highest run level' }
    $triggerSid = Resolve-XmlSid $trigger.UserId
    if ($triggerSid -ne $Identity.Sid) { Fail 'lease task trigger identity mismatch' }
    if ($action.Command -ne $Python) { Fail 'lease task executable mismatch' }
    $expectedArguments = '"{0}" --state-path "{1}\lease.json" monitor --interval 0.1' -f $LeaseScript, $StateRoot
    if ($action.Arguments -ne $expectedArguments) { Fail 'lease task arguments mismatch' }
    if ($settings.RestartOnFailure.Count -lt 1 -or $settings.RestartOnFailure.Interval -ne 'PT1M') { Fail 'lease task restart settings mismatch' }
}

$identity = Resolve-Operator $ConsoleOperator
$programDataFull = [IO.Path]::GetFullPath($env:ProgramData).TrimEnd('\') + '\'
$stateRootFull = [IO.Path]::GetFullPath($StateRoot).TrimEnd('\') + '\'
if (-not $stateRootFull.StartsWith($programDataFull, [StringComparison]::OrdinalIgnoreCase)) { Fail 'StateRoot must be a child of ProgramData' }
$StateRoot = $stateRootFull.TrimEnd('\')
$expectedSha256 = 'eaedeb0088e687bf46f7c46a9c6ea5493ce51f3134dfd6acbedb47b5b9136274'
if (-not (Test-Path -LiteralPath $RustDeskInstaller -PathType Leaf)) { Fail 'RustDesk installer is missing' }
if (-not (Test-Path -LiteralPath $ServerConfig -PathType Leaf)) { Fail 'encrypted ServerConfig is missing' }
if ($UnattendedPassword.Length -lt 8) { Fail 'unattended password is too short' }
$actualHash = (Get-FileHash -LiteralPath $RustDeskInstaller -Algorithm SHA256).Hash.ToLowerInvariant()
if ($actualHash -ne $expectedSha256) { Fail 'RustDesk installer SHA-256 mismatch' }

$leaseScript = Join-Path $PSScriptRoot 'nt_ui_lease.py'
if (-not (Test-Path -LiteralPath $leaseScript -PathType Leaf)) { Fail 'lease monitor script is missing' }
$recordingScript = Join-Path $PSScriptRoot 'record_computer_use.py'
if (-not (Test-Path -LiteralPath $recordingScript -PathType Leaf)) { Fail 'recording controller script is missing' }
$installedLeaseScript = Join-Path $StateRoot 'nt_ui_lease.py'
$python = (Get-Command python.exe -ErrorAction Stop).Source

Plan 'install pinned RustDesk client with official --silent-install'
Plan 'import protected RustDesk server configuration with --config'
Plan 'set unattended password without logging its value'
Plan 'disable display sleep, system sleep, hibernate, and logged-on-user auto reboot'
Plan 'create restricted state and recording directories'
Plan ("register RalphSharedConsoleLeaseMonitor for SID {0} using interactive logon" -f $identity.Sid)
if ($DryRun) { exit 0 }

[void](Invoke-NativeChecked $RustDeskInstaller @('--silent-install'))
$rustDesk = Join-Path $env:ProgramFiles 'RustDesk\rustdesk.exe'
if (-not (Test-Path -LiteralPath $rustDesk -PathType Leaf)) { Fail 'RustDesk executable missing after install' }
$serverConfigValue = (Get-Content -LiteralPath $ServerConfig -Raw).Trim()
if ([string]::IsNullOrWhiteSpace($serverConfigValue)) { Fail 'encrypted ServerConfig is empty' }
try { [void](Invoke-NativeChecked $rustDesk @('--config', $serverConfigValue)) } finally { $serverConfigValue = $null }
$passwordPointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($UnattendedPassword)
$plainPassword = $null
try {
    $plainPassword = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($passwordPointer)
    [void](Invoke-NativeChecked $rustDesk @('--password', $plainPassword))
} finally {
    if ($plainPassword) { $plainPassword = $null }
    [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($passwordPointer)
}

$service = Get-Service -Name RustDesk -ErrorAction Stop
if ($service.Status -ne 'Running') { Start-Service -Name RustDesk; $service = Get-Service -Name RustDesk }
if ($service.Status -ne 'Running') { Fail 'RustDesk service is not running' }
$id = $null
for ($attempt = 0; $attempt -lt 30; $attempt++) {
    try { $candidate = (Invoke-NativeChecked $rustDesk @('--get-id') | Out-String).Trim() } catch { $candidate = $null }
    if (-not [string]::IsNullOrWhiteSpace($candidate)) { $id = $candidate; break }
    Start-Sleep -Seconds 1
}
if ([string]::IsNullOrWhiteSpace($id)) { Fail 'RustDesk ID is unavailable after bounded startup wait' }

powercfg.exe /change monitor-timeout-ac 0; if ($LASTEXITCODE -ne 0) { Fail 'AC display timeout update failed' }
powercfg.exe /change monitor-timeout-dc 0; if ($LASTEXITCODE -ne 0) { Fail 'DC display timeout update failed' }
powercfg.exe /change standby-timeout-ac 0; if ($LASTEXITCODE -ne 0) { Fail 'AC sleep timeout update failed' }
powercfg.exe /change standby-timeout-dc 0; if ($LASTEXITCODE -ne 0) { Fail 'DC sleep timeout update failed' }
powercfg.exe /hibernate off; if ($LASTEXITCODE -ne 0) { Fail 'hibernate disable failed' }
$wu = 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate\AU'
New-Item -Path $wu -Force | Out-Null
New-ItemProperty -Path $wu -Name NoAutoRebootWithLoggedOnUsers -Value 1 -PropertyType DWord -Force | Out-Null
if ((Get-ItemPropertyValue -Path $wu -Name NoAutoRebootWithLoggedOnUsers) -ne 1) { Fail 'auto-reboot policy verification failed' }
if ((Get-ItemPropertyValue 'HKLM:\SYSTEM\CurrentControlSet\Control\Terminal Server' -Name fDenyTSConnections) -ne 0) { Fail 'RDP must remain enabled' }

foreach ($directory in @($StateRoot, (Join-Path $StateRoot 'recordings'), (Join-Path $StateRoot 'evidence'))) {
    New-Item -ItemType Directory -Path $directory -Force | Out-Null
    $acl = New-Object System.Security.AccessControl.DirectorySecurity
    $acl.SetAccessRuleProtection($true, $false)
    foreach ($principalName in @('NT AUTHORITY\SYSTEM', 'BUILTIN\Administrators', $identity.Account)) {
        $rule = New-Object System.Security.AccessControl.FileSystemAccessRule($principalName, 'FullControl', 'ContainerInherit,ObjectInherit', 'None', 'Allow')
        [void]$acl.AddAccessRule($rule)
    }
    Set-Acl -LiteralPath $directory -AclObject $acl
}
Copy-Item -LiteralPath $leaseScript -Destination $installedLeaseScript -Force
Copy-Item -LiteralPath $recordingScript -Destination (Join-Path $StateRoot 'record_computer_use.py') -Force

$actionArgs = '"{0}" --state-path "{1}\lease.json" monitor --interval 0.1' -f $installedLeaseScript, $StateRoot
$action = New-ScheduledTaskAction -Execute $python -Argument $actionArgs
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $identity.Account
$principal = New-ScheduledTaskPrincipal -UserId $identity.Account -LogonType Interactive -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName 'RalphSharedConsoleLeaseMonitor' -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null
Assert-TaskXml (Export-ScheduledTask -TaskName 'RalphSharedConsoleLeaseMonitor') $identity $python $installedLeaseScript

$active = powercfg.exe /getactivescheme
if ($LASTEXITCODE -ne 0 -or $active -notmatch 'GUID') { Fail 'power-plan verification failed' }
Assert-PowerSettingZero 'SUB_VIDEO' 'VIDEOIDLE'
Assert-PowerSettingZero 'SUB_SLEEP' 'STANDBYIDLE'
$hibernateEnabled = Get-ItemPropertyValue 'HKLM:\SYSTEM\CurrentControlSet\Control\Power' -Name HibernateEnabled -ErrorAction Stop
if ($hibernateEnabled -ne 0) { Fail 'hibernate remains enabled' }
Write-Output ("Ralph shared console configured. RustDesk ID: {0}; lease task verified for {1}" -f $id, $identity.Account)
