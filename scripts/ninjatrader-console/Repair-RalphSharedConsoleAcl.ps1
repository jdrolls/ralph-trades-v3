[CmdletBinding()]
param()

$ErrorActionPreference='Stop'

function Assert-RepairElevatedAdministrator {
  $identity=[System.Security.Principal.WindowsIdentity]::GetCurrent()
  $principal=[System.Security.Principal.WindowsPrincipal]::new($identity)
  if(-not $principal.IsInRole([System.Security.Principal.WindowsBuiltInRole]::Administrator)){ throw 'AdministrationRequired' }
}

function Assert-RepairRustDeskLocalSystem {
  $serviceConfiguration=@(& sc.exe qc RustDesk 2>&1)
  if($LASTEXITCODE -ne 0){ throw 'ServiceIdentityUnavailable' }
  $identityLine=@($serviceConfiguration | Where-Object { $_ -match '^\s*SERVICE_START_NAME\s*:' }) | Select-Object -First 1
  $identityMatch=if($null -eq $identityLine){ $null }else{ [regex]::Match([string]$identityLine,'^\s*SERVICE_START_NAME\s*:\s*(.+?)\s*$') }
  if($null -eq $identityMatch -or -not $identityMatch.Success -or $identityMatch.Groups[1].Value.Trim() -notin @('LocalSystem','NT AUTHORITY\SYSTEM')){ throw 'ServiceIdentityRejected' }
}

function Get-RepairServiceState {
  $service=Get-Service -Name RustDesk -ErrorAction Stop
  $serviceProcess=Get-CimInstance -ClassName Win32_Service -Filter "Name='RustDesk'" -ErrorAction Stop
  if($null -eq $serviceProcess){ throw 'ServiceStateUnavailable' }
  return [pscustomobject]@{ Status=$service.Status.ToString(); ProcessId=[uint32]$serviceProcess.ProcessId }
}

function Assert-RepairDirectory([string]$Path) {
  $item=Get-Item -LiteralPath $Path -Force -ErrorAction Stop
  if($item -isnot [System.IO.DirectoryInfo] -or (($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0)){ throw 'UnsafeDirectory' }
  return $item
}

function Get-RepairRegularFile([string]$Path) {
  $item=Get-Item -LiteralPath $Path -Force -ErrorAction Stop
  if($item -isnot [System.IO.FileInfo] -or (($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0)){ throw 'UnsafeChild' }
  return $item
}

function Get-RepairDirectChildren([string]$Directory) {
  $children=@(Get-ChildItem -LiteralPath $Directory -Force -ErrorAction Stop)
  foreach($child in $children){
    if($child -is [System.IO.DirectoryInfo] -or (($child.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0)){ throw 'UnsafeChild' }
    if($child -isnot [System.IO.FileInfo]){ throw 'UnsafeChild' }
  }
  return $children
}

function Test-RecognizedTransientArtifact([string]$Name) {
  return $Name -cmatch '^\.RustDesk2\.toml\.(?:stage|restore|recovery-stage)-[0-9a-f]{32}$'
}
function Get-RepairRollbackSnapshots([object[]]$Children) {
  return @($Children | Where-Object { $_.Name -cmatch '^\.RustDesk2\.toml\.rollback-[0-9a-f]{32}$' })
}

function New-RepairHardenedAcl([bool]$IsDirectory) {
  $acl=if($IsDirectory){ [System.Security.AccessControl.DirectorySecurity]::new() }else{ [System.Security.AccessControl.FileSecurity]::new() }
  $system=[System.Security.Principal.SecurityIdentifier]::new('S-1-5-18')
  $acl.SetOwner($system)
  $acl.SetAccessRuleProtection($true,$false)
  $inheritance=if($IsDirectory){ [System.Security.AccessControl.InheritanceFlags]'ContainerInherit, ObjectInherit' }else{ [System.Security.AccessControl.InheritanceFlags]::None }
  foreach($identity in @('S-1-5-18','S-1-5-32-544')){
    $sid=[System.Security.Principal.SecurityIdentifier]::new($identity)
    $acl.AddAccessRule([System.Security.AccessControl.FileSystemAccessRule]::new($sid,[System.Security.AccessControl.FileSystemRights]::FullControl,$inheritance,[System.Security.AccessControl.PropagationFlags]::None,[System.Security.AccessControl.AccessControlType]::Allow))
  }
  return $acl
}

function Set-RepairHardenedAcl([string]$Path,[bool]$IsDirectory) {
  Set-Acl -LiteralPath $Path -AclObject (New-RepairHardenedAcl -IsDirectory $IsDirectory) -ErrorAction Stop
}

function Assert-RepairExactAcl([string]$Path,[bool]$IsDirectory) {
  $acl=Get-Acl -LiteralPath $Path -ErrorAction Stop
  $system=[System.Security.Principal.SecurityIdentifier]::new('S-1-5-18')
  if($acl.GetOwner([System.Security.Principal.SecurityIdentifier]).Value -cne $system.Value -or -not $acl.AreAccessRulesProtected -or -not $acl.AreAccessRulesCanonical){ throw 'AclVerificationFailed' }
  $rules=@($acl.GetAccessRules($true,$true,[System.Security.Principal.SecurityIdentifier]))
  $expectedSids=@('S-1-5-18','S-1-5-32-544')
  if($rules.Count -ne $expectedSids.Count){ throw 'AclVerificationFailed' }
  $observed=@{}
  $inheritance=if($IsDirectory){ [System.Security.AccessControl.InheritanceFlags]'ContainerInherit, ObjectInherit' }else{ [System.Security.AccessControl.InheritanceFlags]::None }
  foreach($rule in $rules){
    if($rule.IsInherited -or $rule.AccessControlType -ne [System.Security.AccessControl.AccessControlType]::Allow -or $rule.FileSystemRights -ne [System.Security.AccessControl.FileSystemRights]::FullControl -or $rule.InheritanceFlags -ne $inheritance -or $rule.PropagationFlags -ne [System.Security.AccessControl.PropagationFlags]::None -or $rule.IdentityReference -isnot [System.Security.Principal.SecurityIdentifier]){ throw 'AclVerificationFailed' }
    $sid=$rule.IdentityReference.Value
    if($sid -eq 'S-1-5-19' -or $sid -notin $expectedSids -or $observed.ContainsKey($sid)){ throw 'AclVerificationFailed' }
    $observed[$sid]=$true
  }
  if($observed.Count -ne $expectedSids.Count){ throw 'AclVerificationFailed' }
}

function Test-RepairHardenedRollbackSnapshot([string]$Path) {
  try {
    $file=Get-RepairRegularFile -Path $Path
    Assert-RepairExactAcl -Path $file.FullName -IsDirectory $false
    return $true
  } catch { return $false }
}

$repairStage='Administration'
try {
  Assert-RepairElevatedAdministrator
  $repairStage='ServiceIdentity'
  Assert-RepairRustDeskLocalSystem
  $repairStage='ServiceStateBefore'
  $before=Get-RepairServiceState
  $configDirectory=Join-Path $env:WINDIR 'ServiceProfiles\LocalService\AppData\Roaming\RustDesk\config'
  $primaryConfig=Join-Path $configDirectory 'RustDesk.toml'
  $secondaryConfig=Join-Path $configDirectory 'RustDesk2.toml'
  $repairStage='TargetValidation'
  $null=Assert-RepairDirectory -Path $configDirectory
  $null=Get-RepairRegularFile -Path $primaryConfig
  $null=Get-RepairRegularFile -Path $secondaryConfig
  $children=Get-RepairDirectChildren -Directory $configDirectory
  # Recovery material is a pre-mutation provenance boundary.  Do not repair a
  # weak snapshot into apparent validity, and do not choose among multiples.
  $repairStage='RollbackSnapshotDiscovery'
  $rollbackSnapshots=Get-RepairRollbackSnapshots -Children $children
  if($rollbackSnapshots.Count -gt 1){ throw 'RollbackSnapshotAmbiguous' }
  $preservedRollbackPath=$null
  if($rollbackSnapshots.Count -eq 1){
    $repairStage='RollbackSnapshotProvenance'
    if(-not (Test-RepairHardenedRollbackSnapshot -Path $rollbackSnapshots[0].FullName)){ throw 'RollbackSnapshotProvenanceRejected' }
    $preservedRollbackPath=$rollbackSnapshots[0].FullName
  }
  $repairStage='DirectoryAcl'
  Set-RepairHardenedAcl -Path $configDirectory -IsDirectory $true
  $repairStage='FileAcl'
  foreach($child in $children){
    if($null -ne $preservedRollbackPath -and [string]::Equals($child.FullName,$preservedRollbackPath,[System.StringComparison]::OrdinalIgnoreCase)){ continue }
    $file=Get-RepairRegularFile -Path $child.FullName
    Set-RepairHardenedAcl -Path $file.FullName -IsDirectory $false
  }
  $repairStage='StaleCleanup'
  foreach($child in $children){
    if(Test-RecognizedTransientArtifact -Name $child.Name){
      $file=Get-RepairRegularFile -Path $child.FullName
      Remove-Item -LiteralPath $file.FullName -Force -ErrorAction Stop
    }
  }
  $repairStage='AclVerification'
  $null=Assert-RepairDirectory -Path $configDirectory
  $null=Get-RepairRegularFile -Path $primaryConfig
  $null=Get-RepairRegularFile -Path $secondaryConfig
  Assert-RepairExactAcl -Path $configDirectory -IsDirectory $true
  foreach($child in (Get-RepairDirectChildren -Directory $configDirectory)){
    Assert-RepairExactAcl -Path $child.FullName -IsDirectory $false
  }
  $repairStage='ServiceStateAfter'
  $after=Get-RepairServiceState
  if($after.Status -cne $before.Status -or $after.ProcessId -ne $before.ProcessId){ throw 'ServiceContinuityFailed' }
  [Console]::Out.WriteLine('SAFE_RUSTDESK_ACL_REPAIR PASS')
} catch {
  [Console]::Out.WriteLine(('SAFE_RUSTDESK_ACL_REPAIR FAIL:{0}' -f $repairStage))
  exit 1
}
