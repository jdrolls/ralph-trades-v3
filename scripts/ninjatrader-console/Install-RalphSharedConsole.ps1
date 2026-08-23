[CmdletBinding()]
param(
  [switch]$DryRun,
  [Parameter(Mandatory=$true)][string]$ServerConfig,
  [Parameter(Mandatory=$true)][ValidateNotNullOrEmpty()][string]$ConsoleOperator,
  [SecureString]$UnattendedPassword,
  [string]$UnattendedPasswordFile = ""
)
$ErrorActionPreference = 'Stop'
$Version='1.4.9'; $Url='https://github.com/rustdesk/rustdesk/releases/download/1.4.9/rustdesk-1.4.9-x86_64.exe'
$Sha256='eaedeb0088e687bf46f7c46a9c6ea5493ce51f3134dfd6acbedb47b5b9136274'; $Root=Join-Path $env:ProgramData 'RalphSharedConsole'
function Invoke-Checked([scriptblock]$Action,[string]$What) { if($DryRun){ Write-Host "DRY-RUN: $What" } else { & $Action } }
function Invoke-PowerCfg([string[]]$PowerCfgArguments,[string]$What) {
  $out=& powercfg @PowerCfgArguments 2>&1
  $exitCode=$LASTEXITCODE
  if($exitCode -ne 0){ throw "powercfg $What failed with exit code $exitCode; correct the active Windows power scheme and retry" }
  return ($out | Out-String)
}
function Assert-ZeroPower([string]$Subgroup,[string]$Setting) { $out=Invoke-PowerCfg @('/query','SCHEME_CURRENT',$Subgroup,$Setting) "verify $Setting"; if($out -notmatch 'Current AC Power Setting Index:\s+0x00000000' -or $out -notmatch 'Current DC Power Setting Index:\s+0x00000000'){ throw "power setting $Setting was not disabled for both AC/DC" } }
function Get-RustDeskReadyId([string]$Executable,[int]$TimeoutSeconds=60,[int]$PollSeconds=2) {
  if($TimeoutSeconds -le 0 -or $PollSeconds -le 0 -or $TimeoutSeconds -gt 2147483 -or $PollSeconds -gt 2147483){ throw 'RustDesk ID readiness timeout and poll interval must be between 1 and 2147483 seconds' }
  $deadline=(Get-Date).AddSeconds($TimeoutSeconds); $idExitCode=$null; $idAttemptFailure=$null
  while($true){
    try {
      $remainingMilliseconds=[int][Math]::Max(0,[Math]::Floor(($deadline-(Get-Date)).TotalMilliseconds))
      if($remainingMilliseconds -le 0){ break }
      $id=''; $idExitCode=$null; $idAttemptFailure=$null
      $startInfo=[System.Diagnostics.ProcessStartInfo]::new()
      $startInfo.FileName=$Executable
      $startInfo.Arguments='--get-id'
      $startInfo.UseShellExecute=$false
      $startInfo.RedirectStandardOutput=$true
      $startInfo.RedirectStandardError=$true
      $startInfo.CreateNoWindow=$true
      $process=[System.Diagnostics.Process]::new(); $processStarted=$false
      try {
        $process.StartInfo=$startInfo
        if(-not $process.Start()){ throw [System.InvalidOperationException]::new('RustDesk --get-id process did not start') }
        $processStarted=$true
        $stdoutTask=$process.StandardOutput.ReadToEndAsync()
        $stderrTask=$process.StandardError.ReadToEndAsync()
        $attemptMilliseconds=[int][Math]::Min([double]$remainingMilliseconds,[double]$PollSeconds*1000)
        $exited=$process.WaitForExit($attemptMilliseconds)
        if(-not $exited){
          $idAttemptFailure='ProcessWaitTimeout'
          try { $process.Kill() } catch { $idAttemptFailure="ProcessKill$($_.Exception.GetType().Name)" }
          $remainingMilliseconds=[int][Math]::Max(0,[Math]::Floor(($deadline-(Get-Date)).TotalMilliseconds))
          if($remainingMilliseconds -gt 0){ $exited=$process.WaitForExit([int][Math]::Min([double]$remainingMilliseconds,[double]$PollSeconds*1000)) }
        }
        if($exited){
          $id=$stdoutTask.GetAwaiter().GetResult().Trim()
          $null=$stderrTask.GetAwaiter().GetResult()
          $idExitCode=$process.ExitCode
        }
      } finally {
        if($processStarted -and -not $process.HasExited){
          try { $process.Kill() } catch { $idAttemptFailure="ProcessDispose$($_.Exception.GetType().Name)" }
        }
        $process.Dispose()
      }
    } catch {
      $id=''
      $idAttemptFailure=$_.Exception.GetType().Name
    }
    if($idExitCode -eq 0 -and $id -match '^\d{6,20}$'){ return $id }
    if((Get-Date) -ge $deadline){ break }
    Start-Sleep -Seconds $PollSeconds
  }
  $service=Get-Service -Name RustDesk -ErrorAction SilentlyContinue
  $serviceState=if($null -eq $service){ 'not found' }else{ $service.Status }
  $processCount=@(Get-Process -Name RustDesk -ErrorAction SilentlyContinue).Count
  throw "RustDesk ID readiness timed out after $TimeoutSeconds seconds; service state: $serviceState; RustDesk process count: $processCount; last --get-id exit code: $idExitCode; last --get-id attempt failure: $idAttemptFailure"
}
function Wait-RustDeskServiceState([string]$ExpectedState,[int]$TimeoutSeconds=60,[int]$PollSeconds=1) {
  if($TimeoutSeconds -le 0 -or $PollSeconds -le 0){ throw 'RustDesk service wait timeout and poll interval must be positive' }
  $deadline=(Get-Date).AddSeconds($TimeoutSeconds)
  do {
    $service=Get-Service -Name RustDesk -ErrorAction Stop
    if($service.Status.ToString() -eq $ExpectedState){ return }
    if((Get-Date) -ge $deadline){ break }
    Start-Sleep -Seconds $PollSeconds
  } while($true)
  throw "RustDesk service did not reach $ExpectedState within $TimeoutSeconds seconds"
}
function Stop-RustDeskServiceForRollback {
  $service=Get-Service -Name RustDesk -ErrorAction Stop
  if($service.Status.ToString() -ne 'Stopped'){
    Stop-Service -Name RustDesk -ErrorAction Stop
  }
  Wait-RustDeskServiceState -ExpectedState 'Stopped'
}
function New-RustDeskEnrollmentFailure([string]$Stage,[string]$ExceptionType,[string]$RecoveryDisposition) {
  return [System.InvalidOperationException]::new("RustDesk enrollment failure stage=$Stage exceptionType=$ExceptionType recovery=$RecoveryDisposition")
}
function Get-RustDeskRollbackSnapshotPreservation([bool]$RollbackSnapshotExistedBeforeInvocation,[bool]$ReplacementAttempted,[bool]$RollbackRestored,[bool]$EnrollmentSucceeded) {
  if($EnrollmentSucceeded){ return $false }
  if($ReplacementAttempted){ return -not $RollbackRestored }
  return $RollbackSnapshotExistedBeforeInvocation
}
function Get-NonReparseRegularFile([string]$Path,[string]$Description) {
  if(-not (Test-Path -LiteralPath $Path -PathType Leaf)){ throw "$Description is missing or is not a regular file" }
  $item=Get-Item -LiteralPath $Path -Force -ErrorAction Stop
  if($item -isnot [System.IO.FileInfo] -or $item.Length -le 0 -or (($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0)){ throw "$Description must be a nonempty regular file and not a reparse point" }
  return $item
}
function Get-RequiredFileHash([string]$Path,[string]$Description) {
  $null=Get-NonReparseRegularFile -Path $Path -Description $Description
  return (Get-FileHash -LiteralPath $Path -Algorithm SHA256 -ErrorAction Stop).Hash.ToLowerInvariant()
}
function Assert-NonReparseDirectory([string]$Path,[string]$Description) {
  $item=Get-Item -LiteralPath $Path -Force -ErrorAction Stop
  if($item -isnot [System.IO.DirectoryInfo] -or (($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0)){ throw "$Description must be a directory and not a reparse point" }
}
function Get-RustDeskConfigEndpoint([string]$Config,[string]$Setting) {
  $settingPattern=[regex]::Escape($Setting)
  $assignmentCount=[regex]::Matches($Config,"(?im)^\s*$settingPattern\s*=").Count
  $pattern='(?im)^\s*' + $settingPattern + '\s*=\s*["'']\s*([^"''\r\n]+?)\s*["'']\s*(?:#.*)?$'
  $matches=[regex]::Matches($Config,$pattern)
  if($assignmentCount -ne 1 -or $matches.Count -ne 1){ throw "RustDesk LocalService configuration must contain exactly one valid $Setting setting" }
  return $matches[0].Groups[1].Value.Trim()
}
function Assert-RustDeskPrivateRelayConfig([string]$Path) {
  $config=[System.IO.File]::ReadAllText($Path)
  if([string]::IsNullOrWhiteSpace($config)){ throw 'RustDesk LocalService configuration is empty' }
  if($config -match '(?i)rs-ny\.rustdesk\.com'){ throw 'RustDesk LocalService configuration references a public relay' }
  $PrivateRelayHost='100.92.182.40'
  $validPort='(?:[1-9]\d{0,3}|[1-5]\d{4}|6[0-4]\d{3}|65[0-4]\d{2}|655[0-2]\d|6553[0-5])'
  $privateRelayEndpoint="^$([regex]::Escape($PrivateRelayHost))(?::$validPort)?$"
  $rendezvousServer=Get-RustDeskConfigEndpoint -Config $config -Setting 'custom-rendezvous-server'
  $relayServer=Get-RustDeskConfigEndpoint -Config $config -Setting 'relay-server'
  if($rendezvousServer -notmatch $privateRelayEndpoint -or $relayServer -notmatch $privateRelayEndpoint){ throw 'RustDesk LocalService configuration does not target the reviewed private relay' }
}
function New-RustDeskHardenedAcl([bool]$IsDirectory) {
  # Build from an empty descriptor: legacy owners and ACEs are untrusted and
  # must not survive into a LocalSystem-consumed configuration store.
  $acl=if($IsDirectory){ [System.Security.AccessControl.DirectorySecurity]::new() }else{ [System.Security.AccessControl.FileSecurity]::new() }
  $system=[System.Security.Principal.SecurityIdentifier]::new('S-1-5-18')
  $acl.SetOwner($system)
  $acl.SetAccessRuleProtection($true,$false)
  $inheritance=if($IsDirectory){ [System.Security.AccessControl.InheritanceFlags]'ContainerInherit, ObjectInherit' }else{ [System.Security.AccessControl.InheritanceFlags]::None }
  foreach($identity in @('S-1-5-18','S-1-5-32-544')){
    $sid=[System.Security.Principal.SecurityIdentifier]::new($identity)
    $rule=[System.Security.AccessControl.FileSystemAccessRule]::new($sid,[System.Security.AccessControl.FileSystemRights]::FullControl,$inheritance,[System.Security.AccessControl.PropagationFlags]::None,[System.Security.AccessControl.AccessControlType]::Allow)
    $acl.AddAccessRule($rule)
  }
  return $acl
}
function Set-RustDeskHardenedAcl([string]$Path,[bool]$IsDirectory) {
  Set-Acl -LiteralPath $Path -AclObject (New-RustDeskHardenedAcl -IsDirectory $IsDirectory) -ErrorAction Stop
}
function Get-RustDeskConfigDirectChildren([string]$Directory) {
  Assert-NonReparseDirectory -Path $Directory -Description 'RustDesk LocalService configuration directory'
  $children=@(Get-ChildItem -LiteralPath $Directory -Force -ErrorAction Stop)
  foreach($child in $children){
    if($child -isnot [System.IO.FileInfo] -or (($child.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0)){ throw 'RustDesk LocalService configuration directory contains an unsafe direct child' }
  }
  return $children
}
function Get-RustDeskRollbackSnapshots([string]$Directory) {
  return @(Get-RustDeskConfigDirectChildren -Directory $Directory | Where-Object { $_.Name -cmatch '^\.RustDesk2\.toml\.rollback-[0-9a-f]{32}$' })
}
function Set-RustDeskConfigChildrenAcl([string]$Directory,[string]$PreservedRollbackPath=$null) {
  # Every direct regular RustDesk.toml/RustDesk2.toml child is hardened.
  # Validate rollback provenance before this operation. A recovery anchor must
  # never be rewritten and then mistaken for installer-created material.
  foreach($child in (Get-RustDeskConfigDirectChildren -Directory $Directory)){
    if($null -ne $PreservedRollbackPath -and [string]::Equals($child.FullName,$PreservedRollbackPath,[System.StringComparison]::OrdinalIgnoreCase)){ continue }
    $file=Get-Item -LiteralPath $child.FullName -Force -ErrorAction Stop
    if($file -isnot [System.IO.FileInfo] -or (($file.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0)){ throw 'RustDesk LocalService configuration directory contains an unsafe direct child' }
    Set-RustDeskHardenedAcl -Path $file.FullName -IsDirectory $false
  }
}
function Get-RustDeskPublishRegularFile([string]$Path,[string]$Description) {
  try {
    $item=Get-Item -LiteralPath $Path -Force -ErrorAction Stop
  } catch {
    throw "$Description must be a nonreparse regular file"
  }
  if($item -isnot [System.IO.FileInfo] -or $item.Length -le 0 -or (($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0)){ throw "$Description must be a nonreparse regular file" }
  return $item
}
function Publish-RustDeskConfigAtomically([string]$StagePath,[string]$DestinationPath) {
  # MoveFileEx replaces only a sibling destination. Keeping both names in one
  # directory makes this a same-volume, write-through publication.
  try {
    $stageFullPath=[System.IO.Path]::GetFullPath($StagePath)
    $destinationFullPath=[System.IO.Path]::GetFullPath($DestinationPath)
    $stageDirectory=[System.IO.Path]::GetDirectoryName($stageFullPath)
    $destinationDirectory=[System.IO.Path]::GetDirectoryName($destinationFullPath)
  } catch {
    throw 'RustDesk configuration publication paths are invalid'
  }
  if([string]::IsNullOrEmpty($stageDirectory) -or -not [string]::Equals($stageDirectory,$destinationDirectory,[System.StringComparison]::OrdinalIgnoreCase)){ throw 'RustDesk configuration publication requires same-directory paths' }
  if([string]::Equals($stageFullPath,$destinationFullPath,[System.StringComparison]::OrdinalIgnoreCase)){ throw 'RustDesk configuration publication requires distinct stage and destination paths' }
  $null=Get-RustDeskPublishRegularFile -Path $stageFullPath -Description 'RustDesk staging configuration'
  try {
    $destinationItem=Get-Item -LiteralPath $destinationFullPath -Force -ErrorAction Stop
  } catch [System.Management.Automation.ItemNotFoundException] {
    $destinationItem=$null
  } catch {
    throw 'RustDesk destination configuration cannot be inspected'
  }
  if($null -ne $destinationItem -and ($destinationItem -isnot [System.IO.FileInfo] -or (($destinationItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0))){ throw 'RustDesk destination configuration must be absent or a nonreparse regular file' }
  try {
    if($null -eq ('RalphSharedConsoleRustDeskPublishNative' -as [type])){
      Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class RalphSharedConsoleRustDeskPublishNative {
  [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
  [return: MarshalAs(UnmanagedType.Bool)]
  public static extern bool MoveFileEx(string existingFileName, string newFileName, uint flags);
}
'@ -ErrorAction Stop
    }
    $MOVEFILE_REPLACE_EXISTING=[uint32]0x1
    $MOVEFILE_WRITE_THROUGH=[uint32]0x8
    $moveFlags=[uint32]($MOVEFILE_REPLACE_EXISTING -bor $MOVEFILE_WRITE_THROUGH)
    $published=[RalphSharedConsoleRustDeskPublishNative]::MoveFileEx($stageFullPath,$destinationFullPath,$moveFlags)
  } catch {
    throw 'RustDesk configuration atomic publication failed'
  }
  if(-not $published){ throw 'RustDesk configuration atomic publication failed' }
}
function Test-RustDeskHardenedFileAcl([string]$Path) {
  $acl=Get-Acl -LiteralPath $Path -ErrorAction Stop
  $system=[System.Security.Principal.SecurityIdentifier]::new('S-1-5-18')
  if($acl.GetOwner([System.Security.Principal.SecurityIdentifier]).Value -cne $system.Value -or -not $acl.AreAccessRulesProtected -or -not $acl.AreAccessRulesCanonical){ return $false }
  $rules=@($acl.GetAccessRules($true,$true,[System.Security.Principal.SecurityIdentifier]))
  if($rules.Count -ne 2){ return $false }
  $seen=@{}
  foreach($rule in $rules){
    if($rule.IsInherited -or $rule.AccessControlType -ne [System.Security.AccessControl.AccessControlType]::Allow -or $rule.FileSystemRights -ne [System.Security.AccessControl.FileSystemRights]::FullControl -or $rule.InheritanceFlags -ne [System.Security.AccessControl.InheritanceFlags]::None -or $rule.PropagationFlags -ne [System.Security.AccessControl.PropagationFlags]::None -or $rule.IdentityReference -isnot [System.Security.Principal.SecurityIdentifier] -or $rule.IdentityReference.Value -notin @('S-1-5-18','S-1-5-32-544') -or $seen.ContainsKey($rule.IdentityReference.Value)){ return $false }
    $seen[$rule.IdentityReference.Value]=$true
  }
  return $seen.Count -eq 2
}
function Test-RalphSharedConsoleHardenedDirectoryAcl([string]$Path,[string]$Description) {
  Assert-NonReparseDirectory -Path $Path -Description $Description
  $acl=Get-Acl -LiteralPath $Path -ErrorAction Stop
  $system=[System.Security.Principal.SecurityIdentifier]::new('S-1-5-18')
  if($acl.GetOwner([System.Security.Principal.SecurityIdentifier]).Value -cne $system.Value -or -not $acl.AreAccessRulesProtected -or -not $acl.AreAccessRulesCanonical){ return $false }
  $rules=@($acl.GetAccessRules($true,$true,[System.Security.Principal.SecurityIdentifier]))
  if($rules.Count -ne 2){ return $false }
  $expectedInheritance=[System.Security.AccessControl.InheritanceFlags]'ContainerInherit, ObjectInherit'
  $seen=@{}
  foreach($rule in $rules){
    if($rule.IsInherited -or $rule.AccessControlType -ne [System.Security.AccessControl.AccessControlType]::Allow -or $rule.FileSystemRights -ne [System.Security.AccessControl.FileSystemRights]::FullControl -or $rule.InheritanceFlags -ne $expectedInheritance -or $rule.PropagationFlags -ne [System.Security.AccessControl.PropagationFlags]::None -or $rule.IdentityReference -isnot [System.Security.Principal.SecurityIdentifier] -or $rule.IdentityReference.Value -notin @('S-1-5-18','S-1-5-32-544') -or $seen.ContainsKey($rule.IdentityReference.Value)){ return $false }
    $seen[$rule.IdentityReference.Value]=$true
  }
  return $seen.Count -eq 2
}
function Get-RalphSharedConsoleDirectChildren([string]$Directory,[string]$Description,[string]$AllowedDirectoryName=$null) {
  Assert-NonReparseDirectory -Path $Directory -Description $Description
  $children=@(Get-ChildItem -LiteralPath $Directory -Force -ErrorAction Stop)
  foreach($child in $children){
    if((($child.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0)){ throw "$Description contains a reparse-point child" }
    if($child -is [System.IO.DirectoryInfo]){
      if($null -eq $AllowedDirectoryName -or -not [string]::Equals($child.Name,$AllowedDirectoryName,[System.StringComparison]::OrdinalIgnoreCase)){ throw "$Description contains an unexpected directory child" }
      continue
    }
    if($child -isnot [System.IO.FileInfo]){ throw "$Description contains an unsafe direct child" }
  }
  return $children
}
function Initialize-RalphSharedConsoleDirectory([string]$Path,[string]$Description,[string]$AllowedDirectoryName=$null) {
  # Never traverse a pre-existing root or child until its object type and
  # reparse status have been checked. Existing regular runtime files are kept,
  # but their inherited/weak ACLs are replaced rather than trusted.
  try {
    $item=Get-Item -LiteralPath $Path -Force -ErrorAction Stop
  } catch [System.Management.Automation.ItemNotFoundException] {
    $item=$null
  }
  if($null -eq $item){ New-Item -ItemType Directory -Path $Path -ErrorAction Stop | Out-Null }
  Assert-NonReparseDirectory -Path $Path -Description $Description
  Set-RustDeskHardenedAcl -Path $Path -IsDirectory $true
  if(-not (Test-RalphSharedConsoleHardenedDirectoryAcl -Path $Path -Description $Description)){ throw "$Description ACL verification failed" }
  foreach($child in (Get-RalphSharedConsoleDirectChildren -Directory $Path -Description $Description -AllowedDirectoryName $AllowedDirectoryName)){
    if($child -is [System.IO.FileInfo]){
      Set-RustDeskHardenedAcl -Path $child.FullName -IsDirectory $false
      if(-not (Test-RustDeskHardenedFileAcl -Path $child.FullName)){ throw "$Description direct file ACL verification failed" }
    }
  }
}
function Restore-RustDeskConfig([string]$RollbackPath,[string]$ExpectedHash,[string]$DestinationPath,[string]$DestinationDirectory) {
  if((Get-RequiredFileHash -Path $RollbackPath -Description 'RustDesk rollback configuration') -ne $ExpectedHash){ throw 'RustDesk rollback configuration hash verification failed' }
  $restoreStage=Join-Path $DestinationDirectory ('.RustDesk2.toml.restore-' + [guid]::NewGuid().ToString('N'))
  try {
    Copy-Item -LiteralPath $RollbackPath -Destination $restoreStage -ErrorAction Stop
    Set-RustDeskHardenedAcl -Path $restoreStage -IsDirectory $false
    if((Get-RequiredFileHash -Path $restoreStage -Description 'RustDesk rollback staging configuration') -ne $ExpectedHash){ throw 'RustDesk rollback staging hash verification failed' }
    Publish-RustDeskConfigAtomically -StagePath $restoreStage -DestinationPath $DestinationPath
    Set-RustDeskHardenedAcl -Path $DestinationPath -IsDirectory $false
    if((Get-RequiredFileHash -Path $DestinationPath -Description 'restored RustDesk configuration') -ne $ExpectedHash){ throw 'RustDesk restored configuration hash verification failed' }
  } finally {
    if(Test-Path -LiteralPath $restoreStage){ Remove-Item -LiteralPath $restoreStage -Force -ErrorAction SilentlyContinue }
  }
}
function Resolve-ConsoleOperator([string]$Operator) {
  if([string]::IsNullOrWhiteSpace($Operator)){ throw 'ConsoleOperator is required' }
  try {
    $canonicalRequested=[System.Security.Principal.NTAccount]::new('NINJATRADER-JDR\Administrator')
    $canonicalSid=$canonicalRequested.Translate([System.Security.Principal.SecurityIdentifier])
    $canonicalAccount=$canonicalSid.Translate([System.Security.Principal.NTAccount]).Value
    $requested=[System.Security.Principal.NTAccount]::new($Operator.Trim())
    $sid=$requested.Translate([System.Security.Principal.SecurityIdentifier])
    $account=$sid.Translate([System.Security.Principal.NTAccount]).Value
  } catch { throw "ConsoleOperator '$Operator' does not resolve to a Windows account" }
  $serviceSids=@('S-1-5-18','S-1-5-19','S-1-5-20')
  if($serviceSids -contains $sid.Value -or $sid.Value -like 'S-1-5-80-*' -or $account -match '^(NT AUTHORITY|NT SERVICE|BUILTIN)\\'){ throw "ConsoleOperator '$account' is a service or built-in identity" }
  if($sid.Value -cne $canonicalSid.Value -or -not [string]::Equals($account,$canonicalAccount,[System.StringComparison]::OrdinalIgnoreCase)){ throw 'ConsoleOperator must be the canonical NINJATRADER-JDR\Administrator account' }
  [PSCustomObject]@{ Account=$canonicalAccount; Sid=$canonicalSid.Value }
}
function Resolve-ValidatedPythonApplication([string]$ExpectedOperatorSid,[object[]]$ApplicationCandidates=$null) {
  $currentIdentity=[System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
  if(-not [string]::Equals($currentIdentity,$ExpectedOperatorSid,[System.StringComparison]::OrdinalIgnoreCase)){ throw 'current installer identity must equal the canonical ConsoleOperator SID before scheduled-task Python resolution' }
  if($PSBoundParameters.ContainsKey('ApplicationCandidates')) {
    $applications=@($ApplicationCandidates)
  } else {
    try {
      $applications=@(Get-Command python.exe -CommandType Application -All -ErrorAction Stop)
    } catch {
      throw 'python.exe application resolution failed in the canonical ConsoleOperator context'
    }
  }
  $safeApplications=@()
  foreach($application in $applications) {
    if($application -isnot [System.Management.Automation.ApplicationInfo]){ continue }
    $candidatePath=[string]$application.Path
    if([string]::IsNullOrWhiteSpace($candidatePath) -or -not [System.IO.Path]::IsPathRooted($candidatePath)){ continue }
    try {
      $absolutePath=[System.IO.Path]::GetFullPath($candidatePath)
    } catch {
      continue
    }
    if(-not [string]::Equals($absolutePath,$candidatePath,[System.StringComparison]::OrdinalIgnoreCase)){ continue }
    try {
      $pythonFile=Get-NonReparseRegularFile -Path $absolutePath -Description 'resolved python.exe application'
    } catch {
      continue
    }
    if($pythonFile.Extension -ine '.exe'){ continue }
    $safeApplications+=@($pythonFile.FullName)
  }
  if($safeApplications.Count -eq 0){ throw 'python.exe application is unavailable after safe candidate validation' }
  if($safeApplications.Count -gt 1){ throw 'python.exe application resolution is ambiguous after safe candidate validation' }
  return $safeApplications[0]
}
if([string]::IsNullOrWhiteSpace($ServerConfig)){ throw 'encrypted ServerConfig is required and is never printed' }
if(($null -eq $UnattendedPassword) -eq [string]::IsNullOrWhiteSpace($UnattendedPasswordFile)){ throw 'provide exactly one permanent unattended password SecureString or protected file' }
$ConsoleOperatorIdentity=Resolve-ConsoleOperator $ConsoleOperator
if($DryRun){ Write-Host "DRY-RUN: validated ConsoleOperator '$($ConsoleOperatorIdentity.Account)' (SID $($ConsoleOperatorIdentity.Sid)); logon trigger and Interactive principal will bind to this operator's VPS virtual-console session" } else { Write-Host "Validated ConsoleOperator '$($ConsoleOperatorIdentity.Account)' (SID $($ConsoleOperatorIdentity.Sid)) for the VPS virtual-console lease monitor" }
Invoke-Checked {
  # Root first: do not inspect or create recordings until the LocalSystem-
  # consumed lease root is a real, verified directory with a fresh DACL.
  Initialize-RalphSharedConsoleDirectory -Path $Root -Description 'RalphSharedConsole root' -AllowedDirectoryName 'recordings'
  $recordingsRoot=Join-Path $Root 'recordings'
  Initialize-RalphSharedConsoleDirectory -Path $recordingsRoot -Description 'RalphSharedConsole recordings directory'
} 'create and verify hardened ProgramData recording and lease directories'
$Installer=Join-Path $env:TEMP "rustdesk-$Version.exe"; $RustDeskExe=Join-Path ${env:ProgramFiles} 'RustDesk\RustDesk.exe'
Invoke-Checked {
  $RustDeskService=Get-Service -Name RustDesk -ErrorAction SilentlyContinue
  if(!(Test-Path $RustDeskExe) -or $null -eq $RustDeskService){
    Invoke-WebRequest -Uri $Url -OutFile $Installer -UseBasicParsing
    if((Get-FileHash $Installer -Algorithm SHA256).Hash.ToLowerInvariant() -ne $Sha256){ throw 'RustDesk SHA256 mismatch' }
    $installerProcess=Start-Process -FilePath $Installer -ArgumentList '--silent-install' -Wait -NoNewWindow -PassThru
    if($installerProcess.ExitCode -ne 0){ throw "RustDesk installer failed with exit code $($installerProcess.ExitCode)" }
  } else { Write-Host 'RustDesk is already installed; reconciling its configuration and service.' }
  if(!(Test-Path $RustDeskExe)){ throw 'RustDesk executable was not installed' }
  $currentIdentity=[System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
  if(-not [string]::Equals($currentIdentity,$ConsoleOperatorIdentity.Sid,[System.StringComparison]::OrdinalIgnoreCase)){ throw 'current installer identity must equal the canonical ConsoleOperator SID before RustDesk secret configuration' }
  $configCommandOutput=@(& $RustDeskExe --config $ServerConfig 2>&1)
  $exitCode=$LASTEXITCODE
  $configCommandOutput=$null
  if($exitCode -ne 0){ throw "RustDesk encrypted ServerConfig import failed with exit code $exitCode" }
  $plain=if($UnattendedPasswordFile){ Get-Content -LiteralPath $UnattendedPasswordFile -Raw -ErrorAction Stop }else{ [System.Net.NetworkCredential]::new('', $UnattendedPassword).Password }
  try {
    if([string]::IsNullOrWhiteSpace($plain)){ throw 'unattended password is empty' }
    $passwordCommandOutput=@(& $RustDeskExe --password $plain 2>&1)
    $exitCode=$LASTEXITCODE
    $passwordCommandOutput=$null
    if($exitCode -ne 0){ throw "RustDesk password configuration failed with exit code $exitCode" }
  } finally { $plain=$null; $passwordCommandOutput=$null }
  $profileKey="HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileList\$($ConsoleOperatorIdentity.Sid)"
  $operatorProfilePath=Get-ItemPropertyValue -LiteralPath $profileKey -Name ProfileImagePath -ErrorAction Stop
  if([string]::IsNullOrWhiteSpace($operatorProfilePath)){ throw 'ConsoleOperator profile path is empty' }
  $operatorProfilePath=[Environment]::ExpandEnvironmentVariables($operatorProfilePath)
  $operatorRustDeskConfig=Join-Path $operatorProfilePath 'AppData\Roaming\RustDesk\config\RustDesk2.toml'
  $null=Get-NonReparseRegularFile -Path $operatorRustDeskConfig -Description 'ConsoleOperator RustDesk configuration'
  $localServiceConfigDirectory=Join-Path $env:WINDIR 'ServiceProfiles\LocalService\AppData\Roaming\RustDesk\config'
  $localServiceRustDeskConfig=Join-Path $localServiceConfigDirectory 'RustDesk2.toml'
  $serviceConfig=@(& sc.exe qc RustDesk 2>&1)
  if($LASTEXITCODE -ne 0){ throw "RustDesk service configuration query failed with exit code $LASTEXITCODE" }
  $serviceIdentityLine=@($serviceConfig | Where-Object { $_ -match '^\s*SERVICE_START_NAME\s*:' }) | Select-Object -First 1
  $serviceIdentityMatch=$null
  if($null -ne $serviceIdentityLine){
    $serviceIdentityMatch=[regex]::Match([string]$serviceIdentityLine,'^\s*SERVICE_START_NAME\s*:\s*(.+?)\s*$')
  }
  if($null -eq $serviceIdentityMatch -or -not $serviceIdentityMatch.Success){ throw 'RustDesk service identity is missing from sc.exe qc output' }
  $serviceIdentity=$serviceIdentityMatch.Groups[1].Value.Trim()
  if($serviceIdentity -notin @('LocalSystem','NT AUTHORITY\SYSTEM')){ throw 'RustDesk service identity must be LocalSystem (NT AUTHORITY\SYSTEM)' }
  & sc.exe config RustDesk start= auto
  $exitCode=$LASTEXITCODE
  if($exitCode -ne 0){ throw "RustDesk service automatic-start configuration failed with exit code $exitCode" }
  $serviceWasStopped=$false; $hadPriorConfig=$false; $replacementAttempted=$false; $rollbackRestored=$false; $rollbackSnapshotExistedBeforeInvocation=$false; $enrollmentSucceeded=$false; $preserveRollbackSnapshot=$false; $rollbackPath=$null; $priorConfigHash=$null; $stagePath=$null; $failureStage='ServiceStop'
  try {
    Stop-Service -Name RustDesk -ErrorAction Stop
    Wait-RustDeskServiceState -ExpectedState 'Stopped'
    $serviceWasStopped=$true
    $failureStage='ConfigDirectoryCreate'
    New-Item -ItemType Directory -Path $localServiceConfigDirectory -Force -ErrorAction Stop | Out-Null
    $failureStage='ConfigDirectoryAssert'
    Assert-NonReparseDirectory -Path $localServiceConfigDirectory -Description 'RustDesk LocalService configuration directory'
    # Snapshot discovery and provenance precede every ACL write.  In
    # particular, never make an inherited/weak rollback file look trustworthy.
    $failureStage='RollbackSnapshotDiscovery'
    $rollbackSnapshots=Get-RustDeskRollbackSnapshots -Directory $localServiceConfigDirectory
    if($rollbackSnapshots.Count -gt 1){ throw 'multiple anchored RustDesk rollback snapshots are unsafe' }
    if($rollbackSnapshots.Count -eq 1){
      $rollbackPath=$rollbackSnapshots[0].FullName
      $failureStage='RollbackSnapshotProvenance'
      $null=Get-NonReparseRegularFile -Path $rollbackPath -Description 'RustDesk rollback configuration'
      if(-not (Test-RustDeskHardenedFileAcl -Path $rollbackPath)){ throw 'existing RustDesk rollback snapshot provenance is unsafe' }
      $failureStage='RollbackSnapshotHash'
      $priorConfigHash=Get-RequiredFileHash -Path $rollbackPath -Description 'RustDesk rollback configuration'
      $hadPriorConfig=$true
      $rollbackSnapshotExistedBeforeInvocation=$true
      $preserveRollbackSnapshot=$true
    }
    $failureStage='ConfigDirectoryAcl'
    Set-RustDeskHardenedAcl -Path $localServiceConfigDirectory -IsDirectory $true
    $failureStage='ConfigChildrenAcl'
    Set-RustDeskConfigChildrenAcl -Directory $localServiceConfigDirectory -PreservedRollbackPath $rollbackPath
    $failureStage='OriginalConfigPresenceCheck'
    if($null -eq $rollbackPath -and (Test-Path -LiteralPath $localServiceRustDeskConfig)){
      $failureStage='OriginalConfigHash'
      $priorConfigHash=Get-RequiredFileHash -Path $localServiceRustDeskConfig -Description 'existing RustDesk LocalService configuration'
      $hadPriorConfig=$true
      $failureStage='RollbackSnapshotCreate'
      $rollbackPath=Join-Path $localServiceConfigDirectory ('.RustDesk2.toml.rollback-' + [guid]::NewGuid().ToString('N'))
      Copy-Item -LiteralPath $localServiceRustDeskConfig -Destination $rollbackPath -ErrorAction Stop
      $failureStage='RollbackSnapshotAcl'
      Set-RustDeskHardenedAcl -Path $rollbackPath -IsDirectory $false
      $failureStage='RollbackSnapshotHash'
      if((Get-RequiredFileHash -Path $rollbackPath -Description 'RustDesk rollback configuration') -ne $priorConfigHash){ throw 'RustDesk rollback configuration hash verification failed' }
    }
    $failureStage='StagePathCreate'
    $stagePath=Join-Path $localServiceConfigDirectory ('.RustDesk2.toml.stage-' + [guid]::NewGuid().ToString('N'))
    $failureStage='StageCopy'
    Copy-Item -LiteralPath $operatorRustDeskConfig -Destination $stagePath -ErrorAction Stop
    $failureStage='StageAcl'
    Set-RustDeskHardenedAcl -Path $stagePath -IsDirectory $false
    $failureStage='SourceConfigHash'
    $sourceConfigHash=Get-RequiredFileHash -Path $operatorRustDeskConfig -Description 'ConsoleOperator RustDesk configuration'
    $failureStage='StageConfigHash'
    $stageConfigHash=Get-RequiredFileHash -Path $stagePath -Description 'RustDesk staging configuration'
    $failureStage='StageHashCompare'
    if($sourceConfigHash -ne $stageConfigHash){ throw 'RustDesk staging configuration hash verification failed' }
    $failureStage='ReplacementAttempt'
    $replacementAttempted=$true
    Publish-RustDeskConfigAtomically -StagePath $stagePath -DestinationPath $localServiceRustDeskConfig
    $failureStage='FinalDirectoryAcl'
    Set-RustDeskHardenedAcl -Path $localServiceConfigDirectory -IsDirectory $true
    $failureStage='FinalFileAcl'
    Set-RustDeskHardenedAcl -Path $localServiceRustDeskConfig -IsDirectory $false
    $failureStage='FinalConfigHash'
    $finalConfigHash=Get-RequiredFileHash -Path $localServiceRustDeskConfig -Description 'RustDesk LocalService configuration'
    if($finalConfigHash -ne $sourceConfigHash){ throw 'RustDesk LocalService configuration hash verification failed' }
    $failureStage='RelayValidation'
    Assert-RustDeskPrivateRelayConfig -Path $localServiceRustDeskConfig
    $failureStage='ServiceStart'
    Start-Service -Name RustDesk -ErrorAction Stop
    Wait-RustDeskServiceState -ExpectedState 'Running'
    $failureStage='IdReadiness'
    $RustDeskId=Get-RustDeskReadyId -Executable $RustDeskExe
    $enrollmentSucceeded=$true
  } catch {
    $failureExceptionType='UnknownException'
    if($null -ne $_ -and $null -ne $_.Exception){
      $failureExceptionType=$_.Exception.GetType().Name
    }
    if($serviceWasStopped){
      if(-not $replacementAttempted){
        try {
          Start-Service -Name RustDesk -ErrorAction Stop
          Wait-RustDeskServiceState -ExpectedState 'Running'
        } catch {
          $unchangedStopConfirmed=$false
          try {
            Stop-RustDeskServiceForRollback
            $unchangedStopConfirmed=$true
          } catch {
            $unchangedStopConfirmed=$false
          }
          if($unchangedStopConfirmed){ throw (New-RustDeskEnrollmentFailure -Stage $failureStage -ExceptionType $failureExceptionType -RecoveryDisposition 'UnchangedConfigurationCouldNotBeRestoredToServiceStopped') }
          throw (New-RustDeskEnrollmentFailure -Stage $failureStage -ExceptionType $failureExceptionType -RecoveryDisposition 'UnchangedConfigurationCouldNotBeRestoredToServiceStopUnconfirmed')
        }
        throw (New-RustDeskEnrollmentFailure -Stage $failureStage -ExceptionType $failureExceptionType -RecoveryDisposition 'UnchangedConfigurationServiceRunning')
      }
      $restored=$false; $rollbackRestored=$false; $rollbackStopped=$false
      try {
        Stop-RustDeskServiceForRollback
        $rollbackStopped=$true
        if(-not $hadPriorConfig -or $null -eq $rollbackPath -or $null -eq $priorConfigHash){ throw 'no hash-verified prior RustDesk LocalService configuration is available' }
        Restore-RustDeskConfig -RollbackPath $rollbackPath -ExpectedHash $priorConfigHash -DestinationPath $localServiceRustDeskConfig -DestinationDirectory $localServiceConfigDirectory
        $rollbackRestored=$true
        Start-Service -Name RustDesk -ErrorAction Stop
        Wait-RustDeskServiceState -ExpectedState 'Running'
        $restored=$true
      } catch {
        try {
          Stop-RustDeskServiceForRollback
          $rollbackStopped=$true
        } catch {
          $rollbackStopped=$false
        }
      }
      # This post-replacement disposition is refined in finally to retain a
      # validated anchor that was present before an earlier failed retry.
      $preserveRollbackSnapshot=$replacementAttempted -and -not $rollbackRestored
      if($restored){ throw (New-RustDeskEnrollmentFailure -Stage $failureStage -ExceptionType $failureExceptionType -RecoveryDisposition 'VerifiedRollbackServiceRunning') }
      if($rollbackRestored -and $rollbackStopped){ throw (New-RustDeskEnrollmentFailure -Stage $failureStage -ExceptionType $failureExceptionType -RecoveryDisposition 'VerifiedRollbackServiceStopped') }
      if($rollbackRestored){ throw (New-RustDeskEnrollmentFailure -Stage $failureStage -ExceptionType $failureExceptionType -RecoveryDisposition 'VerifiedRollbackServiceStopUnconfirmed') }
      if($rollbackStopped){ throw (New-RustDeskEnrollmentFailure -Stage $failureStage -ExceptionType $failureExceptionType -RecoveryDisposition 'VerifiedRollbackUnavailableServiceStopped') }
      throw (New-RustDeskEnrollmentFailure -Stage $failureStage -ExceptionType $failureExceptionType -RecoveryDisposition 'VerifiedRollbackUnavailableServiceStopUnconfirmed')
    }
    throw (New-RustDeskEnrollmentFailure -Stage $failureStage -ExceptionType $failureExceptionType -RecoveryDisposition 'ServiceStopUnconfirmedNoConfigurationRecovery')
  } finally {
    $preserveRollbackSnapshot=Get-RustDeskRollbackSnapshotPreservation -RollbackSnapshotExistedBeforeInvocation $rollbackSnapshotExistedBeforeInvocation -ReplacementAttempted $replacementAttempted -RollbackRestored $rollbackRestored -EnrollmentSucceeded $enrollmentSucceeded
    if($null -ne $stagePath -and (Test-Path -LiteralPath $stagePath)){ Remove-Item -LiteralPath $stagePath -Force -ErrorAction SilentlyContinue }
    if(-not $preserveRollbackSnapshot -and $null -ne $rollbackPath -and (Test-Path -LiteralPath $rollbackPath)){ Remove-Item -LiteralPath $rollbackPath -Force -ErrorAction SilentlyContinue }
  }
} 'install or reconcile RustDesk, import encrypted config, and verify service/ID'
Invoke-Checked {
  Invoke-PowerCfg @('/setacvalueindex','SCHEME_CURRENT','SUB_VIDEO','VIDEOIDLE','0') 'set active-scheme AC display timeout'
  Invoke-PowerCfg @('/setdcvalueindex','SCHEME_CURRENT','SUB_VIDEO','VIDEOIDLE','0') 'set active-scheme DC display timeout'
  Invoke-PowerCfg @('/setacvalueindex','SCHEME_CURRENT','SUB_SLEEP','STANDBYIDLE','0') 'set active-scheme AC standby timeout'
  Invoke-PowerCfg @('/setdcvalueindex','SCHEME_CURRENT','SUB_SLEEP','STANDBYIDLE','0') 'set active-scheme DC standby timeout'
  Invoke-PowerCfg @('/hibernate','off') 'disable hibernate'
  Invoke-PowerCfg @('/setactive','SCHEME_CURRENT') 'refresh the active scheme'
  Assert-ZeroPower 'SUB_VIDEO' 'VIDEOIDLE'
  Assert-ZeroPower 'SUB_SLEEP' 'STANDBYIDLE'
  if((Get-ItemPropertyValue -Path 'HKLM:\SYSTEM\CurrentControlSet\Control\Power' -Name HibernateEnabled) -ne 0){ throw 'hibernate disable could not be verified' }
} 'disable display/system sleep and hibernate on AC/DC and verify values'
Invoke-Checked { New-Item -Path 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate\AU' -Force | Out-Null; Set-ItemProperty -Path 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate\AU' -Name NoAutoRebootWithLoggedOnUsers -Type DWord -Value 1; if((Get-ItemPropertyValue -Path 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate\AU' -Name NoAutoRebootWithLoggedOnUsers) -ne 1){ throw 'NoAutoRebootWithLoggedOnUsers verification failed' }; if((Get-ItemPropertyValue -Path 'HKLM:\System\CurrentControlSet\Control\Terminal Server' -Name fDenyTSConnections) -ne 0){ throw 'RDP break-glass is not enabled' } } 'disable logged-on automatic update reboot while preserving enabled RDP'
$Lease=Join-Path $PSScriptRoot 'nt_ui_lease.py'
Invoke-Checked {
  $expectedArguments="`"$Lease`" --root `"$Root`" monitor --interval 0.1"
  $PythonExe=Resolve-ValidatedPythonApplication -ExpectedOperatorSid $ConsoleOperatorIdentity.Sid
  $action=New-ScheduledTaskAction -Execute $PythonExe -Argument $expectedArguments
  $trigger=New-ScheduledTaskTrigger -AtLogOn -User $ConsoleOperatorIdentity.Account
  $principal=New-ScheduledTaskPrincipal -UserId $ConsoleOperatorIdentity.Account -LogonType Interactive -RunLevel Highest
  $settings=New-ScheduledTaskSettingsSet -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero)
  Register-ScheduledTask -TaskName 'RalphSharedConsoleLeaseMonitor' -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null
  $task=Get-ScheduledTask -TaskName 'RalphSharedConsoleLeaseMonitor'
  $taskXml=[xml](Export-ScheduledTask -TaskName 'RalphSharedConsoleLeaseMonitor')
  $taskNamespaces=[System.Xml.XmlNamespaceManager]::new($taskXml.NameTable)
  $taskNamespaces.AddNamespace('task',$taskXml.DocumentElement.NamespaceURI)
  $principalNodes=$taskXml.SelectNodes('/task:Task/task:Principals/task:Principal',$taskNamespaces)
  $triggerNodes=$taskXml.SelectNodes('/task:Task/task:Triggers/*',$taskNamespaces)
  $logonTriggerNodes=$taskXml.SelectNodes('/task:Task/task:Triggers/task:LogonTrigger',$taskNamespaces)
  $actionNodes=$taskXml.SelectNodes('/task:Task/task:Actions/*',$taskNamespaces)
  $execNodes=$taskXml.SelectNodes('/task:Task/task:Actions/task:Exec',$taskNamespaces)
  if($principalNodes.Count -ne 1 -or $principalNodes[0].SelectSingleNode('task:UserId',$taskNamespaces).InnerText -ne $ConsoleOperatorIdentity.Sid -or $principalNodes[0].SelectSingleNode('task:LogonType',$taskNamespaces).InnerText -ne 'InteractiveToken' -or $principalNodes[0].SelectSingleNode('task:RunLevel',$taskNamespaces).InnerText -ne 'HighestAvailable' -or $triggerNodes.Count -ne 1 -or $logonTriggerNodes.Count -ne 1 -or $logonTriggerNodes[0].SelectSingleNode('task:UserId',$taskNamespaces).InnerText -ne $ConsoleOperatorIdentity.Account -or $actionNodes.Count -ne 1 -or $execNodes.Count -ne 1 -or $execNodes[0].SelectSingleNode('task:Command',$taskNamespaces).InnerText -ne $PythonExe -or $execNodes[0].SelectSingleNode('task:Arguments',$taskNamespaces).InnerText -ne $expectedArguments){ throw 'lease monitor is not interactive console scoped' }
  Start-ScheduledTask -TaskName 'RalphSharedConsoleLeaseMonitor' -ErrorAction Stop
  $monitorDeadline=(Get-Date).AddSeconds(30)
  do {
    $monitorTask=Get-ScheduledTask -TaskName 'RalphSharedConsoleLeaseMonitor' -ErrorAction Stop
    if($monitorTask.State.ToString() -eq 'Running'){ break }
    if((Get-Date) -ge $monitorDeadline){ throw 'lease monitor did not enter Running state for the current canonical Administrator session' }
    Start-Sleep -Seconds 1
  } while($true)
} "install and start Interactive continuous UI monitor for validated VPS virtual-console operator '$($ConsoleOperatorIdentity.Account)'"
Write-Host 'Completed without rebooting, restarting NinjaTrader, or disabling RDP.'
