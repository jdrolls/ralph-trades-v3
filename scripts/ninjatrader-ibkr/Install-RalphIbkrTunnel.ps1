<#
.SYNOPSIS
    Install / verify / uninstall / supervise a persistent loopback-only SSH tunnel.
.DESCRIPTION
    Runs ssh -N -T -L 127.0.0.1:4001:127.0.0.1:4001 as a SYSTEM scheduled
    task. Every invocation uses a dedicated key, explicit known_hosts, and an
    empty explicit ssh config so it cannot inherit ambient OpenSSH settings.
#>
[CmdletBinding()]
param(
    [ValidateSet('install', 'verify', 'uninstall', 'supervise')]
    [string]$Mode = 'install',
    [string]$TaskName = 'RalphIbkrTunnel',
    [string]$StateDirectory = "$env:ProgramData\Ralph\IbkrTunnel",
    [string]$RemoteHost = 'ralph-live',
    [string]$RemoteUser = 'ubuntu',
    [ValidatePattern('^127\.0\.0\.1$')][string]$LocalBindAddress = '127.0.0.1',
    [int]$LocalPort = 4001,
    [ValidatePattern('^127\.0\.0\.1$')][string]$RemoteBindAddress = '127.0.0.1',
    [int]$RemotePort = 4001,
    [ValidateRange(1, 3600)][int]$ReconnectDelaySeconds = 5,
    [ValidateRange(1, 3600)][int]$ReconnectMaxDelaySeconds = 60,
    [ValidateRange(1, 600)][int]$ServerAliveIntervalSeconds = 30,
    [ValidateRange(1, 100)][int]$ServerAliveCountMax = 3,
    [ValidateRange(1, 120)][int]$ConnectTimeoutSeconds = 5,
    [ValidateRange(1, 300)][int]$ListenerWaitSeconds = 20,
    [ValidateRange(0, 1000000)][int]$MaxIterations = 0,
    [string]$HostKeyFingerprint = '',
    [string]$KnownHostsPath = '',
    [switch]$RemoveState,
    [switch]$Json
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
# Output-producing mode functions set this scalar; the outer switch invokes them
# directly so their success-stream records are never captured by exit(...).
$script:ExitCode = 0
# Capture this before entering functions: $MyInvocation inside a function does
# not reliably refer to the script file used by Task Scheduler.
$ScriptPath = $PSCommandPath
if ([string]::IsNullOrWhiteSpace($ScriptPath)) { throw 'Cannot resolve this script path - run from a real file, not a paste.' }

$PrivateKeyPath = Join-Path $StateDirectory 'ralph-ibkr-tunnel_ed25519'
$PublicKeyPath = Join-Path $StateDirectory 'ralph-ibkr-tunnel.pub'
$KnownHostsFile = Join-Path $StateDirectory 'known_hosts'
$SshConfigPath = Join-Path $StateDirectory 'ssh_config'
$TunnelLogPath = Join-Path $StateDirectory 'tunnel.log'
$TunnelTarget = "${RemoteUser}@${RemoteHost}"
$MutexName = 'Global\RalphIbkrTunnelSupervisor'

function Write-TunnelLog([string]$Message) {
    $line = "{0} {1}" -f (Get-Date).ToString('o'), $Message
    Write-Output $line
    try { Add-Content -LiteralPath $TunnelLogPath -Value $line -Encoding UTF8 } catch { }
}

function Resolve-SshBinary {
    $cmd = Get-Command ssh.exe -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    $systemSsh = Join-Path $env:WINDIR 'System32\OpenSSH\ssh.exe'
    if (Test-Path -LiteralPath $systemSsh) { return $systemSsh }
    throw 'OpenSSH ssh.exe not found - install the OpenSSH Client before installing the tunnel.'
}

function Assert-StateDirectory {
    New-Item -ItemType Directory -Force -Path $StateDirectory | Out-Null
    # A private key ACL failure is a security failure, not a warning.
    try {
        $acl = Get-Acl -LiteralPath $StateDirectory
        $acl.SetAccessRuleProtection($true, $false)
        $system = New-Object System.Security.Principal.NTAccount('NT AUTHORITY\SYSTEM')
        $admins = New-Object System.Security.Principal.NTAccount('BUILTIN\Administrators')
        $inheritance = 'ContainerInherit,ObjectInherit'
        $acl.AddAccessRule((New-Object System.Security.AccessControl.FileSystemAccessRule($system, 'FullControl', $inheritance, 'None', 'Allow')))
        $acl.AddAccessRule((New-Object System.Security.AccessControl.FileSystemAccessRule($admins, 'FullControl', $inheritance, 'None', 'Allow')))
        Set-Acl -LiteralPath $StateDirectory -AclObject $acl
    } catch {
        throw "ACL hardening failed for private-key state directory '$StateDirectory': $($_.Exception.Message)"
    }
}

function Assert-SshConfigFileType {
    if (-not (Test-Path -LiteralPath $SshConfigPath -PathType Leaf)) {
        throw "Hardened ssh config must be a regular file: $SshConfigPath"
    }
    $item = Get-Item -LiteralPath $SshConfigPath -Force -ErrorAction Stop
    if ($item -isnot [System.IO.FileInfo] -or (($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0)) {
        throw "Hardened ssh config must be a non-reparse regular file: $SshConfigPath"
    }
}

function Assert-SshConfig {
    # -F must point at a real, zero-length regular file before any ssh invocation.
    Assert-SshConfigFileType
    $item = Get-Item -LiteralPath $SshConfigPath -Force -ErrorAction Stop
    if ($item.Length -ne 0) {
        throw "Hardened ssh config must be empty (found $($item.Length) bytes): $SshConfigPath"
    }
}

function Initialize-SshConfig {
    # Install owns this file and resets it rather than trusting prior contents.
    # Get-Item also sees a dangling reparse point that Test-Path can miss.
    $existingItem = Get-Item -LiteralPath $SshConfigPath -Force -ErrorAction SilentlyContinue
    if ($existingItem) { Assert-SshConfigFileType }
    [System.IO.File]::WriteAllBytes($SshConfigPath, [byte[]]@())
    Assert-SshConfig
}

function Get-DedicatedKey {
    if (Test-Path -LiteralPath $PrivateKeyPath) { return }
    $sshKeygen = (Get-Command ssh-keygen.exe -ErrorAction SilentlyContinue).Source
    if (-not $sshKeygen) { $sshKeygen = Join-Path $env:WINDIR 'System32\OpenSSH\ssh-keygen.exe' }
    if (-not (Test-Path -LiteralPath $sshKeygen)) { throw 'ssh-keygen.exe not found - OpenSSH Client is required.' }
    & $sshKeygen -t ed25519 -N '""' -f $PrivateKeyPath | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "ssh-keygen failed with exit code $LASTEXITCODE" }
    Write-TunnelLog "KEY_GENERATED key=$PrivateKeyPath"
}

function Get-PublicKey {
    if (-not (Test-Path -LiteralPath $PublicKeyPath)) { return '' }
    return (Get-Content -LiteralPath $PublicKeyPath -Raw).Trim()
}

function Resolve-KnownHosts {
    if ((Test-Path -LiteralPath $KnownHostsFile) -and (Get-Content -LiteralPath $KnownHostsFile).Count -gt 0) { return }
    if ($KnownHostsPath -and (Test-Path -LiteralPath $KnownHostsPath)) {
        Copy-Item -LiteralPath $KnownHostsPath -Destination $KnownHostsFile -Force
        Write-TunnelLog "KNOWN_HOSTS_IMPORTED path=$KnownHostsPath"
        return
    }
    $keyscan = (Get-Command ssh-keyscan.exe -ErrorAction SilentlyContinue).Source
    if (-not $keyscan) { $keyscan = Join-Path $env:WINDIR 'System32\OpenSSH\ssh-keyscan.exe' }
    if (-not (Test-Path -LiteralPath $keyscan)) { throw 'known_hosts is empty and ssh-keyscan is unavailable - provide -KnownHostsPath.' }
    $scan = & $keyscan -T 5 $RemoteHost 2>$null
    if ($LASTEXITCODE -ne 0 -or -not $scan) { throw "ssh-keyscan of $RemoteHost failed - provide -KnownHostsPath." }
    if ($HostKeyFingerprint) {
        if ($HostKeyFingerprint -notmatch '^SHA256:[A-Za-z0-9+/]{43}=?$') { throw '-HostKeyFingerprint must be an exact SHA256: OpenSSH fingerprint.' }
        $sshKeygen = (Get-Command ssh-keygen.exe -ErrorAction SilentlyContinue).Source
        if (-not $sshKeygen) { $sshKeygen = Join-Path $env:WINDIR 'System32\OpenSSH\ssh-keygen.exe' }
        if (-not (Test-Path -LiteralPath $sshKeygen)) { throw 'ssh-keygen.exe is required to verify -HostKeyFingerprint.' }
        $matched = $false
        foreach ($line in @($scan | Where-Object { $_ -match '^[^#\s]' })) {
            $tmp = Join-Path $StateDirectory ("fingerprint-probe-{0}.tmp" -f [guid]::NewGuid().ToString('N'))
            try {
                # ssh-keygen needs a complete known_hosts/public-key line, not
                # only the base64 body. -E sha256 makes comparison unambiguous.
                Set-Content -LiteralPath $tmp -Value $line -Encoding Ascii
                $fingerprintOutput = & $sshKeygen -lf $tmp -E sha256 2>$null
                if ($LASTEXITCODE -eq 0 -and (($fingerprintOutput -join ' ') -match ("(?<!\S){0}(?!\S)" -f [regex]::Escape($HostKeyFingerprint)))) {
                    $matched = $true
                    break
                }
            } finally {
                Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue
            }
        }
        if (-not $matched) { throw "ssh-keyscan host key fingerprint does not exactly match -HostKeyFingerprint ($HostKeyFingerprint) - refusing to write known_hosts." }
    }
    Set-Content -LiteralPath $KnownHostsFile -Value $scan -Encoding Ascii
    Write-TunnelLog "KNOWN_HOSTS_SCANNED host=$RemoteHost entries=$(@($scan).Count) pinned=$([bool]$HostKeyFingerprint)"
}

function Get-TunnelSshArgs([string]$SshPath) {
    return @(
        '-N', '-T', '-F', $SshConfigPath, '-i', $PrivateKeyPath,
        '-o', "UserKnownHostsFile=$KnownHostsFile", '-o', 'StrictHostKeyChecking=yes',
        '-o', 'BatchMode=yes', '-o', 'ExitOnForwardFailure=yes',
        '-o', "ServerAliveInterval=$ServerAliveIntervalSeconds", '-o', "ServerAliveCountMax=$ServerAliveCountMax",
        '-o', "ConnectTimeout=$ConnectTimeoutSeconds", '-o', 'IdentitiesOnly=yes',
        '-L', "${LocalBindAddress}:${LocalPort}:${RemoteBindAddress}:${RemotePort}", $TunnelTarget
    )
}

function Test-LocalListener {
    param([int]$Port = $LocalPort, [int]$ExpectedOwningProcess = 0, [switch]$RequireSshOwner)
    try {
        $listeners = @(Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction Stop)
        if ($listeners.Count -ne 1) { return [pscustomobject]@{ up = $false; reason = "expected one listener, found $($listeners.Count)"; owner_pid = $null } }
        $listener = $listeners[0]
        if ($listener.LocalAddress -ne $LocalBindAddress) { return [pscustomobject]@{ up = $false; reason = "listener address '$($listener.LocalAddress)' is not exact loopback '$LocalBindAddress'"; owner_pid = $listener.OwningProcess } }
        if ($ExpectedOwningProcess -gt 0 -and $listener.OwningProcess -ne $ExpectedOwningProcess) { return [pscustomobject]@{ up = $false; reason = "listener owner PID $($listener.OwningProcess) is not expected ssh PID $ExpectedOwningProcess"; owner_pid = $listener.OwningProcess } }
        if ($RequireSshOwner) {
            try { $owner = Get-Process -Id $listener.OwningProcess -ErrorAction Stop } catch { return [pscustomobject]@{ up = $false; reason = "cannot inspect listener owner PID $($listener.OwningProcess)"; owner_pid = $listener.OwningProcess } }
            if ([System.IO.Path]::GetFileName($owner.Path) -ine 'ssh.exe') { return [pscustomobject]@{ up = $false; reason = "listener owner '$($owner.Path)' is not ssh.exe"; owner_pid = $listener.OwningProcess } }
        }
        return [pscustomobject]@{ up = $true; reason = 'exact loopback listener owned by ssh'; owner_pid = $listener.OwningProcess }
    } catch { return [pscustomobject]@{ up = $false; reason = "Get-NetTCPConnection failed: $($_.Exception.Message)"; owner_pid = $null } }
}

function Get-TemporaryLoopbackPort {
    $listener = New-Object -TypeName System.Net.Sockets.TcpListener -ArgumentList ([System.Net.IPAddress]::Loopback), 0
    try { $listener.Start(); return ([System.Net.IPEndPoint]$listener.LocalEndpoint).Port } finally { $listener.Stop() }
}

function Test-SshAuthorization([string]$SshPath) {
    # A live process alone proves nothing: wait past ConnectTimeout and require
    # its PID to own one exact temporary 127.0.0.1 listener.
    Assert-SshConfig
    $probePort = Get-TemporaryLoopbackPort
    $probe = @(
        '-N', '-T', '-F', $SshConfigPath, '-i', $PrivateKeyPath,
        '-o', "UserKnownHostsFile=$KnownHostsFile", '-o', 'StrictHostKeyChecking=yes', '-o', 'BatchMode=yes',
        '-o', 'ExitOnForwardFailure=yes', '-o', "ConnectTimeout=$ConnectTimeoutSeconds", '-o', 'IdentitiesOnly=yes',
        '-L', "${LocalBindAddress}:${probePort}:${RemoteBindAddress}:${RemotePort}", $TunnelTarget
    )
    $process = $null
    try {
        $process = Start-Process -FilePath $SshPath -ArgumentList $probe -NoNewWindow -PassThru
        $deadline = (Get-Date).AddSeconds($ConnectTimeoutSeconds + 2)
        while ((Get-Date) -lt $deadline) {
            if ($process.HasExited) { return $false }
            $proof = Test-LocalListener -Port $probePort -ExpectedOwningProcess $process.Id
            if ($proof.up) { return $true }
            Start-Sleep -Milliseconds 250
        }
        return $false
    } finally {
        if ($process -and -not $process.HasExited) { try { $process.Kill() } catch { }; $process.WaitForExit() }
    }
}

function Get-SystemTaskArguments([string]$TaskScriptPath) {
    $q = { param($v) '"' + ($v -replace '"', '""') + '"' }
    return @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', (& $q $TaskScriptPath), '-Mode', 'supervise',
        '-TaskName', (& $q $TaskName), '-StateDirectory', (& $q $StateDirectory), '-RemoteHost', (& $q $RemoteHost),
        '-RemoteUser', (& $q $RemoteUser), '-LocalBindAddress', (& $q $LocalBindAddress), '-LocalPort', $LocalPort,
        '-RemoteBindAddress', (& $q $RemoteBindAddress), '-RemotePort', $RemotePort,
        '-ReconnectDelaySeconds', $ReconnectDelaySeconds, '-ReconnectMaxDelaySeconds', $ReconnectMaxDelaySeconds,
        '-ServerAliveIntervalSeconds', $ServerAliveIntervalSeconds, '-ServerAliveCountMax', $ServerAliveCountMax,
        '-ConnectTimeoutSeconds', $ConnectTimeoutSeconds, '-ListenerWaitSeconds', $ListenerWaitSeconds) -join ' '
}

function Register-TunnelTask {
    $psExe = Join-Path $env:WINDIR 'System32\WindowsPowerShell\v1.0\powershell.exe'
    if (-not (Test-Path -LiteralPath $psExe)) { throw "Windows PowerShell not found: $psExe" }
    $action = New-ScheduledTaskAction -Execute $psExe -Argument (Get-SystemTaskArguments $ScriptPath)
    $principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
    $trigger = New-ScheduledTaskTrigger -AtStartup
    $settingsArgs = @{ MultipleInstances = 'IgnoreNew'; ExecutionTimeLimit = ([TimeSpan]::Zero); StartWhenAvailable = $true }
    # Windows PowerShell 5.1 exposes these settings on supported Task Scheduler versions.
    if ((Get-Command New-ScheduledTaskSettingsSet).Parameters.ContainsKey('RestartCount')) {
        $settingsArgs.RestartCount = 3
        $settingsArgs.RestartInterval = (New-TimeSpan -Minutes 1)
    }
    $settings = New-ScheduledTaskSettingsSet @settingsArgs
    Register-ScheduledTask -TaskName $TaskName -Action $action -Principal $principal -Trigger $trigger -Settings $settings -Force | Out-Null
    Write-TunnelLog "TASK_REGISTERED name=$TaskName principal=SYSTEM trigger=AtStartup restart_on_failure=$($settingsArgs.ContainsKey('RestartCount'))"
}

function Start-TunnelTaskAndWait {
    Start-ScheduledTask -TaskName $TaskName -ErrorAction Stop
    $deadline = (Get-Date).AddSeconds($ListenerWaitSeconds)
    while ((Get-Date) -lt $deadline) {
        $listener = Test-LocalListener -RequireSshOwner
        if ($listener.up) { Write-TunnelLog "TASK_STARTED listener_up owner_pid=$($listener.owner_pid)"; return }
        Start-Sleep -Milliseconds 500
    }
    $listener = Test-LocalListener -RequireSshOwner
    throw "Task '$TaskName' started but exact loopback ssh listener $LocalBindAddress`:$LocalPort did not appear within $ListenerWaitSeconds seconds: $($listener.reason)"
}

function Invoke-Install {
    Assert-StateDirectory
    Initialize-SshConfig
    Get-DedicatedKey
    Resolve-KnownHosts
    $ssh = Resolve-SshBinary
    $pub = Get-PublicKey
    Write-Output ''
    Write-Output '==============================================================================='
    Write-Output ' Ralph IBKR tunnel - operator authorization required'
    Write-Output '==============================================================================='
    Write-Output " Public key: $PublicKeyPath"; Write-Output ''; Write-Output $pub; Write-Output ''
    Write-Output " Add exactly one restricted line to ralph-live $RemoteUser authorized_keys:"
    Write-Output ('   from="100.70.48.95",command="/bin/true",restrict,port-forwarding,permitopen="127.0.0.1:4001" ' + $pub)
    Write-Output '   (from= MUST match nt-windows Tailscale IP; command=/bin/true denies arbitrary exec; permitopen pins the only forward destination.)'
    Write-Output '=============================================================================='
    if (-not (Test-SshAuthorization $ssh)) {
        Write-TunnelLog 'AUTH_PROBE_FAILED - public key not yet authorized; refusing to install task'
        Write-Output 'AUTH|authorized=False'; Write-Output "FATAL|public key not authorized on $TunnelTarget - tunnel task was not installed."
        exit 2
    }
    Write-TunnelLog "AUTH_PROBE_OK user=$RemoteUser host=$RemoteHost"; Write-Output 'AUTH|authorized=True'
    Register-TunnelTask
    try {
        Start-TunnelTaskAndWait
    } catch {
        Write-TunnelLog "TASK_START_OR_LISTENER_FAILED name=$TaskName err=$($_.Exception.Message)"
        Write-Output "INSTALL|task=$TaskName start_or_listener_failed err=$($_.Exception.Message)"
        throw
    }
    Write-Output "INSTALL|task=$TaskName registered_started_listener_up=True"
}

function Invoke-Verify {
    $result = [ordered]@{ mode = 'verify'; task_name = $TaskName; state_directory = $StateDirectory; ssh_binary = ''; task_exists = $false; task_enabled = $false; last_task_result = $null; private_key_exists = (Test-Path -LiteralPath $PrivateKeyPath); ssh_config_valid = $false; ssh_config_reason = 'not checked'; known_hosts_entries = 0; listener_up = $false; listener_reason = 'not checked'; listener_owner_pid = $null; authorized = $false; verdict = 'error' }
    try { $result.ssh_binary = Resolve-SshBinary } catch { Write-Output 'VERIFY|ssh_binary=missing'; $script:ExitCode = 2; return }
    try { $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction Stop; $result.task_exists = $true; $result.task_enabled = ($task.State -ne 'Disabled'); $info = Get-ScheduledTaskInfo -TaskName $TaskName -ErrorAction SilentlyContinue; if ($info) { $result.last_task_result = $info.LastTaskResult } } catch { }
    try { Assert-SshConfig; $result.ssh_config_valid = $true; $result.ssh_config_reason = 'zero-length regular file' } catch { $result.ssh_config_reason = $_.Exception.Message }
    if (Test-Path -LiteralPath $KnownHostsFile) { $result.known_hosts_entries = @(Get-Content -LiteralPath $KnownHostsFile | Where-Object { $_ -and -not $_.StartsWith('#') }).Count }
    $listener = Test-LocalListener -RequireSshOwner
    $result.listener_up = $listener.up; $result.listener_reason = $listener.reason; $result.listener_owner_pid = $listener.owner_pid
    if ($result.private_key_exists -and $result.ssh_config_valid) { $result.authorized = Test-SshAuthorization $result.ssh_binary }
    $ok = ($result.task_exists -and $result.task_enabled -and $result.ssh_config_valid -and $result.listener_up -and $result.known_hosts_entries -gt 0 -and $result.authorized)
    $result.verdict = if ($ok) { 'ok' } elseif ($result.task_exists -or $result.listener_up) { 'degraded' } else { 'error' }
    if ($Json) { $result | ConvertTo-Json -Depth 5 } else { foreach ($key in @('task_name','task_exists','task_enabled','last_task_result','ssh_binary','private_key_exists','ssh_config_valid','ssh_config_reason','known_hosts_entries','listener_up','listener_reason','listener_owner_pid','authorized','verdict')) { Write-Output "VERIFY|$key=$($result[$key])" } }
    if ($result.verdict -eq 'ok') { $script:ExitCode = 0; return }
    if ($result.verdict -eq 'degraded') { $script:ExitCode = 1; return }
    $script:ExitCode = 2
}

function Invoke-Uninstall {
    $task = $null
    try {
        $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction Stop
    } catch {
        if ($_.CategoryInfo.Category -eq [System.Management.Automation.ErrorCategory]::ObjectNotFound) {
            Write-Output "UNINSTALL|task=$TaskName already_absent=True"
        } else {
            Write-Output "UNINSTALL|task=$TaskName lookup_failed err=$($_.Exception.Message)"
            Write-Output 'UNINSTALL|verdict=fail'
            $script:ExitCode = 2
            return
        }
    }
    if ($task) {
        try {
            Stop-ScheduledTask -TaskName $TaskName -ErrorAction Stop | Out-Null
            Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction Stop
            Write-TunnelLog "TASK_UNREGISTERED name=$TaskName"; Write-Output "UNINSTALL|task=$TaskName removed"
        } catch {
            Write-Output "UNINSTALL|task=$TaskName remove_failed err=$($_.Exception.Message)"
            Write-Output 'UNINSTALL|verdict=fail'
            $script:ExitCode = 2
            return
        }
    }
    $listener = Test-LocalListener -RequireSshOwner
    if ($listener.up) {
        Write-Output "UNINSTALL|listener_still_up=True owner_pid=$($listener.owner_pid)"
        Write-Output 'UNINSTALL|verdict=fail'
        $script:ExitCode = 2
        return
    }
    Write-Output "UNINSTALL|listener_still_up=False reason=$($listener.reason)"
    if ($RemoveState) {
        if (Test-Path -LiteralPath $StateDirectory) {
            try {
                Remove-Item -LiteralPath $StateDirectory -Recurse -Force -ErrorAction Stop
                Write-Output "UNINSTALL|state_removed=$StateDirectory"
            } catch {
                Write-Output "UNINSTALL|state_remove_failed err=$($_.Exception.Message)"
                Write-Output 'UNINSTALL|verdict=fail'
                $script:ExitCode = 2
                return
            }
        } else {
            Write-Output 'UNINSTALL|state_already_absent=True'
        }
    } else { Write-Output 'UNINSTALL|state_kept=True' }
    Write-Output 'UNINSTALL|verdict=ok'
    $script:ExitCode = 0
}

function Invoke-Supervise {
    $mutex = New-Object System.Threading.Mutex($false, $MutexName)
    $ownsMutex = $false
    try {
        try { $ownsMutex = $mutex.WaitOne(0) } catch [System.Threading.AbandonedMutexException] { $ownsMutex = $true; Write-TunnelLog 'SUPERVISE|abandoned mutex recovered after prior process termination' }
        if (-not $ownsMutex) { Write-TunnelLog 'SUPERVISE|another supervisor owns mutex; exiting'; $script:ExitCode = 0; return }
        Assert-SshConfig
        $ssh = Resolve-SshBinary; $sshArgs = Get-TunnelSshArgs $ssh; $delay = $ReconnectDelaySeconds; $iteration = 0
        while ($true) {
            $iteration++; if ($MaxIterations -gt 0 -and $iteration -gt $MaxIterations) { break }
            Write-TunnelLog "SUPERVISE|iteration=$iteration starting_ssh delay=$delay"
            $proc = Start-Process -FilePath $ssh -ArgumentList $sshArgs -NoNewWindow -PassThru
            # The child can reject authentication and exit before the first listener probe.
            # Keep a defined fail-closed result for the backoff log in that case.
            $listener = [pscustomobject]@{ up = $false; reason = 'ssh exited before listener was observed'; owner_pid = $null }
            $up = $false; $deadline = (Get-Date).AddSeconds($ListenerWaitSeconds)
            while ((Get-Date) -lt $deadline) {
                if ($proc.HasExited) { $listener.reason = "ssh exited before listener was observed (exit code $($proc.ExitCode))"; break }
                $listener = Test-LocalListener -ExpectedOwningProcess $proc.Id
                if ($listener.up) { $up = $true; break }
                Start-Sleep -Milliseconds 500
            }
            if ($up) {
                Write-TunnelLog "SUPERVISE|iteration=$iteration listener_up owner_pid=$($proc.Id)"; $delay = $ReconnectDelaySeconds
                $proc.WaitForExit(); Write-TunnelLog "SUPERVISE|iteration=$iteration ssh_exited code=$($proc.ExitCode)"
            } else {
                Write-TunnelLog "SUPERVISE|iteration=$iteration listener_not_up reason=$($listener.reason)"
                if (-not $proc.HasExited) { try { $proc.Kill() } catch { }; $proc.WaitForExit() }
                Start-Sleep -Seconds $delay; $delay = [Math]::Min($delay * 2, $ReconnectMaxDelaySeconds)
            }
        }
    } finally {
        if ($ownsMutex) { $mutex.ReleaseMutex() }
        $mutex.Dispose()
    }
    $script:ExitCode = 0
}

try {
    switch ($Mode) {
        'install' { Invoke-Install; exit 0 }
        'verify' { Invoke-Verify; exit $script:ExitCode }
        'uninstall' { Invoke-Uninstall; exit $script:ExitCode }
        'supervise' { Invoke-Supervise; exit $script:ExitCode }
    }
} catch {
    Write-Error $_
    if ($Mode -eq 'verify' -or $Mode -eq 'uninstall') { exit 2 }
    exit 1
}
