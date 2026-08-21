[CmdletBinding()]
param()

$ErrorActionPreference='Stop'

# This command has no inputs. The entry point below supplies the sole production
# target: the LocalService RustDesk configuration directory.
function Write-RustDeskRecoveryMarker([string]$Marker,[bool]$SnapshotVerified,[bool]$DestinationVerified,[bool]$ServiceRunning,[bool]$ServiceStopped) {
  [Console]::Out.WriteLine(('SAFE_RUSTDESK_RECOVERY {0} snapshotHashVerified={1} destinationVerified={2} serviceRunning={3} serviceStopped={4}' -f $Marker,$SnapshotVerified,$DestinationVerified,$ServiceRunning,$ServiceStopped))
}

class RustDeskRecoverySentinelException : System.Exception {
  [string]$FailureCode
  RustDeskRecoverySentinelException([string]$Code) : base($Code) {
    $this.FailureCode=$Code
  }
}

function Throw-RecoveryFailure([string]$FailureCode) {
  throw [RustDeskRecoverySentinelException]::new($FailureCode)
}

function Assert-RecoveryRustDeskLocalSystem([scriptblock]$QueryServiceConfiguration=$null) {
  try {
    $serviceConfiguration=if($null -eq $QueryServiceConfiguration){ @(& sc.exe qc RustDesk 2>&1) }else{ @(& $QueryServiceConfiguration) }
    if($LASTEXITCODE -ne 0 -and $null -eq $QueryServiceConfiguration){ Throw-RecoveryFailure 'ServiceIdentityRejected' }
    $identityLine=@($serviceConfiguration | Where-Object { $_ -match '^\s*SERVICE_START_NAME\s*:' }) | Select-Object -First 1
    $identityMatch=if($null -eq $identityLine){ $null }else{ [regex]::Match([string]$identityLine,'^\s*SERVICE_START_NAME\s*:\s*(.+?)\s*$') }
    if($null -eq $identityMatch -or -not $identityMatch.Success -or $identityMatch.Groups[1].Value.Trim() -notin @('LocalSystem','NT AUTHORITY\SYSTEM')){ Throw-RecoveryFailure 'ServiceIdentityRejected' }
  } catch [RustDeskRecoverySentinelException] { throw } catch { Throw-RecoveryFailure 'ServiceIdentityRejected' }
}

function Get-RecoveryFailureCode([System.Management.Automation.ErrorRecord]$ErrorRecord) {
  if($null -eq $ErrorRecord -or $null -eq $ErrorRecord.Exception){ return 'InternalFailure' }

  # Windows PowerShell can wrap a thrown sentinel in RuntimeException and retain
  # it through either ErrorRecord.Exception or InnerException. Follow only those
  # exception links, with identity-based cycle detection and a fixed bound.
  $pending=[System.Collections.Generic.List[System.Exception]]::new()
  $seen=[System.Collections.Generic.List[System.Exception]]::new()
  [void]$pending.Add($ErrorRecord.Exception)
  $maximumExceptions=16
  while($pending.Count -gt 0 -and $seen.Count -lt $maximumExceptions){
    $lastIndex=$pending.Count-1
    $current=$pending[$lastIndex]
    $pending.RemoveAt($lastIndex)
    if($null -eq $current){ continue }

    $alreadySeen=$false
    foreach($seenException in $seen){
      if([object]::ReferenceEquals($seenException,$current)){
        $alreadySeen=$true
        break
      }
    }
    if($alreadySeen){ continue }
    [void]$seen.Add($current)

    if($current -is [RustDeskRecoverySentinelException]){
      switch($current.FailureCode){
        'ServiceIdentityRejected' { return 'ServiceIdentityRejected' }
        'SnapshotProvenanceRejected' { return 'SnapshotProvenanceRejected' }
        'SnapshotUnavailable' { return 'SnapshotUnavailable' }
        'UnsafeObject' { return 'UnsafeObject' }
        'ACLUnavailable' { return 'ACLUnavailable' }
        'AtomicPublishUnavailable' { return 'AtomicPublishUnavailable' }
        'RestoreVerificationFailed' { return 'RestoreVerificationFailed' }
        'ServiceStartUnavailable' { return 'ServiceStartUnavailable' }
        'ServiceNotStopped' { return 'ServiceNotStopped' }
        default { return 'InternalFailure' }
      }
    }

    try { $innerException=$current.InnerException } catch { $innerException=$null }
    if($null -ne $innerException){ [void]$pending.Add($innerException) }
    if($current -is [System.Management.Automation.RuntimeException]){
      try { $wrappedErrorRecord=$current.ErrorRecord } catch { $wrappedErrorRecord=$null }
      if($null -ne $wrappedErrorRecord -and $null -ne $wrappedErrorRecord.Exception){
        [void]$pending.Add($wrappedErrorRecord.Exception)
      }
    }
  }
  return 'InternalFailure'
}

function Assert-RecoveryDirectory([string]$Path) {
  try { $item=Get-Item -LiteralPath $Path -Force -ErrorAction Stop } catch { Throw-RecoveryFailure 'UnsafeObject' }
  if($item -isnot [System.IO.DirectoryInfo] -or (($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0)){ Throw-RecoveryFailure 'UnsafeObject' }
  return $item
}

function Get-RecoveryRegularFile([string]$Path) {
  try {
    if(-not (Test-Path -LiteralPath $Path -PathType Leaf)){ Throw-RecoveryFailure 'UnsafeObject' }
    $item=Get-Item -LiteralPath $Path -Force -ErrorAction Stop
  } catch [RustDeskRecoverySentinelException] { throw } catch { Throw-RecoveryFailure 'UnsafeObject' }
  if($item -isnot [System.IO.FileInfo] -or $item.Length -le 0 -or (($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0)){ Throw-RecoveryFailure 'UnsafeObject' }
  return $item
}

function Get-RecoveryHash([string]$Path) {
  $null=Get-RecoveryRegularFile -Path $Path
  return (Get-FileHash -LiteralPath $Path -Algorithm SHA256 -ErrorAction Stop).Hash.ToLowerInvariant()
}

function Test-InstallerRollbackSnapshotAcl([System.Security.AccessControl.FileSystemSecurity]$Acl) {
  if($null -eq $Acl -or -not $Acl.AreAccessRulesProtected -or -not $Acl.AreAccessRulesCanonical){ Throw-RecoveryFailure 'SnapshotProvenanceRejected' }
  $system=[System.Security.Principal.SecurityIdentifier]::new('S-1-5-18')
  if($Acl.GetOwner([System.Security.Principal.SecurityIdentifier]).Value -cne $system.Value){ Throw-RecoveryFailure 'SnapshotProvenanceRejected' }
  $rules=@($Acl.GetAccessRules($true,$true,[System.Security.Principal.SecurityIdentifier]))
  $expectedSids=@('S-1-5-18','S-1-5-32-544')
  if($rules.Count -ne $expectedSids.Count){ Throw-RecoveryFailure 'SnapshotProvenanceRejected' }
  $observedSids=@{}
  foreach($rule in $rules){
    if($rule.IsInherited -or $rule.AccessControlType -ne [System.Security.AccessControl.AccessControlType]::Allow -or
      $rule.FileSystemRights -ne [System.Security.AccessControl.FileSystemRights]::FullControl -or
      $rule.InheritanceFlags -ne [System.Security.AccessControl.InheritanceFlags]::None -or
      $rule.PropagationFlags -ne [System.Security.AccessControl.PropagationFlags]::None -or
      $rule.IdentityReference -isnot [System.Security.Principal.SecurityIdentifier]){ Throw-RecoveryFailure 'SnapshotProvenanceRejected' }
    $sid=$rule.IdentityReference.Value
    if($sid -notin $expectedSids -or $observedSids.ContainsKey($sid)){ Throw-RecoveryFailure 'SnapshotProvenanceRejected' }
    $observedSids[$sid]=$true
  }
  if($observedSids.Count -ne $expectedSids.Count){ Throw-RecoveryFailure 'SnapshotProvenanceRejected' }
}

function Assert-InstallerRollbackSnapshotProvenance([string]$Path) {
  # A legacy rollback snapshot has no persisted digest. Its exact installer name,
  # regular-file shape, owner, and hardened DACL are its production provenance proof.
  if([System.IO.Path]::GetFileName($Path) -cnotmatch '^\.RustDesk2\.toml\.rollback-[0-9a-f]{32}$'){ Throw-RecoveryFailure 'SnapshotProvenanceRejected' }
  $snapshot=Get-RecoveryRegularFile -Path $Path
  try {
    Test-InstallerRollbackSnapshotAcl -Acl (Get-Acl -LiteralPath $snapshot.FullName -ErrorAction Stop)
  } catch [RustDeskRecoverySentinelException] { throw } catch { Throw-RecoveryFailure 'SnapshotProvenanceRejected' }
  return $snapshot
}

function Get-RecoveryDirectChildren([string]$Directory) {
  $null=Assert-RecoveryDirectory -Path $Directory
  try { $children=@(Get-ChildItem -LiteralPath $Directory -Force -ErrorAction Stop) } catch { Throw-RecoveryFailure 'UnsafeObject' }
  foreach($child in $children){
    if($child -isnot [System.IO.FileInfo] -or (($child.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0)){ Throw-RecoveryFailure 'UnsafeObject' }
  }
  return $children
}

function New-RecoveryHardenedAcl([bool]$IsDirectory) {
  if($IsDirectory){ $acl=[System.Security.AccessControl.DirectorySecurity]::new() }else{ $acl=[System.Security.AccessControl.FileSecurity]::new() }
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

function Set-RecoveryConfigAcl([string]$Path) {
  # Enumerate and validate the complete direct-child set before changing ACLs.
  # Do not recurse: an explicit child DACL is required for every file boundary.
  $directory=Assert-RecoveryDirectory -Path $Path
  $children=@(Get-RecoveryDirectChildren -Directory $directory.FullName)
  Set-Acl -LiteralPath $directory.FullName -AclObject (New-RecoveryHardenedAcl -IsDirectory $true) -ErrorAction Stop
  foreach($child in $children){
    # Re-check the object immediately before mutation so a replaced child cannot
    # turn the bounded direct-file operation into a link or directory operation.
    try { $current=Get-Item -LiteralPath $child.FullName -Force -ErrorAction Stop } catch { Throw-RecoveryFailure 'UnsafeObject' }
    if($current -isnot [System.IO.FileInfo] -or (($current.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0)){ Throw-RecoveryFailure 'UnsafeObject' }
    Set-Acl -LiteralPath $current.FullName -AclObject (New-RecoveryHardenedAcl -IsDirectory $false) -ErrorAction Stop
  }
}

function Set-RecoveryStageAcl([string]$StagePath,[string]$SnapshotPath) {
  Set-Acl -LiteralPath $StagePath -AclObject (Get-Acl -LiteralPath $SnapshotPath -ErrorAction Stop) -ErrorAction Stop
}

function Get-InstallerRollbackSnapshot([string]$ConfigDirectory) {
  try { $matches=@(Get-ChildItem -LiteralPath $ConfigDirectory -Force -File -ErrorAction Stop | Where-Object { $_.Name -cmatch '^\.RustDesk2\.toml\.rollback-[0-9a-f]{32}$' }) } catch { Throw-RecoveryFailure 'SnapshotUnavailable' }
  if($matches.Count -ne 1){ Throw-RecoveryFailure 'SnapshotUnavailable' }
  return (Get-RecoveryRegularFile -Path $matches[0].FullName)
}

function Remove-StaleRecoveryStages([string]$ConfigDirectory) {
  $staleStages=@(Get-ChildItem -LiteralPath $ConfigDirectory -Force -File -ErrorAction Stop | Where-Object { $_.Name -cmatch '^\.RustDesk2\.toml\.recovery-stage-[0-9a-f]{32}$' })
  foreach($stage in $staleStages){
    $null=Get-RecoveryRegularFile -Path $stage.FullName
    Remove-Item -LiteralPath $stage.FullName -Force -ErrorAction Stop
  }
}

function Publish-RecoveryAtomically([string]$StagePath,[string]$DestinationPath) {
  if($null -eq ('RalphRustDeskRecoveryNative' -as [type])){
    Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class RalphRustDeskRecoveryNative {
  [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
  [return: MarshalAs(UnmanagedType.Bool)]
  public static extern bool MoveFileEx(string existingFileName, string newFileName, uint flags);
}
'@ -ErrorAction Stop
  }
  # Both paths are in the destination directory, making this a same-volume atomic
  # publication with MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH.
  $MOVEFILE_REPLACE_EXISTING=[uint32]0x1
  $MOVEFILE_WRITE_THROUGH=[uint32]0x8
  $moveFlags=$MOVEFILE_REPLACE_EXISTING -bor $MOVEFILE_WRITE_THROUGH
  if(-not [RalphRustDeskRecoveryNative]::MoveFileEx($StagePath,$DestinationPath,$moveFlags)){ Throw-RecoveryFailure 'AtomicPublishUnavailable' }
}

function Invoke-RustDeskRollbackRecoveryTransaction([string]$ConfigDirectory,[psobject]$ServiceAdapter,[scriptblock]$AssertSnapshotProvenance,[scriptblock]$SetDirectoryAcl,[scriptblock]$SetStageAcl,[scriptblock]$AtomicPublish) {
  # These internal seams allow a non-administrator fixture. The production entry
  # point supplies the snapshot provenance validator, ACL writers, and MoveFileEx implementation.
  $snapshotVerified=$false
  $destinationVerified=$false
  $serviceRunning=$false
  $serviceStopped=$false
  $failureCode='InternalFailure'
  $stagePath=$null
  $serviceVerifiedStoppedAtEntry=$false
  $startAttempted=$false
  $destinationPath=Join-Path $ConfigDirectory 'RustDesk2.toml'

  if($null -eq $AssertSnapshotProvenance -or $null -eq $SetDirectoryAcl -or $null -eq $SetStageAcl -or $null -eq $AtomicPublish){
    return [pscustomobject]@{ SnapshotVerified=$snapshotVerified; DestinationVerified=$destinationVerified; ServiceRunning=$serviceRunning; ServiceStopped=$serviceStopped; FailureCode=$failureCode }
  }

  # This is a true no-side-effect precondition: a service not verified stopped is
  # never stopped by this helper.
  try { $entryStatus=& $ServiceAdapter.GetStatus } catch {
    $failureCode='ServiceStartUnavailable'
    return [pscustomobject]@{ SnapshotVerified=$snapshotVerified; DestinationVerified=$destinationVerified; ServiceRunning=$serviceRunning; ServiceStopped=$serviceStopped; FailureCode=$failureCode }
  }
  if($entryStatus -cne 'Stopped'){
    $serviceRunning=($entryStatus -ceq 'Running')
    return [pscustomobject]@{ SnapshotVerified=$snapshotVerified; DestinationVerified=$destinationVerified; ServiceRunning=$serviceRunning; ServiceStopped=$false; FailureCode='ServiceNotStopped' }
  }
  $serviceStopped=$true
  $serviceVerifiedStoppedAtEntry=$true

  try {
    $null=Assert-RecoveryDirectory -Path $ConfigDirectory
    # Refuse an absent or unsafe live destination before accepting a snapshot, so
    # the failure marker cannot claim either file was verified.
    $destination=Get-RecoveryRegularFile -Path $destinationPath
    $snapshot=Get-InstallerRollbackSnapshot -ConfigDirectory $ConfigDirectory
    try { $snapshot=& $AssertSnapshotProvenance $snapshot.FullName } catch { Throw-RecoveryFailure 'SnapshotProvenanceRejected' }
    if($snapshot -isnot [System.IO.FileInfo]){ Throw-RecoveryFailure 'SnapshotProvenanceRejected' }
    $snapshotHash=Get-RecoveryHash -Path $snapshot.FullName
    $snapshotVerified=$true

    try { & $SetDirectoryAcl $ConfigDirectory } catch { Throw-RecoveryFailure 'ACLUnavailable' }
    Remove-StaleRecoveryStages -ConfigDirectory $ConfigDirectory
    $nonce=[guid]::NewGuid().ToString('N')
    $stagePath=Join-Path $ConfigDirectory ('.RustDesk2.toml.recovery-stage-' + $nonce)
    Copy-Item -LiteralPath $snapshot.FullName -Destination $stagePath -ErrorAction Stop
    try { & $SetStageAcl $stagePath $snapshot.FullName } catch { Throw-RecoveryFailure 'ACLUnavailable' }
    if((Get-RecoveryHash -Path $stagePath) -cne $snapshotHash){ Throw-RecoveryFailure 'RestoreVerificationFailed' }
    try { & $AtomicPublish $stagePath $destinationPath } catch { Throw-RecoveryFailure 'AtomicPublishUnavailable' }
    $stagePath=$null
    if((Get-RecoveryHash -Path $destinationPath) -cne $snapshotHash){ Throw-RecoveryFailure 'RestoreVerificationFailed' }
    $destinationVerified=$true

    # Service start follows only the post-publish hash verification.
    $startAttempted=$true
    try { & $ServiceAdapter.Start } catch { Throw-RecoveryFailure 'ServiceStartUnavailable' }
    try { $startStatus=& $ServiceAdapter.GetStatus } catch { Throw-RecoveryFailure 'ServiceStartUnavailable' }
    $serviceRunning=($startStatus -ceq 'Running')
    $serviceStopped=($startStatus -ceq 'Stopped')
    if(-not $serviceRunning){ Throw-RecoveryFailure 'ServiceStartUnavailable' }
    $failureCode=$null
  } catch {
    $failureCode=Get-RecoveryFailureCode -ErrorRecord $_
    # Post-precondition failures always make a stop attempt, then independently
    # verify the resulting state; no marker is based on a local assignment alone.
    if($serviceVerifiedStoppedAtEntry){
      try { & $ServiceAdapter.Stop } catch { }
      # A Stop error is not authoritative: GetStatus below determines the marker.
      try {
        $finalStatus=& $ServiceAdapter.GetStatus
        $serviceStopped=($finalStatus -ceq 'Stopped')
        $serviceRunning=($finalStatus -ceq 'Running')
      } catch {
        $serviceStopped=$false
        $serviceRunning=$false
      }
    }
    if($startAttempted){ $failureCode='ServiceStartUnavailable' }
  } finally {
    if($null -ne $stagePath -and (Test-Path -LiteralPath $stagePath)){ Remove-Item -LiteralPath $stagePath -Force -ErrorAction SilentlyContinue }
    # The installer rollback snapshot is retained on success and failure.
  }
  return [pscustomobject]@{ SnapshotVerified=$snapshotVerified; DestinationVerified=$destinationVerified; ServiceRunning=$serviceRunning; ServiceStopped=$serviceStopped; FailureCode=$failureCode }
}

function Wait-RecoveryServiceState([string]$ExpectedState,[int]$TimeoutSeconds=60) {
  $deadline=(Get-Date).AddSeconds($TimeoutSeconds)
  do {
    if((Get-Service -Name RustDesk -ErrorAction Stop).Status.ToString() -ceq $ExpectedState){ return }
    if((Get-Date) -ge $deadline){ throw 'ServiceStateTimeout' }
    Start-Sleep -Seconds 1
  } while($true)
}

$configDirectory=Join-Path $env:WINDIR 'ServiceProfiles\LocalService\AppData\Roaming\RustDesk\config'
$serviceAdapter=[pscustomobject]@{
  GetStatus={ (Get-Service -Name RustDesk -ErrorAction Stop).Status.ToString() }
  Start={
    Start-Service -Name RustDesk -ErrorAction Stop
    Wait-RecoveryServiceState -ExpectedState 'Running'
  }
  Stop={
    $service=Get-Service -Name RustDesk -ErrorAction Stop
    if($service.Status.ToString() -ne 'Stopped'){ Stop-Service -Name RustDesk -ErrorAction Stop }
    Wait-RecoveryServiceState -ExpectedState 'Stopped'
  }
}
$productionSnapshotProvenance={ param($Path) Assert-InstallerRollbackSnapshotProvenance -Path $Path }
$productionDirectoryAcl={ param($Path) Set-RecoveryConfigAcl -Path $Path }
$productionStageAcl={ param($StagePath,$SnapshotPath) Set-RecoveryStageAcl -StagePath $StagePath -SnapshotPath $SnapshotPath }
$productionAtomicPublish={ param($StagePath,$DestinationPath) Publish-RecoveryAtomically -StagePath $StagePath -DestinationPath $DestinationPath }
try {
  # This preflight is deliberately outside the transaction: an identity failure
  # has no ACL, file, or service mutation.
  Assert-RecoveryRustDeskLocalSystem
  $result=Invoke-RustDeskRollbackRecoveryTransaction -ConfigDirectory $configDirectory -ServiceAdapter $serviceAdapter -AssertSnapshotProvenance $productionSnapshotProvenance -SetDirectoryAcl $productionDirectoryAcl -SetStageAcl $productionStageAcl -AtomicPublish $productionAtomicPublish
} catch {
  $result=[pscustomobject]@{ SnapshotVerified=$false; DestinationVerified=$false; ServiceRunning=$false; ServiceStopped=$false; FailureCode=(Get-RecoveryFailureCode -ErrorRecord $_) }
}
$marker=if($result.ServiceRunning -and $null -eq $result.FailureCode){ 'PASS:Restored' }else{ 'FAIL:' + $result.FailureCode }
Write-RustDeskRecoveryMarker -Marker $marker -SnapshotVerified $result.SnapshotVerified -DestinationVerified $result.DestinationVerified -ServiceRunning $result.ServiceRunning -ServiceStopped $result.ServiceStopped
if($null -ne $result.FailureCode){ exit 1 }
