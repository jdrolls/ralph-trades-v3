# Passive discovery child. Invoke through inspect_copier_structure.py for a hard deadline.
[CmdletBinding()]
param(
    [Parameter(Mandatory=$true)][ValidateRange(1,2147483647)][int]$ExpectedProcessId,
    [Parameter(Mandatory=$true)][ValidateRange(1,2147483647)][int]$ExpectedSessionId,
    [Parameter(Mandatory=$true)][ValidatePattern('^[0-9]{16,19}$')][string]$ExpectedStartTicks,
    [Parameter(Mandatory=$true)][ValidateRange(1,9223372036854775807)][long]$WindowHandle
)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
try {
    $stage = 'identity'
    if (-not [Environment]::UserInteractive) { throw 'interactive_session_required' }
    if ((Get-Process -Id $PID).SessionId -ne $ExpectedSessionId) { throw 'session_mismatch' }
    function Assert-Identity {
        $target = Get-Process -Id $ExpectedProcessId -ErrorAction Stop
        if ($target.ProcessName -cne 'NinjaTrader' -or $target.SessionId -ne $ExpectedSessionId -or
            $target.StartTime.ToUniversalTime().Ticks.ToString() -cne $ExpectedStartTicks) {
            throw 'process_identity_mismatch'
        }
    }
    Assert-Identity
    $stage = 'window'
    Add-Type -AssemblyName UIAutomationClient
    Add-Type -AssemblyName UIAutomationTypes
    # Cache the bounded element snapshot properties explicitly. Cached values
    # are a snapshot and may become stale; final root/process fences below use
    # Current deliberately. TreeWalker methods require the CacheRequest
    # overload; Activate alone does not cache TreeWalker results.
    $cache = New-Object System.Windows.Automation.CacheRequest
    $cache.AutomationElementMode = [System.Windows.Automation.AutomationElementMode]::Full
    $cache.TreeScope = [System.Windows.Automation.TreeScope]::Element
    $cache.TreeFilter = [System.Windows.Automation.Automation]::ControlViewCondition
    @([System.Windows.Automation.AutomationElement]::ProcessIdProperty,
      [System.Windows.Automation.AutomationElement]::ControlTypeProperty,
      [System.Windows.Automation.AutomationElement]::NativeWindowHandleProperty,
      [System.Windows.Automation.AutomationElement]::IsPasswordProperty,
      [System.Windows.Automation.AutomationElement]::NameProperty,
      [System.Windows.Automation.AutomationElement]::AutomationIdProperty,
      [System.Windows.Automation.AutomationElement]::ClassNameProperty,
      [System.Windows.Automation.AutomationElement]::BoundingRectangleProperty,
      [System.Windows.Automation.AutomationElement]::IsOffscreenProperty,
      [System.Windows.Automation.AutomationElement]::IsEnabledProperty) | ForEach-Object { $cache.Add($_) }
    $cacheScope = $cache.Activate()
    try {
    $root = [System.Windows.Automation.AutomationElement]::FromHandle([IntPtr]$WindowHandle)
    if (-not $root -or $root.Current.ProcessId -ne $ExpectedProcessId -or
        $root.Current.ControlType -ne [System.Windows.Automation.ControlType]::Window) { throw 'window_identity_mismatch' }
    # No text/value extraction: unknown names remain per-capture HMAC tokens.
    # AutomationId/ClassName are retained only when they are safe stable
    # identifiers, never arbitrary UI text. Password controls expose neither.
    # Bounds are correlation hints only; null means offscreen/empty and is not
    # actionable for clicking.
    $hmac = New-Object System.Security.Cryptography.HMACSHA256
    function Token([string]$Value) {
        if ($Value.Length -gt 256) { throw 'text_bound_exceeded' }
        return ([BitConverter]::ToString($hmac.ComputeHash([Text.Encoding]::UTF8.GetBytes($Value)))).Replace('-', '').ToLowerInvariant()
    }
    function SafeIdentifier([string]$Value) {
        if ([string]::IsNullOrEmpty($Value) -or $Value.Length -gt 128) { return $null }
        if ($Value -notmatch '^[A-Za-z_#][A-Za-z0-9_.:#-]{0,127}$') { return $null }
        return $Value
    }
    function SafeBounds($Rect) {
        $values=@([double]$Rect.X,[double]$Rect.Y,[double]$Rect.Width,[double]$Rect.Height)
        if ($values | Where-Object { [double]::IsNaN($_) -or [double]::IsInfinity($_) }) { throw 'invalid_screen_bounds' }
        if ($values[2] -le 0 -or $values[3] -le 0) { return $null }
        if ($values[0] -lt -10000 -or $values[0] -gt 10000 -or $values[1] -lt -10000 -or $values[1] -gt 10000 -or
            $values[2] -gt 10000 -or $values[3] -gt 10000) { throw 'invalid_screen_bounds' }
        return [ordered]@{x=$values[0]; y=$values[1]; width=$values[2]; height=$values[3]}
    }
    $stage = 'walk'
    $watch = [Diagnostics.Stopwatch]::StartNew()
    $rows = New-Object System.Collections.Generic.List[object]
    $queue = New-Object System.Collections.Generic.Queue[object]
    $queue.Enqueue(@{ element=$root; parent=-1; depth=0 })
    # Diagnostic prefix only. Omitted controls can never establish absence,
    # account coverage, or repair authority; complete is always false.
    $truncated = $false
    $walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker
    $seen = New-Object 'System.Collections.Generic.HashSet[string]'
    while ($queue.Count -gt 0) {
        if ($watch.Elapsed.TotalSeconds -gt 8) { throw 'inspection_time_bound' }
        if ($rows.Count -ge 128) { $truncated = $true; break }
        $item = $queue.Dequeue()
        $element = $item.element
        $cached = $element.Cached
        if ($cached.ProcessId -ne $ExpectedProcessId) { throw 'foreign_process_descendant' }
        $runtimeId = [string]::Join(',', [int[]]$element.GetRuntimeId())
        if (-not $seen.Add($runtimeId)) { throw 'ambiguous_repeated_element' }
        $index = $rows.Count
        $patterns = @($element.GetSupportedPatterns() | ForEach-Object { $_.ProgrammaticName })
        if ($patterns.Count -gt 32) { throw 'pattern_bound_exceeded' }
        $knownLabel = $null
        if (-not $cached.IsPassword -and $cached.Name -cin @('Apex Copier','Apex Trade Copier','Control Center','ON','OFF')) { $knownLabel = $cached.Name }
        $nameToken = $null; $idToken = $null; $classToken = $null
        $automationId = $null; $className = $null
        if (-not $cached.IsPassword) {
            $nameToken = Token $cached.Name
            $idToken = Token $cached.AutomationId
            $classToken = Token $cached.ClassName
            $automationId = SafeIdentifier $cached.AutomationId
            $className = SafeIdentifier $cached.ClassName
        }
        $bounds = if ([bool]$cached.IsOffscreen) { $null } else { SafeBounds $cached.BoundingRectangle }
        $rows.Add([ordered]@{ index=$index; parent=$item.parent; depth=$item.depth;
            process_id=$cached.ProcessId; control_type=$cached.ControlType.ProgrammaticName;
            known_label=$knownLabel; name_token=$nameToken; automation_id_token=$idToken;
            class_token=$classToken; automation_id=$automationId; class_name=$className; bounds=$bounds;
            password=[bool]$cached.IsPassword;
            enabled=[bool]$cached.IsEnabled; offscreen=[bool]$cached.IsOffscreen; patterns=$patterns })
        $child = $walker.GetFirstChild($element, $cache)
        if ($child -and $item.depth -ge 16) { $truncated = $true; continue }
        while ($child) {
            if ($watch.Elapsed.TotalSeconds -gt 8) { throw 'inspection_time_bound' }
            if (($queue.Count + $rows.Count) -ge 128) { $truncated = $true; break }
            if ($child.Cached.ProcessId -ne $ExpectedProcessId) { throw 'foreign_process_descendant' }
            $queue.Enqueue(@{ element=$child; parent=$index; depth=($item.depth + 1) })
            $child = $walker.GetNextSibling($child, $cache)
        }
    }
    Assert-Identity
    if ($root.Current.ProcessId -ne $ExpectedProcessId -or $root.Current.NativeWindowHandle -ne $WindowHandle) { throw 'window_identity_changed' }
    $stage = 'output'
    $result = [ordered]@{ version=3; traversal_view='control'; coverage='bounded_prefix'; sample_limit=128; truncated=$truncated; status='diagnostic_sample'; authoritative_topology=$false;
        complete=$false; process_id=$ExpectedProcessId; session_id=$ExpectedSessionId;
        process_start_ticks=$ExpectedStartTicks; window_handle=$WindowHandle;
        captured_at=[DateTime]::UtcNow.ToString('o'); nodes=@($rows.ToArray()) }
    $json = $result | ConvertTo-Json -Depth 8 -Compress
    if ([Text.Encoding]::UTF8.GetByteCount($json) -gt 262144) { throw 'output_bound_exceeded' }
    [Console]::OutputEncoding = New-Object Text.UTF8Encoding($false)
    [Console]::Out.Write($json)
    $hmac.Dispose()
    } finally {
        $cacheScope.Dispose()
    }
} catch {
    # Never print exception strings or partial UI data.
    [Console]::Error.Write('passive_inspection_failed')
    $failureMessage = $_.Exception.Message
    $code = switch ($stage) {
        'identity' { 10 }
        'window' { 20 }
        'walk' {
            if ($failureMessage -eq 'invalid_screen_bounds') { 30 }
            elseif ($failureMessage -eq 'inspection_time_bound') { 40 }
            elseif ($failureMessage -eq 'node_bound_exceeded') { 45 }
            elseif ($failureMessage -eq 'depth_bound_exceeded') { 46 }
            elseif ($failureMessage -eq 'pattern_bound_exceeded') { 47 }
            elseif ($failureMessage -eq 'foreign_process_descendant') { 41 }
            elseif ($failureMessage -eq 'ambiguous_repeated_element') { 42 }
            elseif ($failureMessage -eq 'text_bound_exceeded') { 43 }
            else { 44 }
        }
        'output' { if ($failureMessage -eq 'output_bound_exceeded') { 50 } else { 51 } }
        default { 1 }
    }
    exit $code
}
