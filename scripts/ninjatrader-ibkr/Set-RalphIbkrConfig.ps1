<#
.SYNOPSIS
    Apply, verify, or roll back NinjaTrader 8.1.8.1's direct IBOptions connection.

.DESCRIPTION
    This script only accepts the live NT 8.1.8.1 Config.xml shape:
      /NinjaTrader/ConnectOptions/<serialized option object>
      /NinjaTrader/MarketDataOptions/MarketDataOptions/<preference>

    It captures only safe identity fields and a SHA256 digest of each pre-existing
    direct option's UTF-8 OuterXml before mutation; raw option XML can contain
    connection credentials and is never persisted or printed. Apply replaces
    only the owned <IBOptions><Name>IBKR</Name>...</IBOptions> element
    and the two future preferences.  Missing nodes, duplicate owned elements,
    malformed options, or preservation drift fail closed.
#>
[CmdletBinding()]
param(
    [ValidateSet('apply', 'verify', 'rollback')]
    [string]$Mode = 'apply',
    [string]$ConfigPath = "$env:USERPROFILE\Documents\NinjaTrader 8\Config.xml",
    [string]$StateDirectory = "$env:ProgramData\Ralph\NtConfig",
    [string]$ManifestPath = '',
    [string]$BackupPath = '',
    [string]$NinjaTraderCoreDll = "$env:ProgramFiles\NinjaTrader 8\bin\NinjaTrader.Core.dll"
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
# Output-producing mode functions set this scalar; the outer switch invokes them
# directly so their success-stream records are never captured by exit(...).
$script:ExitCode = 0

$IbkrConnectionName = 'IBKR'
$IbkrProvider = 'InteractiveBrokers'
$IbkrHost = '127.0.0.1'
$IbkrPortTws = 4001
$IbkrClientId = 60
$IbkrCanManageOrders = $false
$IbkrCheckForMarketData = $true
$IbkrConnectOnStartup = $true

function Write-ConfigLog([string]$Message) {
    Write-Output ("{0} {1}" -f (Get-Date).ToString('o'), $Message)
}

function Assert-NinjaTraderStopped {
    $procs = @(Get-Process NinjaTrader -ErrorAction SilentlyContinue)
    if ($procs.Count -gt 0) {
        throw "NinjaTrader is RUNNING (pid $(($procs | ForEach-Object Id) -join ',')) - stop it before modifying Config.xml."
    }
}

function Load-Config([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path)) { throw "Config.xml not found: $Path" }
    $doc = New-Object System.Xml.XmlDocument
    $doc.PreserveWhitespace = $true
    $doc.Load($Path)
    return $doc
}

function Get-ChildText([System.Xml.XmlElement]$Element, [string]$Name) {
    $child = $Element.SelectSingleNode($Name)
    if (-not $child) { return $null }
    return $child.InnerText
}

function Test-BoolValue([string]$Actual, [bool]$Expected) {
    $parsed = $false
    if (-not [bool]::TryParse($Actual, [ref]$parsed)) { return $false }
    return $parsed -eq $Expected
}

function Get-NtShape([System.Xml.XmlDocument]$Doc) {
    $root = $Doc.SelectSingleNode('/NinjaTrader')
    if (-not $root -or $Doc.DocumentElement.LocalName -ne 'NinjaTrader') {
        throw 'Config.xml root must be exactly /NinjaTrader - refusing an unrecognized shape.'
    }
    $connectOptions = $Doc.SelectSingleNode('/NinjaTrader/ConnectOptions')
    if (-not $connectOptions) { throw 'Config.xml is missing /NinjaTrader/ConnectOptions.' }
    $marketDataOptions = $Doc.SelectSingleNode('/NinjaTrader/MarketDataOptions/MarketDataOptions')
    if (-not $marketDataOptions) {
        throw 'Config.xml is missing /NinjaTrader/MarketDataOptions/MarketDataOptions.'
    }
    $realtime = $marketDataOptions.SelectSingleNode('PreferredRealtimeFutureConnection')
    $historical = $marketDataOptions.SelectSingleNode('PreferredFutureConnection')
    if (-not $realtime -or -not $historical) {
        throw 'Config.xml is missing one or both required future connection preferences.'
    }
    return [pscustomobject]@{
        ConnectOptions = [System.Xml.XmlElement]$connectOptions
        MarketDataOptions = [System.Xml.XmlElement]$marketDataOptions
    }
}

function Get-DirectOptionElements([System.Xml.XmlDocument]$Doc) {
    $shape = Get-NtShape $Doc
    $options = @($shape.ConnectOptions.ChildNodes | Where-Object { $_ -is [System.Xml.XmlElement] })
    if ($options.Count -eq 0) { throw 'Config.xml has no direct serialized option elements under /NinjaTrader/ConnectOptions.' }
    foreach ($option in $options) {
        foreach ($field in @('Name', 'Provider', 'ConnectOnStartup')) {
            if ([string]::IsNullOrWhiteSpace((Get-ChildText $option $field))) {
                throw "Direct option element <$($option.LocalName)> is missing required <$field>; refusing an unrecognized connection shape."
            }
        }
    }
    return $options
}

function Get-OuterXmlSha256([System.Xml.XmlElement]$Option) {
    # Raw XML may contain Password, AccessToken, MdAccessToken, User, and
    # provider-specific credentials. Hash it in memory only; never serialize it.
    $bytes = [System.Text.Encoding]::UTF8.GetBytes($Option.OuterXml)
    $sha256 = [System.Security.Cryptography.SHA256]::Create()
    try {
        return ([System.BitConverter]::ToString($sha256.ComputeHash($bytes))).Replace('-', '').ToLowerInvariant()
    } finally {
        $sha256.Dispose()
    }
}

function Get-OptionIdentity([System.Xml.XmlElement]$Option) {
    return [pscustomobject]@{
        element_name = $Option.LocalName
        name = Get-ChildText $Option 'Name'
        provider = Get-ChildText $Option 'Provider'
        connect_on_startup = Get-ChildText $Option 'ConnectOnStartup'
        outer_xml_sha256 = Get-OuterXmlSha256 $Option
    }
}

function Get-IbkrNamedOptions([System.Xml.XmlElement[]]$Options) {
    $named = @($Options | Where-Object { (Get-ChildText $_ 'Name') -eq $IbkrConnectionName })
    if ($named.Count -gt 1) {
        throw "Found $($named.Count) direct option elements named '$IbkrConnectionName' - resolve duplicates manually."
    }
    if ($named.Count -eq 1 -and $named[0].LocalName -ne 'IBOptions') {
        throw "Direct <$($named[0].LocalName)> named '$IbkrConnectionName' is not <IBOptions>; refusing to mutate an unrecognized connection."
    }
    return $named
}

function Get-Baseline([string]$Path) {
    $doc = Load-Config $Path
    $shape = Get-NtShape $doc
    $options = @(Get-DirectOptionElements $doc)
    $owned = @(Get-IbkrNamedOptions $options)

    $connections = @()
    for ($i = 0; $i -lt $options.Count; $i++) {
        $entry = Get-OptionIdentity $options[$i]
        $connections += [ordered]@{
            index = $i
            element_name = $entry.element_name
            name = $entry.name
            provider = $entry.provider
            connect_on_startup = $entry.connect_on_startup
            outer_xml_sha256 = $entry.outer_xml_sha256
        }
    }

    return [ordered]@{
        schema_version = 3
        connection_content_contract = 'Only safe identity fields and outer_xml_sha256 are persisted; raw option XML and connection credential values are never persisted or printed.'
        captured_at = (Get-Date).ToString('o')
        config_path = $Path
        config_sha256 = (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToLower()
        config_bytes = (Get-Item -LiteralPath $Path).Length
        nt_process_running = @(Get-Process NinjaTrader -ErrorAction SilentlyContinue).Count -gt 0
        connections = $connections
        preferred_realtime_future_connection = $shape.MarketDataOptions.SelectSingleNode('PreferredRealtimeFutureConnection').InnerText
        preferred_future_connection = $shape.MarketDataOptions.SelectSingleNode('PreferredFutureConnection').InnerText
        ibkr_connection = if ($owned.Count -eq 1) { Get-OptionIdentity $owned[0] } else { 'absent' }
        script_version = 'v2026-08-14-issue1590-live-nt8181-shape'
    }
}

function Get-IbOptionsElement([System.Xml.XmlDocument]$TargetDocument) {
    if (-not (Test-Path -LiteralPath $NinjaTraderCoreDll)) {
        throw "NinjaTrader.Core.dll not found at $NinjaTraderCoreDll - pass -NinjaTraderCoreDll."
    }
    Add-Type -Path $NinjaTraderCoreDll -ErrorAction Stop
    $opts = New-Object NinjaTrader.Cbi.IBOptions
    $opts.Name = $IbkrConnectionName
    $opts.Provider = [System.Enum]::Parse($opts.Provider.GetType(), $IbkrProvider, $true)
    $opts.Host = $IbkrHost
    $opts.PortTws = $IbkrPortTws
    $opts.ClientId = $IbkrClientId
    $opts.CanManageOrders = $IbkrCanManageOrders
    $opts.CheckForMarketData = $IbkrCheckForMarketData
    $opts.ConnectOnStartup = $IbkrConnectOnStartup

    $serializer = New-Object System.Xml.Serialization.XmlSerializer ($opts.GetType())
    $builder = New-Object System.Text.StringBuilder
    $writer = New-Object System.IO.StringWriter $builder
    try { $serializer.Serialize($writer, $opts) } finally { $writer.Dispose() }
    $serialized = New-Object System.Xml.XmlDocument
    $serialized.LoadXml($builder.ToString())
    if ($serialized.DocumentElement.LocalName -ne 'IBOptions') {
        throw "IBOptions serializer emitted <$($serialized.DocumentElement.LocalName)> rather than <IBOptions>."
    }
    return [System.Xml.XmlElement]$TargetDocument.ImportNode($serialized.DocumentElement, $true)
}

function Set-IbkrConnection([System.Xml.XmlDocument]$Doc) {
    $shape = Get-NtShape $Doc
    $options = @(Get-DirectOptionElements $Doc)
    $owned = @(Get-IbkrNamedOptions $options)
    $ibOptions = Get-IbOptionsElement $Doc
    if ($owned.Count -eq 1) {
        $shape.ConnectOptions.ReplaceChild($ibOptions, $owned[0]) | Out-Null
    } else {
        $shape.ConnectOptions.AppendChild($ibOptions) | Out-Null
    }
    $shape.MarketDataOptions.SelectSingleNode('PreferredRealtimeFutureConnection').InnerText = $IbkrProvider
    $shape.MarketDataOptions.SelectSingleNode('PreferredFutureConnection').InnerText = $IbkrProvider
}

function Assert-ValidatedConfig([System.Xml.XmlDocument]$Doc, [object]$Baseline) {
    $shape = Get-NtShape $Doc
    $options = @(Get-DirectOptionElements $Doc)
    $owned = @(Get-IbkrNamedOptions $options)
    if ($owned.Count -ne 1) {
        throw "Validation failed: expected exactly one direct <IBOptions> named '$IbkrConnectionName', found $($owned.Count)."
    }
    $ib = $owned[0]
    foreach ($field in @('Name', 'Provider', 'Host', 'PortTws', 'ClientId', 'CanManageOrders', 'CheckForMarketData', 'ConnectOnStartup')) {
        if (-not $ib.SelectSingleNode($field)) { throw "Validation failed: IBKR <IBOptions> is missing <$field>." }
    }
    if ((Get-ChildText $ib 'Name') -ne $IbkrConnectionName) { throw 'Validation failed: IBOptions Name must be IBKR.' }
    if ((Get-ChildText $ib 'Provider') -ne $IbkrProvider) { throw 'Validation failed: IBOptions Provider must be InteractiveBrokers.' }
    if ((Get-ChildText $ib 'Host') -ne $IbkrHost) { throw "Validation failed: IBOptions Host must be $IbkrHost." }
    if ((Get-ChildText $ib 'PortTws') -ne ([string]$IbkrPortTws)) { throw "Validation failed: IBOptions PortTws must be $IbkrPortTws." }
    if ((Get-ChildText $ib 'ClientId') -ne ([string]$IbkrClientId)) { throw "Validation failed: IBOptions ClientId must be $IbkrClientId." }
    if (-not (Test-BoolValue (Get-ChildText $ib 'CanManageOrders') $IbkrCanManageOrders)) { throw 'Validation failed: IBOptions CanManageOrders must be false.' }
    if (-not (Test-BoolValue (Get-ChildText $ib 'CheckForMarketData') $IbkrCheckForMarketData)) { throw 'Validation failed: IBOptions CheckForMarketData must be true.' }
    if (-not (Test-BoolValue (Get-ChildText $ib 'ConnectOnStartup') $IbkrConnectOnStartup)) { throw 'Validation failed: IBOptions ConnectOnStartup must be true.' }

    foreach ($preference in @('PreferredRealtimeFutureConnection', 'PreferredFutureConnection')) {
        if ($shape.MarketDataOptions.SelectSingleNode($preference).InnerText -ne $IbkrProvider) {
            throw "Validation failed: $preference must be $IbkrProvider."
        }
    }

    # Preserve multiplicity and order for every option we do not own. Raw XML
    # is never persisted: compare its in-memory UTF-8 SHA256 digest instead.
    $baselineConnections = @($Baseline.connections | Where-Object { $_.name -ne $IbkrConnectionName })
    $currentConnections = @($options | Where-Object { (Get-ChildText $_ 'Name') -ne $IbkrConnectionName })
    if ($currentConnections.Count -ne $baselineConnections.Count) {
        throw 'Validation failed: the count of non-owned direct option elements changed.'
    }
    for ($i = 0; $i -lt $baselineConnections.Count; $i++) {
        $entry = $baselineConnections[$i]
        $current = $currentConnections[$i]
        if ((Get-OuterXmlSha256 $current) -ne [string]$entry.outer_xml_sha256) {
            throw "Validation failed: pre-existing <$($entry.element_name)> name='$($entry.name)' was changed, removed, reordered, or not digest-preserved."
        }
        if ((Get-ChildText $current 'Name') -ne $entry.name -or
            (Get-ChildText $current 'Provider') -ne $entry.provider -or
            (Get-ChildText $current 'ConnectOnStartup') -ne $entry.connect_on_startup) {
            throw "Validation failed: pre-existing connection '$($entry.name)' identity or ConnectOnStartup changed."
        }
    }
    Write-ConfigLog "VALIDATE|digest_preserved_connections=$($baselineConnections.Count)"
}

function Write-Atomic([string]$TempPath, [string]$Destination) {
    if (-not (Test-Path -LiteralPath $TempPath -PathType Leaf) -or -not (Test-Path -LiteralPath $Destination -PathType Leaf)) {
        throw 'Atomic replacement requires both a sibling temp file and an existing destination file.'
    }
    $tempDirectory = [System.IO.Path]::GetDirectoryName([System.IO.Path]::GetFullPath($TempPath))
    $destinationDirectory = [System.IO.Path]::GetDirectoryName([System.IO.Path]::GetFullPath($Destination))
    if (-not [string]::Equals($tempDirectory, $destinationDirectory, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw 'Atomic replacement requires the temp and destination files to be on the same volume.'
    }
    # Windows PowerShell 5.1 rejects File.Replace with a null backup argument.
    # This unique sibling swap backup is not the durable operator backup and is
    # never recorded in a manifest or trusted as rollback evidence.
    $swapBackup = Join-Path $destinationDirectory (".$([System.IO.Path]::GetFileName($Destination)).swap-backup-$([guid]::NewGuid().ToString('N'))")
    try {
        [System.IO.File]::Replace($TempPath, $Destination, $swapBackup)
    } catch {
        throw "Atomic replacement failed; any '$swapBackup' left by an interrupted replace is non-authoritative: $($_.Exception.Message)"
    }
    try {
        Remove-Item -LiteralPath $swapBackup -Force -ErrorAction Stop
    } catch {
        throw "Atomic replacement succeeded but cleanup failed for non-authoritative swap backup '$swapBackup': $($_.Exception.Message)"
    }
}

function Write-AtomicJson([object]$Value, [string]$Destination) {
    $directory = [System.IO.Path]::GetDirectoryName([System.IO.Path]::GetFullPath($Destination))
    $temp = Join-Path $directory (".$([System.IO.Path]::GetFileName($Destination)).$([guid]::NewGuid().ToString('N')).tmp")
    $encoding = New-Object System.Text.UTF8Encoding($false)
    $stream = $null
    $writer = $null
    try {
        $stream = New-Object System.IO.FileStream($temp, [System.IO.FileMode]::CreateNew, [System.IO.FileAccess]::Write, [System.IO.FileShare]::None)
        $writer = New-Object System.IO.StreamWriter($stream, $encoding)
        $writer.Write(($Value | ConvertTo-Json -Depth 15))
        $writer.Flush()
        $stream.Flush($true)
        $writer.Dispose(); $writer = $null
        $stream.Dispose(); $stream = $null
        if (Test-Path -LiteralPath $Destination) {
            Write-Atomic $temp $Destination
        } else {
            [System.IO.File]::Move($temp, $Destination)
        }
    } finally {
        if ($writer) { $writer.Dispose() }
        if ($stream) { $stream.Dispose() }
        if (Test-Path -LiteralPath $temp) { Remove-Item -LiteralPath $temp -Force -ErrorAction SilentlyContinue }
    }
}

function Read-JsonUtf8([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
        throw "JSON file not found: $Path"
    }
    # Write-AtomicJson deliberately writes UTF-8 without a BOM. Windows
    # PowerShell 5.1 otherwise decodes such files using the active ANSI codepage.
    $encoding = New-Object System.Text.UTF8Encoding($false, $true)
    try {
        $json = $encoding.GetString([System.IO.File]::ReadAllBytes($Path))
        return ($json | ConvertFrom-Json)
    } catch {
        throw "Failed to read UTF-8 JSON file '$Path': $($_.Exception.Message)"
    }
}

function Read-BaselineFromManifest([string]$Path) {
    $manifest = Read-JsonUtf8 $Path
    if ([string]$manifest.status -notin @('pending', 'complete')) {
        throw "Manifest status '$($manifest.status)' is not recoverable."
    }
    if ($manifest.baseline) { return $manifest.baseline }
    if ($manifest.baseline_json -and (Test-Path -LiteralPath $manifest.baseline_json)) {
        return Read-JsonUtf8 $manifest.baseline_json
    }
    throw 'Manifest has no readable baseline evidence; cannot verify preservation.'
}

function Invoke-Apply {
    Assert-NinjaTraderStopped
    $timestamp = Get-Date -Format 'yyyyMMdd-HHmmss-fff'
    $backup = "$ConfigPath.backup-$timestamp.xml"
    $temp = "$ConfigPath.tmp-$timestamp.xml"
    $baselinePath = Join-Path $StateDirectory "baseline-$timestamp.json"
    $manifestPath = Join-Path $StateDirectory "apply-$timestamp.json"
    New-Item -ItemType Directory -Force -Path $StateDirectory | Out-Null
    foreach ($candidate in @($backup, $temp, $baselinePath, $manifestPath)) {
        if (Test-Path -LiteralPath $candidate) { throw "Timestamped apply path already exists: $candidate" }
    }
    $baseline = Get-Baseline $ConfigPath
    Copy-Item -LiteralPath $ConfigPath -Destination $backup
    $backupSha = (Get-FileHash -LiteralPath $backup -Algorithm SHA256).Hash.ToLower()
    if ($backupSha -ne $baseline.config_sha256) { throw 'Backup SHA256 does not match pre-apply Config.xml.' }
    Write-AtomicJson $baseline $baselinePath
    # This recoverable record must exist and be durable before Config.xml changes.
    # It contains no raw connection XML or credential values.
    $manifest = [ordered]@{
        schema_version = 4
        status = 'pending'
        action = 'apply'
        applied_at = (Get-Date).ToString('o')
        config_path = $ConfigPath
        config_sha256 = $baseline.config_sha256
        backup_path = $backup
        backup_sha256 = $backupSha
        baseline_json = $baselinePath
        baseline_contains_no_connection_values = $true
        baseline = $baseline
        ibkr = [ordered]@{ name = $IbkrConnectionName; provider = $IbkrProvider; host = $IbkrHost; port_tws = $IbkrPortTws; client_id = $IbkrClientId; can_manage_orders = $IbkrCanManageOrders; check_for_market_data = $IbkrCheckForMarketData; connect_on_startup = $IbkrConnectOnStartup }
        preferences = [ordered]@{ preferred_realtime_future_connection = $IbkrProvider; preferred_future_connection = $IbkrProvider }
    }
    Write-AtomicJson $manifest $manifestPath

    try {
        $doc = Load-Config $ConfigPath
        Set-IbkrConnection $doc
        $doc.Save($temp)
        $check = Load-Config $temp
        Assert-ValidatedConfig $check $baseline
        Write-Atomic $temp $ConfigPath
    } finally {
        if (Test-Path -LiteralPath $temp) { Remove-Item -LiteralPath $temp -Force -ErrorAction SilentlyContinue }
    }
    $live = Load-Config $ConfigPath
    Assert-ValidatedConfig $live $baseline
    $manifest.status = 'complete'
    $manifest.completed_at = (Get-Date).ToString('o')
    $manifest.post_apply_sha256 = (Get-FileHash -LiteralPath $ConfigPath -Algorithm SHA256).Hash.ToLower()
    Write-AtomicJson $manifest $manifestPath
    Write-Output 'APPLY|status=complete'
    Write-Output "APPLY|config=$ConfigPath"
    Write-Output "APPLY|backup=$backup"
    Write-Output "APPLY|baseline=$baselinePath"
    Write-Output "APPLY|manifest=$manifestPath"
    Write-Output "APPLY|sha256_before=$($baseline.config_sha256)"
    Write-Output "APPLY|sha256_after=$((Get-FileHash -LiteralPath $ConfigPath -Algorithm SHA256).Hash.ToLower())"
}

function Invoke-Verify {
    if (-not (Test-Path -LiteralPath $ConfigPath)) {
        Write-Output "VERIFY|config_path=$ConfigPath"
        Write-Output 'VERIFY|verdict=missing'
        $script:ExitCode = 2
        return
    }
    try {
        $baseline = if ($ManifestPath) {
            if (-not (Test-Path -LiteralPath $ManifestPath)) { throw "Manifest not found: $ManifestPath" }
            Read-BaselineFromManifest $ManifestPath
        } else {
            $self = Get-Baseline $ConfigPath
            $self['connections'] = @($self.connections | Where-Object { -not ($_.element_name -eq 'IBOptions' -and $_.name -eq $IbkrConnectionName) })
            $self
        }
        Assert-ValidatedConfig (Load-Config $ConfigPath) $baseline
    } catch {
        Write-Output 'VERIFY|verdict=fail'
        Write-Output "VERIFY|reason=$($_.Exception.Message)"
        $script:ExitCode = 1
        return
    }
    Write-Output "VERIFY|config_path=$ConfigPath"
    Write-Output 'VERIFY|ibkr_connection=present'
    Write-Output "VERIFY|provider=$IbkrProvider"
    Write-Output "VERIFY|host_port=$IbkrHost`:$IbkrPortTws"
    Write-Output "VERIFY|client_id=$IbkrClientId"
    Write-Output "VERIFY|can_manage_orders=$IbkrCanManageOrders"
    Write-Output "VERIFY|check_for_market_data=$IbkrCheckForMarketData"
    Write-Output "VERIFY|connect_on_startup=$IbkrConnectOnStartup"
    Write-Output "VERIFY|preferred_realtime_future_connection=$IbkrProvider"
    Write-Output "VERIFY|preferred_future_connection=$IbkrProvider"
    Write-Output 'VERIFY|verdict=ok'
    $script:ExitCode = 0
}

function Invoke-Rollback {
    Assert-NinjaTraderStopped
    if (-not $ManifestPath -or -not $BackupPath) { throw 'rollback requires -ManifestPath and -BackupPath.' }
    if (-not (Test-Path -LiteralPath $ManifestPath) -or -not (Test-Path -LiteralPath $BackupPath)) { throw 'Rollback manifest or backup was not found.' }
    $manifest = Read-JsonUtf8 $ManifestPath
    $baseline = Read-BaselineFromManifest $ManifestPath
    $backupSha = (Get-FileHash -LiteralPath $BackupPath -Algorithm SHA256).Hash.ToLower()
    if ($backupSha -ne [string]$manifest.backup_sha256 -or $backupSha -ne [string]$baseline.config_sha256) {
        throw 'Rollback aborted: backup SHA256 does not match the recorded pre-apply evidence.'
    }
    $temp = "$ConfigPath.tmp-rollback-$(Get-Date -Format 'yyyyMMdd-HHmmss-fff').xml"
    if (Test-Path -LiteralPath $temp) { throw "Timestamped rollback temp path already exists: $temp" }
    try {
        Copy-Item -LiteralPath $BackupPath -Destination $temp
        Get-Baseline $temp | Out-Null # parse and shape-gate the restore payload
        Write-Atomic $temp $ConfigPath
    } finally {
        if (Test-Path -LiteralPath $temp) { Remove-Item -LiteralPath $temp -Force -ErrorAction SilentlyContinue }
    }
    $restoredSha = (Get-FileHash -LiteralPath $ConfigPath -Algorithm SHA256).Hash.ToLower()
    if ($restoredSha -ne [string]$baseline.config_sha256) { throw 'Rollback failed: restored Config.xml SHA256 differs from the baseline.' }
    Get-Baseline $ConfigPath | Out-Null
    Write-Output 'ROLLBACK|status=complete'
    Write-Output "ROLLBACK|sha256_restored=$restoredSha"
}

try {
    switch ($Mode) {
        'apply' { Invoke-Apply; exit 0 }
        'verify' { Invoke-Verify; exit $script:ExitCode }
        'rollback' { Invoke-Rollback; exit 0 }
    }
} catch {
    Write-Error $_
    if ($Mode -eq 'verify') { exit 2 }
    exit 1
}
