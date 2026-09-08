[CmdletBinding()]
param(
    [string]$TaskName = 'RalphNtSimProvision',
    [string]$InstallDirectory = "$env:ProgramData\Ralph\NtProvisioning"
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

# These files belonged to the old mutating provisioning path. They are moved
# out of the install boundary before stale-process discovery; read-only probes
# may be reinstalled from the verified staging set below.
$mutatingStaleComponents = @(
    'Provision-SimRalphAccounts.ps1',
    'complete_nt_sim_dialog.py',
    'create_nt_sim_from_open_menu.py',
    'dismiss_nt_notice.py',
    'Invoke-CapacityStage.ps1',
    'open_nt_accounts_context.py',
    'probe_nt_ahk_menu.py',
    'probe_nt_ahk_select.py',
    'probe_nt_connections_menu.py',
    'provision_nt_pywinauto.py',
    'Recover-RalphNtProvisionDialog.ps1',
    'reconnect_tradify_ui.py',
    'restart_ninjatrader_ui.py'
)

function Install-AtomicFile {
    param(
        [Parameter(Mandatory = $true)][string]$Source,
        [Parameter(Mandatory = $true)][string]$Destination
    )
    if (Test-Path -LiteralPath $Destination) {
        [System.IO.File]::Replace($Source, $Destination, $null, $true)
    } else {
        Move-Item -LiteralPath $Source -Destination $Destination
    }
}

function Install-DenyOnlyWrapper {
    param(
        [Parameter(Mandatory = $true)][string]$Path
    )
    $parent = Split-Path -LiteralPath $Path -Parent
    if ([string]::IsNullOrWhiteSpace($parent)) {
        throw "Deny-only wrapper path has no parent directory: $Path"
    }
    New-Item -ItemType Directory -Force -Path $parent | Out-Null
    $temporaryPath = Join-Path $parent ".deny-only-$([guid]::NewGuid().ToString('N')).ps1"
    try {
        @'
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
[Console]::Error.WriteLine('CAPABILITY_UNAVAILABLE: provisioning wrapper is being migrated and is deny-only.')
exit 3
'@ | Set-Content -LiteralPath $temporaryPath -Encoding UTF8
        Install-AtomicFile -Source $temporaryPath -Destination $Path
        $installed = Get-Content -LiteralPath $Path -Raw
        if ($installed -notmatch 'CAPABILITY_UNAVAILABLE' -or
            $installed -match 'Register-ScheduledTask|Start-ScheduledTask|schtasks|Provision-SimRalphAccounts') {
            throw "Deny-only wrapper verification failed: $Path"
        }
    } finally {
        if (Test-Path -LiteralPath $temporaryPath) {
            Remove-Item -LiteralPath $temporaryPath -Force -ErrorAction Stop
        }
    }
}

function Quarantine-StaleComponents {
    param(
        [Parameter(Mandatory = $true)][string[]]$InstallDirectories
    )
    foreach ($installDirectory in $InstallDirectories) {
        $quarantineDirectory = Join-Path $installDirectory ".quarantine-$([guid]::NewGuid().ToString('N'))"
        New-Item -ItemType Directory -Force -Path $quarantineDirectory | Out-Null
        foreach ($component in $mutatingStaleComponents) {
            $source = Join-Path $installDirectory $component
            if (-not (Test-Path -LiteralPath $source -PathType Leaf)) { continue }
            $quarantineDestination = Join-Path $quarantineDirectory $component
            Move-Item -LiteralPath $source -Destination $quarantineDestination -Force -ErrorAction Stop
            # A quarantine directory is not a security boundary. Remove each
            # mutator; if an open handle prevents deletion, replace its ACL with
            # an explicit Everyone deny for read/execute and verify that deny.
            try {
                Remove-Item -LiteralPath $quarantineDestination -Force -ErrorAction Stop
            } catch {
                $deleteError = $_
                try {
                    $acl = Get-Acl -LiteralPath $quarantineDestination -ErrorAction Stop
                    $denyRule = New-Object System.Security.AccessControl.FileSystemAccessRule('Everyone','ReadAndExecute','Deny')
                    $acl.SetAccessRule($denyRule)
                    Set-Acl -LiteralPath $quarantineDestination -AclObject $acl -ErrorAction Stop
                    $verifiedAcl = Get-Acl -LiteralPath $quarantineDestination -ErrorAction Stop
                    $verifiedDeny = @($verifiedAcl.Access | Where-Object {
                        $_.IdentityReference -match 'Everyone' -and
                        $_.AccessControlType -eq 'Deny' -and
                        (($_.FileSystemRights -band [System.Security.AccessControl.FileSystemRights]::ReadAndExecute) -eq [System.Security.AccessControl.FileSystemRights]::ReadAndExecute)
                    })
                    if ($verifiedDeny.Count -eq 0) {
                        throw "ACL deny verification found no Everyone ReadAndExecute deny rule."
                    }
                } catch {
                    throw "Unable to delete or deny execution for quarantined mutator '$quarantineDestination'. Delete error: $($deleteError.Exception.Message); ACL error: $($_.Exception.Message)"
                }
            }
        }
        # Keep the path available to process discovery until all captured
        # command lines have been checked; it contains no runnable mutators.
        $quarantineDirectory
    }
}

function Get-ExistingScheduledTask {
    param(
        [Parameter(Mandatory = $true)][string]$Name
    )
    try {
        return Get-ScheduledTask -TaskName $Name -ErrorAction Stop
    } catch {
        # Absence is the only expected lookup failure. Every other discovery
        # error is uncertainty about the revocation boundary and must abort.
        if ($_.FullyQualifiedErrorId -like 'CmdletizationQuery_NotFound_TaskName,*' -or
            $_.FullyQualifiedErrorId -like 'NoMatchingScheduledTask,*') {
            return $null
        }
        throw
    }
}

function Revoke-ScheduledTaskFailClosed {
    param(
        [Parameter(Mandatory = $true)][string]$Name
    )
    $errors = [System.Collections.Generic.List[string]]::new()
    $notFound = @(
        'CmdletizationQuery_NotFound_TaskName,*',
        'NoMatchingScheduledTask,*',
        'ScheduledTaskNotFound,*'
    )
    $task = $null
    try {
        $task = Get-ScheduledTask -TaskName $Name -ErrorAction Stop
    } catch {
        if ($notFound -notcontains $_.FullyQualifiedErrorId -and
            $_.FullyQualifiedErrorId -notlike 'CmdletizationQuery_NotFound_TaskName,*' -and
            $_.FullyQualifiedErrorId -notlike 'NoMatchingScheduledTask,*') {
            $errors.Add("task lookup failed: $($_.Exception.Message)")
        }
    }
    # Retry every revocation operation by name, without parsing an untrusted
    # action. This is the catch-path defense for lookup, parse, and registration
    # failures: an enabled custom task must not survive an installer failure.
    foreach ($step in @(
        @{ Label = 'disable'; Action = { Disable-ScheduledTask -TaskName $Name -ErrorAction Stop | Out-Null } },
        @{ Label = 'stop'; Action = { Stop-ScheduledTask -TaskName $Name -ErrorAction Stop | Out-Null } },
        @{ Label = 'unregister'; Action = { Unregister-ScheduledTask -TaskName $Name -Confirm:$false -ErrorAction Stop } }
    )) {
        try {
            & $step.Action
        } catch {
            if ($_.FullyQualifiedErrorId -notlike 'CmdletizationQuery_NotFound_TaskName,*' -and
                $_.FullyQualifiedErrorId -notlike 'NoMatchingScheduledTask,*' -and
                $_.FullyQualifiedErrorId -notlike 'ScheduledTaskNotFound,*') {
                $errors.Add("$($step.Label) failed: $($_.Exception.Message)")
            }
        }
    }
    try {
        $remaining = Get-ScheduledTask -TaskName $Name -ErrorAction Stop
        if ($null -ne $remaining) {
            $errors.Add("scheduled task '$Name' remains after fail-closed revocation")
        }
    } catch {
        if ($_.FullyQualifiedErrorId -notlike 'CmdletizationQuery_NotFound_TaskName,*' -and
            $_.FullyQualifiedErrorId -notlike 'NoMatchingScheduledTask,*' -and
            $_.FullyQualifiedErrorId -notlike 'ScheduledTaskNotFound,*') {
            $errors.Add("post-revocation task lookup failed: $($_.Exception.Message)")
        }
    }
    if ($errors.Count -gt 0) {
        throw "Fail-closed scheduled-task revocation for '$Name' was inconclusive: $($errors -join '; ')"
    }
}

function Stop-StaleProvisioningProcesses {
    param(
        [Parameter(Mandatory = $true)][string[]]$InstallDirectories
    )
    # Stopping a scheduled task does not guarantee that a PowerShell/cmd/python
    # child already launched by the old wrapper is gone. Discover known wrapper
    # and provisioning-component command lines even when no task remains, then
    # walk descendants and terminate the complete captured tree while the
    # installed wrapper is already deny-only. Never match this installer itself
    # by its own script path.
    $processes = @(Get-CimInstance -ClassName Win32_Process -ErrorAction Stop)
    $knownStaleComponents = @(
        'Invoke-RalphNtProvisionRequest.ps1',
        'Provision-SimRalphAccounts.ps1',
        'complete_nt_sim_dialog.py',
        'create_nt_sim_from_open_menu.py',
        'dismiss_nt_notice.py',
        'Inspect-NinjaTraderUi.ps1',
        'Invoke-CapacityStage.ps1',
        'open_nt_accounts_context.py',
        'probe_nt_ahk_menu.py',
        'probe_nt_ahk_select.py',
        'probe_nt_connections_menu.py',
        'probe_nt_pywinauto.py',
        'provision_nt_pywinauto.py',
        'reconnect_tradify_ui.py',
        'Recover-RalphNtProvisionDialog.ps1',
        'restart_ninjatrader_ui.py',
        'capture_nt_desktop.py',
        'Set-RalphNtProvisionRequest.ps1'
    )
    $knownStalePaths = @(
        foreach ($installDirectory in $InstallDirectories) {
            foreach ($component in $knownStaleComponents) {
                Join-Path $installDirectory $component
            }
        }
    )
    if ($knownStalePaths.Count -eq 0) {
        throw 'No provisioning component paths were available for stale-process discovery.'
    }
    $stalePattern = '(?:' + (($knownStalePaths | ForEach-Object { [regex]::Escape($_) }) -join '|') + ')'
    $currentProcessId = [int]$PID
    $rootIds = @(
        $processes |
            Where-Object {
                [int]$_.ProcessId -ne $currentProcessId -and
                $null -ne $_.CommandLine -and
                $_.CommandLine -match $stalePattern
            } |
            ForEach-Object { [int]$_.ProcessId } |
            Select-Object -Unique
    )
    $allIds = @($rootIds)
    $frontier = @($rootIds)
    while ($frontier.Count -gt 0) {
        $children = @(
            $processes |
                Where-Object {
                    $frontier -contains [int]$_.ParentProcessId -and
                    $allIds -notcontains [int]$_.ProcessId
                } |
                ForEach-Object { [int]$_.ProcessId } |
                Select-Object -Unique
        )
        if ($children.Count -eq 0) { break }
        $allIds += $children
        $frontier = $children
    }
    for ($index = $allIds.Count - 1; $index -ge 0; $index--) {
        $processId = [int]$allIds[$index]
        if ($processId -eq $currentProcessId) {
            throw "Stale provisioning process tree includes the installer process ($processId)."
        }
        try {
            Stop-Process -Id $processId -Force -ErrorAction Stop
        } catch {
            throw "Failed to stop stale provisioning process ${processId}: $($_.Exception.Message)"
        }
    }
    # Re-enumerate every captured root and descendant. A root-only check misses
    # orphaned children; any surviving PID or discovery failure fails closed.
    $remaining = @(Get-CimInstance -ClassName Win32_Process -ErrorAction Stop |
        Where-Object { $allIds -contains [int]$_.ProcessId })
    if ($remaining.Count -gt 0) {
        $remainingIds = ($remaining | ForEach-Object { [int]$_.ProcessId }) -join ','
        throw "Stale provisioning process tree remains for install directories '$($InstallDirectories -join ';')' (PIDs: $remainingIds)."
    }
}

# The installer is elevated, so the requested install directory is the only
# approved provisioning root. Canonicalize it once and use a separator-aware
# prefix check for every stale task action; a matching basename is not authority
# to write anywhere else on disk.
$approvedProvisioningRoot = [System.IO.Path]::GetFullPath($InstallDirectory)
$approvedProvisioningRootPrefix = $approvedProvisioningRoot
if (-not $approvedProvisioningRootPrefix.EndsWith([System.IO.Path]::DirectorySeparatorChar) -and
    -not $approvedProvisioningRootPrefix.EndsWith([System.IO.Path]::AltDirectorySeparatorChar)) {
    $approvedProvisioningRootPrefix += [System.IO.Path]::DirectorySeparatorChar
}
$wrapperPath = Join-Path $approvedProvisioningRoot 'Invoke-RalphNtProvisionRequest.ps1'
$staleInstallDirectories = @($approvedProvisioningRoot)
try {
    New-Item -ItemType Directory -Force -Path $approvedProvisioningRoot | Out-Null
    # Establish the deny-only boundary before task lookup, stale-process
    # discovery, or any other operation that can fail. A later failure repeats
    # this replacement in the catch block, so the installed entrypoint cannot
    # fall back to the old mutating wrapper.
    Install-DenyOnlyWrapper -Path $wrapperPath

    $existingTask = Get-ExistingScheduledTask -Name $TaskName
    if ($null -ne $existingTask) {
        # Disable before parsing or revoking the old action. If inspection is
        # ambiguous, the task is already deny-only and the catch path preserves
        # that boundary rather than proceeding on guessed data.
        Disable-ScheduledTask -TaskName $TaskName -ErrorAction Stop | Out-Null
        $actionValidationError = $null
        $existingAction = $null
        try {
            $existingAction = @($existingTask.Actions) | Select-Object -First 1
            if ($null -eq $existingAction -or [string]::IsNullOrWhiteSpace([string]$existingAction.Execute)) {
                throw "Existing scheduled task '$TaskName' action could not be inspected."
            }
            $executeLeaf = [System.IO.Path]::GetFileName(([string]$existingAction.Execute).Trim('"'))
            if ($executeLeaf -ine 'powershell.exe' -and $executeLeaf -ine 'powershell') {
                throw "Existing scheduled task '$TaskName' uses an unreviewed executable: $($existingAction.Execute)"
            }
            $fileMatch = [regex]::Match(
                [string]$existingAction.Arguments,
                '(?i)(?:^|\s)-File\s+(?:"([^"]+)"|''([^'']+)''|(\S+))'
            )
            if (-not $fileMatch.Success) {
                throw "Existing scheduled task '$TaskName' action has no parseable -File path."
            }
            $staleWrapperPath = @(
                $fileMatch.Groups[1].Value,
                $fileMatch.Groups[2].Value,
                $fileMatch.Groups[3].Value
            ) | Where-Object { -not [string]::IsNullOrWhiteSpace($_) } | Select-Object -First 1
            if ([string]::IsNullOrWhiteSpace($staleWrapperPath) -or
                -not [System.IO.Path]::IsPathRooted($staleWrapperPath)) {
                throw "Existing scheduled task '$TaskName' action -File path must be rooted."
            }
            $staleWrapperPath = [System.IO.Path]::GetFullPath($staleWrapperPath)
            if (-not $staleWrapperPath.StartsWith($approvedProvisioningRootPrefix, [System.StringComparison]::OrdinalIgnoreCase)) {
                # Never write, quarantine, or otherwise touch an out-of-root
                # action path. The outer catch revokes the task by name and
                # limits cleanup to the approved root and verified stale paths.
                throw "Existing scheduled task '$TaskName' action path is outside the approved provisioning root '$approvedProvisioningRoot'."
            }
            if ([System.IO.Path]::GetFileName($staleWrapperPath) -ine 'Invoke-RalphNtProvisionRequest.ps1') {
                throw "Existing scheduled task '$TaskName' action path is not the reviewed provisioning wrapper."
            }
            $staleInstallDirectory = Split-Path -LiteralPath $staleWrapperPath -Parent
            if ([string]::IsNullOrWhiteSpace($staleInstallDirectory)) {
                throw "Existing scheduled task '$TaskName' wrapper directory could not be determined."
            }
            $staleInstallDirectories += $staleInstallDirectory
        } catch {
            $actionValidationError = $_
        }
        if ($null -ne $actionValidationError) {
            throw $actionValidationError
        }
        # The root check above is the authorization boundary for this write.
        # Preserve deny-only behavior for an in-root stale wrapper, while an
        # out-of-root path has already failed closed without being touched.
        Install-DenyOnlyWrapper -Path $staleWrapperPath
        Write-Verbose "Revoking existing task action: $($existingAction.Execute) $($existingAction.Arguments)"
        Stop-ScheduledTask -TaskName $TaskName -ErrorAction Stop
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction Stop
        $staleTask = Get-ExistingScheduledTask -Name $TaskName
        if ($null -ne $staleTask) {
            throw "Stale scheduled task '$TaskName' remains after revocation."
        }
    }

    # Quarantine every known old mutating component before any process
    # discovery/termination. Read-only probes are copied only after this point.
    $staleInstallDirectories = @($staleInstallDirectories | Select-Object -Unique)
    $quarantineDirectories = @(Quarantine-StaleComponents -InstallDirectories $staleInstallDirectories)
    $staleInstallDirectories = @($staleInstallDirectories + $quarantineDirectories | Select-Object -Unique)
    Stop-StaleProvisioningProcesses -InstallDirectories $staleInstallDirectories

    $stagingDirectory = Join-Path $approvedProvisioningRoot ".staging-$([guid]::NewGuid().ToString('N'))"
    New-Item -ItemType Directory -Force -Path $stagingDirectory | Out-Null
    try {
        $components = @(
            'simulation-defaults.json',
            'Invoke-RalphNtProvisionRequest.ps1',
            'Set-RalphNtProvisionRequest.ps1',
            'Inspect-NinjaTraderUi.ps1',
            'probe_nt_pywinauto.py'
        )
        foreach ($component in $components) {
            Copy-Item -LiteralPath (Join-Path $PSScriptRoot $component) -Destination (Join-Path $stagingDirectory $component)
        }

        $candidateWrapper = Join-Path $stagingDirectory 'Invoke-RalphNtProvisionRequest.ps1'
        $candidateText = Get-Content -LiteralPath $candidateWrapper -Raw
        $forbiddenTokens = @(
            "'provision'",
            'dismiss-reconnect-notice',
            'dismiss_nt_notice.py',
            'Provision-SimRalphAccounts.ps1',
            'schtasks.exe /Run',
            'Start-ScheduledTask'
        )
        foreach ($token in $forbiddenTokens) {
            if ($candidateText.Contains($token)) {
                throw "Candidate wrapper contains forbidden mutating token: $token"
            }
        }
        if ($candidateText -notmatch 'CAPABILITY_UNAVAILABLE') {
            throw 'Candidate wrapper has no fail-closed unavailable path.'
        }

        # Replace every component only from the verified staging directory. The
        # critical wrapper replacement is atomic, so stale installed code cannot
        # reappear if a later copy fails.
        foreach ($stagedFile in Get-ChildItem -LiteralPath $stagingDirectory -File) {
            Install-AtomicFile -Source $stagedFile.FullName -Destination (Join-Path $approvedProvisioningRoot $stagedFile.Name)
        }
    } finally {
        if (Test-Path -LiteralPath $stagingDirectory) {
            Remove-Item -LiteralPath $stagingDirectory -Recurse -Force -ErrorAction Stop
        }
    }

    $installedText = Get-Content -LiteralPath $wrapperPath -Raw
    if ($installedText -match "'provision'|dismiss-reconnect-notice|dismiss_nt_notice.py|Provision-SimRalphAccounts.ps1|schtasks.exe /Run|Start-ScheduledTask") {
        throw 'Installed wrapper verification found a forbidden mutating path.'
    }
    if ($installedText -notmatch 'CAPABILITY_UNAVAILABLE') {
        throw 'Installed wrapper verification found no unavailable response.'
    }

    # Recheck immediately before registration so every captured stale root and
    # descendant is absent across the entire replacement/registration boundary.
    Stop-StaleProvisioningProcesses -InstallDirectories $staleInstallDirectories

    # Interactive intentionally has no password. On Windows PowerShell 5.1 this is
    # the ScheduledTasks enum for “Run only when user is logged on.” Run only in the logged-on
    # operator desktop session; SSH can trigger the task but can never drive its UI.
    $action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$wrapperPath`""
    $currentIdentity = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
    $principal = New-ScheduledTaskPrincipal -UserId $currentIdentity -LogonType Interactive -RunLevel Highest
    $settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Hours 2) -MultipleInstances IgnoreNew
    Register-ScheduledTask -TaskName $TaskName -Action $action -Principal $principal -Settings $settings -Force | Out-Null

    $registered = Get-ScheduledTask -TaskName $TaskName -ErrorAction Stop
    $registeredAction = @($registered.Actions) | Select-Object -First 1
    if ($null -eq $registeredAction -or $registeredAction.Execute -notmatch 'powershell' -or $registeredAction.Arguments -notmatch [regex]::Escape($wrapperPath)) {
        Disable-ScheduledTask -TaskName $TaskName -ErrorAction Stop | Out-Null
        throw 'Scheduled task verification failed: action is not the reviewed wrapper.'
    }
    Write-Output "Installed and verified $TaskName. The old task was revoked and mutating components quarantined before registration; execution remains deny-only until a reviewed typed executor is installed."
} catch {
    # Every failure path performs the same fail-closed cleanup: deny the named
    # entrypoint, revoke the named task without trusting its action, quarantine
    # remaining mutators, and retry process termination. Cleanup failures are
    # surfaced explicitly; no empty catch may hide a runnable boundary.
    $originalError = $_
    $cleanupErrors = [System.Collections.Generic.List[string]]::new()
    try { Install-DenyOnlyWrapper -Path $wrapperPath }
    catch {
        $denyWriteError = $_
        try {
            Remove-Item -LiteralPath $wrapperPath -Force -ErrorAction Stop
        } catch {
            $cleanupErrors.Add("unable to establish deny-only wrapper '$wrapperPath': write error $($denyWriteError.Exception.Message); removal error $($_.Exception.Message)")
        }
    }
    try {
        Revoke-ScheduledTaskFailClosed -Name $TaskName
    } catch {
        $cleanupErrors.Add("scheduled-task cleanup failed: $($_.Exception.Message)")
    }
    $cleanupInstallDirectories = @($approvedProvisioningRoot)
    foreach ($directory in $staleInstallDirectories) {
        if ($directory -notmatch '[\\/]\.quarantine-[^\\/]+$' -and
            $cleanupInstallDirectories -notcontains $directory) {
            $cleanupInstallDirectories += $directory
        }
    }
    try {
        $catchQuarantineDirectories = @(Quarantine-StaleComponents -InstallDirectories $cleanupInstallDirectories)
        $staleInstallDirectories = @($staleInstallDirectories + $catchQuarantineDirectories | Select-Object -Unique)
    } catch {
        $cleanupErrors.Add("stale mutator quarantine failed: $($_.Exception.Message)")
    }
    try {
        Stop-StaleProvisioningProcesses -InstallDirectories @($staleInstallDirectories | Select-Object -Unique)
    } catch {
        $cleanupErrors.Add("stale process cleanup failed: $($_.Exception.Message)")
    }
    if ($cleanupErrors.Count -gt 0) {
        throw "Installer failed and fail-closed cleanup was inconclusive. Original error: $($originalError.Exception.Message). Cleanup errors: $($cleanupErrors -join '; ')"
    }
    throw $originalError
}
