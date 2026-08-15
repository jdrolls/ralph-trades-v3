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
$PublicKeyPath = "$PrivateKeyPath.pub"
$KnownHostsFile = Join-Path $StateDirectory 'known_hosts'
$SshConfigPath = Join-Path $StateDirectory 'ssh_config'
$TunnelLogPath = Join-Path $StateDirectory 'tunnel.log'
$TunnelListenerStatePath = Join-Path $StateDirectory 'managed_tunnel_listener.json'
$TunnelTarget = "${RemoteUser}@${RemoteHost}"
$MutexName = 'Global\RalphIbkrTunnelSupervisor'

function Write-TunnelLog([string]$Message, [switch]$RequirePersistence) {
    $line = "{0} {1}" -f (Get-Date).ToString('o'), $Message
    Write-Output $line
    try {
        Add-Content -LiteralPath $TunnelLogPath -Value $line -Encoding UTF8 -ErrorAction Stop
    } catch {
        if ($RequirePersistence) {
            throw "Cannot append required tunnel diagnostic to '$TunnelLogPath': $($_.Exception.Message)"
        }
    }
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

function Assert-PrivateKeyAcl {
    if (-not (Test-Path -LiteralPath $PrivateKeyPath -PathType Leaf)) {
        throw "Dedicated private key is missing: $PrivateKeyPath"
    }
    $item = Get-Item -LiteralPath $PrivateKeyPath -Force -ErrorAction Stop
    if ($item -isnot [System.IO.FileInfo] -or (($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0)) {
        throw "Dedicated private key must be a non-reparse regular file: $PrivateKeyPath"
    }
    $systemSid = (New-Object System.Security.Principal.NTAccount('NT AUTHORITY\SYSTEM')).Translate([System.Security.Principal.SecurityIdentifier]).Value
    $adminsSid = (New-Object System.Security.Principal.NTAccount('BUILTIN\Administrators')).Translate([System.Security.Principal.SecurityIdentifier]).Value
    $acl = Get-Acl -LiteralPath $PrivateKeyPath -ErrorAction Stop
    if (-not $acl.AreAccessRulesProtected) { throw "Dedicated private key ACL is not protected: $PrivateKeyPath" }
    if ($acl.GetOwner([System.Security.Principal.SecurityIdentifier]).Value -ne $systemSid) { throw "Dedicated private key owner must be NT AUTHORITY\SYSTEM: $PrivateKeyPath" }
    $rules = @($acl.GetAccessRules($true, $true, [System.Security.Principal.SecurityIdentifier]))
    if ($rules.Count -ne 2) { throw "Dedicated private key ACL must contain exactly two ACEs: $PrivateKeyPath" }
    foreach ($sid in @($systemSid, $adminsSid)) {
        $matching = @($rules | Where-Object {
            $_.IdentityReference.Value -eq $sid -and
            $_.AccessControlType -eq [System.Security.AccessControl.AccessControlType]::Allow -and
            $_.FileSystemRights -eq [System.Security.AccessControl.FileSystemRights]::FullControl -and
            $_.InheritanceFlags -eq [System.Security.AccessControl.InheritanceFlags]::None -and
            $_.PropagationFlags -eq [System.Security.AccessControl.PropagationFlags]::None -and
            -not $_.IsInherited
        })
        if ($matching.Count -ne 1) { throw "Dedicated private key ACL must grant exactly one explicit FullControl ACE to SID ${sid}: $PrivateKeyPath" }
    }
}

function Set-PrivateKeyAcl {
    # The Administrator authorization probe runs before this hardening step.
    # Afterward SYSTEM owns the key and only SYSTEM plus Administrators can read it.
    try {
        $system = New-Object System.Security.Principal.NTAccount('NT AUTHORITY\SYSTEM')
        $admins = New-Object System.Security.Principal.NTAccount('BUILTIN\Administrators')
        $acl = New-Object System.Security.AccessControl.FileSecurity
        $acl.SetAccessRuleProtection($true, $false)
        $acl.SetOwner($system)
        $acl.AddAccessRule((New-Object System.Security.AccessControl.FileSystemAccessRule($system, 'FullControl', 'None', 'None', 'Allow')))
        $acl.AddAccessRule((New-Object System.Security.AccessControl.FileSystemAccessRule($admins, 'FullControl', 'None', 'None', 'Allow')))
        Set-Acl -LiteralPath $PrivateKeyPath -AclObject $acl -ErrorAction Stop
        Assert-PrivateKeyAcl
        Write-TunnelLog "KEY_ACL_HARDENED owner=SYSTEM aces=SYSTEM:FullControl,Administrators:FullControl"
    } catch {
        throw "Dedicated private key ACL hardening or validation failed for '$PrivateKeyPath': $($_.Exception.Message)"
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
    $sshKeygen = (Get-Command ssh-keygen.exe -ErrorAction SilentlyContinue).Source
    if (-not $sshKeygen) { $sshKeygen = Join-Path $env:WINDIR 'System32\OpenSSH\ssh-keygen.exe' }
    if (-not (Test-Path -LiteralPath $sshKeygen)) { throw 'ssh-keygen.exe not found - OpenSSH Client is required.' }
    if (-not (Test-Path -LiteralPath $PrivateKeyPath)) {
        & $sshKeygen -t ed25519 -N '""' -f $PrivateKeyPath | Out-Null
        if ($LASTEXITCODE -ne 0) { throw "ssh-keygen failed with exit code $LASTEXITCODE" }
        Write-TunnelLog "KEY_GENERATED key=$PrivateKeyPath"
    } elseif (-not (Test-Path -LiteralPath $PublicKeyPath)) {
        $publicKey = & $sshKeygen -y -f $PrivateKeyPath 2>$null
        if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace(($publicKey -join ''))) {
            throw "Existing dedicated private key has no recoverable public key: $PrivateKeyPath"
        }
        Set-Content -LiteralPath $PublicKeyPath -Value ($publicKey -join '') -Encoding Ascii
        Write-TunnelLog "PUBLIC_KEY_RECOVERED key=$PublicKeyPath"
    }
}

function Get-PublicKey {
    if (-not (Test-Path -LiteralPath $PublicKeyPath -PathType Leaf)) { throw "Dedicated public key is missing: $PublicKeyPath" }
    $publicKey = (Get-Content -LiteralPath $PublicKeyPath -Raw).Trim()
    if ([string]::IsNullOrWhiteSpace($publicKey)) { throw "Dedicated public key is empty: $PublicKeyPath" }
    return $publicKey
}

function Get-SshKeygenBinary {
    $sshKeygen = (Get-Command ssh-keygen.exe -ErrorAction SilentlyContinue).Source
    if (-not $sshKeygen) { $sshKeygen = Join-Path $env:WINDIR 'System32\OpenSSH\ssh-keygen.exe' }
    if (-not (Test-Path -LiteralPath $sshKeygen)) { throw 'ssh-keygen.exe is required to validate known_hosts.' }
    return $sshKeygen
}

function Get-TrustedKnownHostLines([string[]]$CandidateLines) {
    $explicit = @($CandidateLines | Where-Object { $_ -and $_ -match '^[^#\s]' })
    if ($explicit.Count -eq 0) { throw 'known_hosts contains no explicit host-key entries.' }
    if (-not $HostKeyFingerprint) { return $explicit }
    if ($HostKeyFingerprint -notmatch '^SHA256:[A-Za-z0-9+/]{43}=?$') { throw '-HostKeyFingerprint must be an exact SHA256: OpenSSH fingerprint.' }
    $sshKeygen = Get-SshKeygenBinary
    $matched = @()
    foreach ($line in $explicit) {
        $tmp = Join-Path $StateDirectory ("fingerprint-probe-{0}.tmp" -f [guid]::NewGuid().ToString('N'))
        try {
            # ssh-keygen needs a complete known_hosts/public-key line, not only its key body.
            Set-Content -LiteralPath $tmp -Value $line -Encoding Ascii
            $fingerprintOutput = & $sshKeygen -lf $tmp -E sha256 2>$null
            if ($LASTEXITCODE -eq 0 -and (($fingerprintOutput -join ' ') -match ("(?<!\S){0}(?!\S)" -f [regex]::Escape($HostKeyFingerprint)))) {
                $matched += $line
            }
        } finally {
            Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue
        }
    }
    if ($matched.Count -eq 0) { throw "known_hosts has no entry matching -HostKeyFingerprint ($HostKeyFingerprint)." }
    # Do not retain sibling algorithms or unrelated keys when a pin is supplied.
    return $matched
}

function Resolve-KnownHosts {
    $source = ''
    $sourceKind = ''
    if (Test-Path -LiteralPath $KnownHostsFile) {
        $source = @(Get-Content -LiteralPath $KnownHostsFile)
        $sourceKind = 'existing'
    } elseif ($KnownHostsPath -and (Test-Path -LiteralPath $KnownHostsPath)) {
        $source = @(Get-Content -LiteralPath $KnownHostsPath)
        $sourceKind = 'imported'
    } else {
        $keyscan = (Get-Command ssh-keyscan.exe -ErrorAction SilentlyContinue).Source
        if (-not $keyscan) { $keyscan = Join-Path $env:WINDIR 'System32\OpenSSH\ssh-keyscan.exe' }
        if (-not (Test-Path -LiteralPath $keyscan)) { throw 'known_hosts is empty and ssh-keyscan is unavailable - provide -KnownHostsPath.' }
        $source = @(& $keyscan -T 5 $RemoteHost 2>$null)
        if ($LASTEXITCODE -ne 0 -or -not $source) { throw "ssh-keyscan of $RemoteHost failed - provide -KnownHostsPath." }
        $sourceKind = 'scanned'
    }
    # Every source is processed by the same pin filter. In particular, an existing
    # file is never grandfathered when -HostKeyFingerprint is supplied.
    $trusted = @(Get-TrustedKnownHostLines $source)
    Set-Content -LiteralPath $KnownHostsFile -Value $trusted -Encoding Ascii
    Write-TunnelLog "KNOWN_HOSTS_$($sourceKind.ToUpperInvariant()) entries=$($trusted.Count) pinned=$([bool]$HostKeyFingerprint)"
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

function Invoke-AtomicSameVolumeReplace([string]$Source, [string]$Destination) {
    if (-not (Test-Path -LiteralPath $Source -PathType Leaf) -or -not (Test-Path -LiteralPath $Destination -PathType Leaf)) {
        throw 'Atomic replacement requires an existing regular source and destination file.'
    }
    $sourceDirectory = [System.IO.Path]::GetDirectoryName([System.IO.Path]::GetFullPath($Source))
    $destinationDirectory = [System.IO.Path]::GetDirectoryName([System.IO.Path]::GetFullPath($Destination))
    if (-not [string]::Equals($sourceDirectory, $destinationDirectory, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw 'Atomic replacement requires source and destination sibling files on the same volume.'
    }
    # File.Replace on Windows PowerShell 5.1 requires a non-null backup path.
    # This non-authoritative, unique sibling is only a swap artifact, never a rollback record.
    $swapBackup = Join-Path $destinationDirectory (".$([System.IO.Path]::GetFileName($Destination)).swap-backup-$([guid]::NewGuid().ToString('N'))")
    try {
        [System.IO.File]::Replace($Source, $Destination, $swapBackup)
    } catch {
        throw "Atomic replacement failed; any '$swapBackup' left by an interrupted replace is non-authoritative: $($_.Exception.Message)"
    }
    try {
        Remove-Item -LiteralPath $swapBackup -Force -ErrorAction Stop
    } catch {
        throw "Atomic replacement succeeded but cleanup failed for non-authoritative swap backup '$swapBackup': $($_.Exception.Message)"
    }
}

function Write-AtomicStateJson([object]$Value, [string]$Destination) {
    $temp = Join-Path $StateDirectory (".$([System.IO.Path]::GetFileName($Destination)).$([guid]::NewGuid().ToString('N')).tmp")
    $encoding = New-Object System.Text.UTF8Encoding($false)
    $stream = $null
    $writer = $null
    try {
        $stream = New-Object System.IO.FileStream($temp, [System.IO.FileMode]::CreateNew, [System.IO.FileAccess]::Write, [System.IO.FileShare]::None)
        $writer = New-Object System.IO.StreamWriter($stream, $encoding)
        $writer.Write(($Value | ConvertTo-Json -Depth 5))
        $writer.Flush(); $stream.Flush($true)
        $writer.Dispose(); $writer = $null
        $stream.Dispose(); $stream = $null
        if (Test-Path -LiteralPath $Destination) { Invoke-AtomicSameVolumeReplace $temp $Destination } else { [System.IO.File]::Move($temp, $Destination) }
    } finally {
        if ($writer) { $writer.Dispose() }
        if ($stream) { $stream.Dispose() }
        if (Test-Path -LiteralPath $temp) { Remove-Item -LiteralPath $temp -Force -ErrorAction SilentlyContinue }
    }
}

function Clear-ManagedTunnelListener([string]$Reason) {
    Write-AtomicStateJson ([ordered]@{ status = 'stale'; reason = $Reason; stale_at = (Get-Date).ToString('o') }) $TunnelListenerStatePath
}

function Write-ManagedTunnelListener([System.Diagnostics.Process]$Process) {
    Write-AtomicStateJson ([ordered]@{
        status = 'active'
        ssh_pid = $Process.Id
        supervisor_pid = $PID
        local_endpoint = "${LocalBindAddress}:${LocalPort}"
        remote_endpoint = "${RemoteBindAddress}:${RemotePort}"
        remote_target = $TunnelTarget
        private_key_path = $PrivateKeyPath
        ssh_config_path = $SshConfigPath
        written_at = (Get-Date).ToString('o')
    }) $TunnelListenerStatePath
}

function Test-CommandLineArgument([string]$CommandLine, [string]$Flag, [string]$Value) {
    $flagPattern = [regex]::Escape($Flag)
    $valuePattern = [regex]::Escape($Value)
    $quotedValuePattern = [regex]::Escape('"') + $valuePattern + [regex]::Escape('"')
    return $CommandLine -match ("(?<!\S){0}\s+(?:{1}|{2})(?!\S)" -f $flagPattern, $quotedValuePattern, $valuePattern)
}

function Test-ManagedTunnelListener {
    try {
        if (-not (Test-Path -LiteralPath $TunnelListenerStatePath -PathType Leaf)) { return [pscustomobject]@{ up = $false; reason = 'managed listener state is missing'; owner_pid = $null } }
        $state = Get-Content -LiteralPath $TunnelListenerStatePath -Raw | ConvertFrom-Json
        if ($state.status -ne 'active') { return [pscustomobject]@{ up = $false; reason = "managed listener state is $($state.status)"; owner_pid = $null } }
        $expectedEndpoint = "${LocalBindAddress}:${LocalPort}"
        $expectedRemote = "${RemoteBindAddress}:${RemotePort}"
        if ([int]$state.ssh_pid -le 0 -or [int]$state.supervisor_pid -le 0 -or $state.local_endpoint -ne $expectedEndpoint -or $state.remote_endpoint -ne $expectedRemote -or $state.remote_target -ne $TunnelTarget -or $state.private_key_path -ne $PrivateKeyPath -or $state.ssh_config_path -ne $SshConfigPath) {
            return [pscustomobject]@{ up = $false; reason = 'managed listener state does not match this tunnel contract'; owner_pid = $null }
        }
        $listener = Test-LocalListener -ExpectedOwningProcess ([int]$state.ssh_pid)
        if (-not $listener.up) { return $listener }
        $supervisor = Get-CimInstance Win32_Process -Filter "ProcessId = $([int]$state.supervisor_pid)" -ErrorAction Stop
        if (-not $supervisor -or [string]::IsNullOrWhiteSpace($supervisor.CommandLine)) { return [pscustomobject]@{ up = $false; reason = 'cannot inspect managed supervisor command line'; owner_pid = $listener.owner_pid } }
        if (-not (Test-CommandLineArgument $supervisor.CommandLine '-File' $ScriptPath) -or -not (Test-CommandLineArgument $supervisor.CommandLine '-Mode' 'supervise')) {
            return [pscustomobject]@{ up = $false; reason = 'managed supervisor command line does not match this tunnel contract'; owner_pid = $listener.owner_pid }
        }
        $process = Get-CimInstance Win32_Process -Filter "ProcessId = $([int]$state.ssh_pid)" -ErrorAction Stop
        if (-not $process -or [string]::IsNullOrWhiteSpace($process.CommandLine)) { return [pscustomobject]@{ up = $false; reason = 'cannot inspect managed ssh command line'; owner_pid = $listener.owner_pid } }
        $forward = "${LocalBindAddress}:${LocalPort}:${RemoteBindAddress}:${RemotePort}"
        if (-not (Test-CommandLineArgument $process.CommandLine '-F' $SshConfigPath) -or -not (Test-CommandLineArgument $process.CommandLine '-i' $PrivateKeyPath) -or -not (Test-CommandLineArgument $process.CommandLine '-L' $forward) -or -not ($process.CommandLine -match ("(?<!\S){0}(?!\S)" -f [regex]::Escape($TunnelTarget)))) {
            return [pscustomobject]@{ up = $false; reason = 'managed ssh command line does not match the exact tunnel contract'; owner_pid = $listener.owner_pid }
        }
        return [pscustomobject]@{ up = $true; reason = 'supervisor-managed exact ssh tunnel listener'; owner_pid = $listener.owner_pid }
    } catch { return [pscustomobject]@{ up = $false; reason = "managed listener proof failed: $($_.Exception.Message)"; owner_pid = $null } }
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
        $listener = Test-ManagedTunnelListener
        if ($listener.up) { Write-TunnelLog "TASK_STARTED managed_listener_up owner_pid=$($listener.owner_pid)"; return }
        Start-Sleep -Milliseconds 500
    }
    $listener = Test-ManagedTunnelListener
    throw "Task '$TaskName' started but supervisor-managed exact ssh listener $LocalBindAddress`:$LocalPort did not appear within $ListenerWaitSeconds seconds: $($listener.reason)"
}

function Get-TunnelTaskSnapshot {
    try {
        $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction Stop
        return [pscustomobject]@{ exists = $true; xml = (Export-ScheduledTask -TaskName $TaskName -ErrorAction Stop); was_running = ($task.State -eq 'Running') }
    } catch {
        if ($_.CategoryInfo.Category -eq [System.Management.Automation.ErrorCategory]::ObjectNotFound) { return [pscustomobject]@{ exists = $false; xml = $null; was_running = $false } }
        throw "Cannot snapshot existing task '$TaskName': $($_.Exception.Message)"
    }
}

function Restore-TunnelTask([object]$Snapshot, [bool]$ReplacementRegistered) {
    try {
        # A failed listener proof can leave the newly registered SYSTEM task alive.
        # Stop that replacement before either unregistering it or restoring prior XML.
        if ($ReplacementRegistered) {
            Stop-ScheduledTask -TaskName $TaskName -ErrorAction Stop | Out-Null
            Write-TunnelLog "TASK_ROLLBACK_STOPPED_REPLACEMENT name=$TaskName"
        }
        if ($Snapshot.exists) {
            Register-ScheduledTask -TaskName $TaskName -Xml $Snapshot.xml -Force -ErrorAction Stop | Out-Null
            if ($Snapshot.was_running) { Start-ScheduledTask -TaskName $TaskName -ErrorAction Stop }
            Write-TunnelLog "TASK_ROLLBACK_RESTORED name=$TaskName was_running=$($Snapshot.was_running)"
        } elseif ($ReplacementRegistered) {
            Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction Stop
            Write-TunnelLog "TASK_ROLLBACK_REMOVED_NEW name=$TaskName"
        }
    } catch {
        throw "Tunnel task rollback failed for '$TaskName': $($_.Exception.Message)"
    }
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
    # Do not harden earlier: this bounded probe deliberately proves the elevated
    # Administrator can use a newly generated key before SYSTEM takes ownership.
    Set-PrivateKeyAcl
    $snapshot = Get-TunnelTaskSnapshot
    $replacementRegistered = $false
    try {
        Register-TunnelTask
        $replacementRegistered = $true
        Start-TunnelTaskAndWait
    } catch {
        $installError = $_.Exception.Message
        Write-TunnelLog "TASK_START_OR_LISTENER_FAILED name=$TaskName err=$installError"
        try { Restore-TunnelTask $snapshot $replacementRegistered } catch { throw "Install failed: $installError; rollback also failed: $($_.Exception.Message)" }
        Write-Output "INSTALL|task=$TaskName start_or_listener_failed err=$installError"
        throw "Install failed and task state was rolled back: $installError"
    }
    Write-Output "INSTALL|task=$TaskName registered_started_listener_up=True"
}

function Invoke-Verify {
    $result = [ordered]@{ mode = 'verify'; task_name = $TaskName; state_directory = $StateDirectory; ssh_binary = ''; task_exists = $false; task_enabled = $false; last_task_result = $null; private_key_exists = (Test-Path -LiteralPath $PrivateKeyPath); private_key_acl_valid = $false; private_key_acl_reason = 'not checked'; ssh_config_valid = $false; ssh_config_reason = 'not checked'; known_hosts_entries = 0; listener_up = $false; listener_reason = 'not checked'; listener_owner_pid = $null; managed_listener_up = $false; managed_listener_reason = 'not checked'; authorized = $false; verdict = 'error' }
    try { $result.ssh_binary = Resolve-SshBinary } catch { Write-Output 'VERIFY|ssh_binary=missing'; $script:ExitCode = 2; return }
    try { $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction Stop; $result.task_exists = $true; $result.task_enabled = ($task.State -ne 'Disabled'); $info = Get-ScheduledTaskInfo -TaskName $TaskName -ErrorAction SilentlyContinue; if ($info) { $result.last_task_result = $info.LastTaskResult } } catch { }
    try { Assert-PrivateKeyAcl; $result.private_key_acl_valid = $true; $result.private_key_acl_reason = 'SYSTEM owner; exact SYSTEM and Administrators FullControl ACEs' } catch { $result.private_key_acl_reason = $_.Exception.Message }
    try { Assert-SshConfig; $result.ssh_config_valid = $true; $result.ssh_config_reason = 'zero-length regular file' } catch { $result.ssh_config_reason = $_.Exception.Message }
    if (Test-Path -LiteralPath $KnownHostsFile) { $result.known_hosts_entries = @(Get-Content -LiteralPath $KnownHostsFile | Where-Object { $_ -and -not $_.StartsWith('#') }).Count }
    $listener = Test-ManagedTunnelListener
    $result.listener_up = $listener.up; $result.listener_reason = $listener.reason; $result.listener_owner_pid = $listener.owner_pid
    $result.managed_listener_up = $listener.up; $result.managed_listener_reason = $listener.reason
    if ($result.private_key_exists -and $result.private_key_acl_valid -and $result.ssh_config_valid) { $result.authorized = Test-SshAuthorization $result.ssh_binary }
    $ok = ($result.task_exists -and $result.task_enabled -and $result.private_key_acl_valid -and $result.ssh_config_valid -and $result.managed_listener_up -and $result.known_hosts_entries -gt 0 -and $result.authorized)
    $result.verdict = if ($ok) { 'ok' } elseif ($result.task_exists -or $result.listener_up) { 'degraded' } else { 'error' }
    if ($Json) { $result | ConvertTo-Json -Depth 5 } else { foreach ($key in @('task_name','task_exists','task_enabled','last_task_result','ssh_binary','private_key_exists','private_key_acl_valid','private_key_acl_reason','ssh_config_valid','ssh_config_reason','known_hosts_entries','listener_up','listener_reason','listener_owner_pid','managed_listener_up','managed_listener_reason','authorized','verdict')) { Write-Output "VERIFY|$key=$($result[$key])" } }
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
    $mutex = $null
    $ownsMutex = $false
    $sshLaunchAttempted = $false
    # This is the only process eligible for supervisor cleanup. It is assigned
    # directly from Start-Process and cleared once that exact child has exited.
    $activeSshProcess = $null
    try {
        $mutex = New-Object System.Threading.Mutex($false, $MutexName)
        try { $ownsMutex = $mutex.WaitOne(0) } catch [System.Threading.AbandonedMutexException] { $ownsMutex = $true; Write-TunnelLog 'SUPERVISE|abandoned mutex recovered after prior process termination' }
        if (-not $ownsMutex) { Write-TunnelLog 'SUPERVISE|another supervisor owns mutex; exiting'; $script:ExitCode = 0; return }
        Assert-SshConfig
        Assert-PrivateKeyAcl
        $ssh = Resolve-SshBinary; $sshArgs = Get-TunnelSshArgs $ssh; $delay = $ReconnectDelaySeconds; $iteration = 0
        while ($true) {
            $iteration++; if ($MaxIterations -gt 0 -and $iteration -gt $MaxIterations) { break }
            Clear-ManagedTunnelListener "before_child_launch iteration=$iteration"
            Write-TunnelLog "SUPERVISE|iteration=$iteration starting_ssh delay=$delay"
            $sshLaunchAttempted = $true
            $activeSshProcess = Start-Process -FilePath $ssh -ArgumentList $sshArgs -NoNewWindow -PassThru
            # The child can reject authentication and exit before the first listener probe.
            # Keep a defined fail-closed result for the backoff log in that case.
            $listener = [pscustomobject]@{ up = $false; reason = 'ssh exited before listener was observed'; owner_pid = $null }
            $up = $false; $deadline = (Get-Date).AddSeconds($ListenerWaitSeconds)
            while ((Get-Date) -lt $deadline) {
                if ($activeSshProcess.HasExited) { $listener.reason = "ssh exited before listener was observed (exit code $($activeSshProcess.ExitCode))"; break }
                $listener = Test-LocalListener -ExpectedOwningProcess $activeSshProcess.Id
                if ($listener.up) { $up = $true; break }
                Start-Sleep -Milliseconds 500
            }
            if ($up) {
                # Persist state only after the exact child PID is proven to own the listener.
                Write-ManagedTunnelListener $activeSshProcess
                Write-TunnelLog "SUPERVISE|iteration=$iteration listener_up owner_pid=$($activeSshProcess.Id)"; $delay = $ReconnectDelaySeconds
                $childProcessId = $activeSshProcess.Id
                $activeSshProcess.WaitForExit()
                $childExitCode = $activeSshProcess.ExitCode
                $activeSshProcess = $null
                Clear-ManagedTunnelListener "child_exit iteration=$iteration pid=$childProcessId"
                Write-TunnelLog "SUPERVISE|iteration=$iteration ssh_exited code=$childExitCode"
            } else {
                Write-TunnelLog "SUPERVISE|iteration=$iteration listener_not_up reason=$($listener.reason)"
                $childProcessId = $activeSshProcess.Id
                if (-not $activeSshProcess.HasExited) { $activeSshProcess.Kill(); $activeSshProcess.WaitForExit() }
                $activeSshProcess = $null
                Clear-ManagedTunnelListener "child_not_ready_or_exited iteration=$iteration pid=$childProcessId"
                Start-Sleep -Seconds $delay; $delay = [Math]::Min($delay * 2, $ReconnectMaxDelaySeconds)
            }
        }
    } catch {
        $supervisorError = $_
        $phase = if ($sshLaunchAttempted) { 'runtime' } else { 'pre_loop_or_ssh_launch' }
        # Only the direct Start-Process child is eligible for exceptional cleanup.
        # Complete that cleanup before any required logging can throw.
        if ($activeSshProcess) {
            $exceptionalChildProcessId = $activeSshProcess.Id
            try {
                if (-not $activeSshProcess.HasExited) {
                    $activeSshProcess.Kill()
                    $activeSshProcess.WaitForExit()
                    Write-TunnelLog "SUPERVISE|EXCEPTIONAL_CHILD_CLEANUP pid=$exceptionalChildProcessId action=killed_waited"
                } else {
                    $activeSshProcess.WaitForExit()
                    Write-TunnelLog "SUPERVISE|EXCEPTIONAL_CHILD_CLEANUP pid=$exceptionalChildProcessId action=already_exited"
                }
            } catch {
                Write-TunnelLog "SUPERVISE|EXCEPTIONAL_CHILD_CLEANUP pid=$exceptionalChildProcessId action=failed err=$($_.Exception.Message)"
            } finally {
                $activeSshProcess = $null
            }
        }
        try {
            Write-TunnelLog "SUPERVISE|FATAL phase=$phase err=$($supervisorError.Exception.Message)" -RequirePersistence
        } catch {
            $fatalLogError = $_
            # Console stderr is non-terminating and preserves the original supervisor error.
            try {
                [Console]::Error.WriteLine("SUPERVISE|FATAL_DIAGNOSTIC_PERSISTENCE_FAILED err=$($fatalLogError.Exception.Message)")
            } catch {
                # Stderr reporting is best effort; never mask the supervisor error.
                $null = $_.Exception
            }
        }
        throw $supervisorError
    } finally {
        if ($ownsMutex) { Clear-ManagedTunnelListener 'supervisor_exit'; $mutex.ReleaseMutex() }
        if ($mutex) { $mutex.Dispose() }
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
