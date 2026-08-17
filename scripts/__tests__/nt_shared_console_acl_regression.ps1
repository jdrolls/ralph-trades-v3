[CmdletBinding()]
param(
  [string]$InstallerPath = (Join-Path (Split-Path -Parent $PSScriptRoot) 'ninjatrader-console\Install-RalphSharedConsole.ps1')
)

$ErrorActionPreference = 'Stop'

function Test-AclSupportException([System.Exception]$Exception) {
  $current=$Exception
  while($null -ne $current) {
    if($current -is [System.PlatformNotSupportedException] -or $current -is [System.NotSupportedException] -or $current -is [System.TypeLoadException] -or $current -is [System.DllNotFoundException]) { return $true }
    $current=$current.InnerException
  }
  return $false
}

function Skip-AclRegression([string]$Reason) {
  [Console]::Out.WriteLine("SKIP: $Reason")
  exit 0
}

try {
  foreach($typeName in @(
    'System.Security.AccessControl.DirectorySecurity',
    'System.Security.AccessControl.FileSecurity',
    'System.Security.AccessControl.FileSystemSecurity',
    'System.Security.AccessControl.RawAcl',
    'System.Security.AccessControl.RawSecurityDescriptor',
    'System.Security.AccessControl.CommonAce',
    'System.Security.Principal.SecurityIdentifier'
  )) {
    if($null -eq ($typeName -as [type])) { Skip-AclRegression "ACL type $typeName is unavailable" }
  }

  if(-not (Test-Path -LiteralPath $InstallerPath -PathType Leaf)) { throw "installer source is missing: $InstallerPath" }
  $source=[System.IO.File]::ReadAllText($InstallerPath)
  $start=$source.IndexOf('function New-RustDeskLocalServiceAcl')
  $end=$source.IndexOf('function Restore-RustDeskConfig')
  if($start -lt 0 -or $end -le $start) { throw 'could not locate the RustDesk ACL-building seam' }
  Invoke-Expression $source.Substring($start,$end-$start)

  $system=[System.Security.Principal.SecurityIdentifier]::new('S-1-5-18')
  $administrators=[System.Security.Principal.SecurityIdentifier]::new('S-1-5-32-544')
  $localService=[System.Security.Principal.SecurityIdentifier]::new('S-1-5-19')
  $rawAcl=[System.Security.AccessControl.RawAcl]::new(2,3)
  $allow=[System.Security.AccessControl.CommonAce]::new(
    [System.Security.AccessControl.AceFlags]::None,
    [System.Security.AccessControl.AceQualifier]::AccessAllowed,
    [int][System.Security.AccessControl.FileSystemRights]::FullControl,
    $system,$false,$null)
  $deny=[System.Security.AccessControl.CommonAce]::new(
    [System.Security.AccessControl.AceFlags]::None,
    [System.Security.AccessControl.AceQualifier]::AccessDenied,
    [int][System.Security.AccessControl.FileSystemRights]::FullControl,
    $administrators,$false,$null)
  $inheritedAllow=[System.Security.AccessControl.CommonAce]::new(
    [System.Security.AccessControl.AceFlags]::Inherited,
    [System.Security.AccessControl.AceQualifier]::AccessAllowed,
    [int][System.Security.AccessControl.FileSystemRights]::FullControl,
    $localService,$false,$null)
  # Deliberately non-canonical: an explicit allow ACE must not precede an explicit deny ACE.
  # The inherited ACE ensures the legacy call must attempt inherited-ACE removal.
  $rawAcl.InsertAce(0,$allow)
  $rawAcl.InsertAce(1,$deny)
  $rawAcl.InsertAce(2,$inheritedAllow)
  $descriptor=[System.Security.AccessControl.RawSecurityDescriptor]::new(
    [System.Security.AccessControl.ControlFlags]::DiscretionaryAclPresent,
    $system,$null,$null,$rawAcl)
  $binary=[byte[]]::new($descriptor.BinaryLength)
  $descriptor.GetBinaryForm($binary,0)
  $legacyAcl=[System.Security.AccessControl.DirectorySecurity]::new()
  $legacyAcl.SetSecurityDescriptorBinaryForm($binary)
  if($legacyAcl.AreAccessRulesCanonical) { throw 'test setup did not produce a non-canonical DACL' }
  if($legacyAcl.AreAccessRulesProtected) { throw 'test setup unexpectedly protected the DACL' }
  $legacyRules=@($legacyAcl.GetAccessRules($true,$true,[System.Security.Principal.SecurityIdentifier]))
  if(@($legacyRules | Where-Object { $_.IsInherited }).Count -lt 1) { throw 'test setup did not retain an inherited ACE' }

  $legacyThrew=$false
  try {
    $legacyAcl.SetAccessRuleProtection($true,$false)
  } catch {
    $exception=$_.Exception
    $inner=$exception.InnerException
    if($exception -is [System.InvalidOperationException] -or $inner -is [System.InvalidOperationException]) {
      $legacyThrew=$true
    } else {
      throw
    }
  }
  if(-not $legacyThrew) { throw 'legacy SetAccessRuleProtection unexpectedly accepted the non-canonical DACL' }

  $result=New-RustDeskLocalServiceAcl -ExistingAcl $legacyAcl -IsDirectory $true
  if(-not $result.AreAccessRulesProtected) { throw 'replacement ACL is not protected' }
  if(-not $result.AreAccessRulesCanonical) { throw 'replacement ACL is not canonical' }
  if($result.GetOwner([System.Security.Principal.SecurityIdentifier]).Value -cne $system.Value) { throw 'replacement ACL did not retain the existing owner' }
  $rules=@($result.GetAccessRules($true,$false,[System.Security.Principal.SecurityIdentifier]))
  if($rules.Count -ne 3) { throw "replacement ACL has $($rules.Count) ACEs; expected exactly three" }
  $expected=@('S-1-5-18','S-1-5-32-544','S-1-5-19')
  $actual=@($rules | ForEach-Object { $_.IdentityReference.Value } | Sort-Object)
  if(@(Compare-Object -ReferenceObject ($expected | Sort-Object) -DifferenceObject $actual).Count -ne 0) { throw 'replacement ACL identities do not match the required three principals' }
  foreach($rule in $rules) {
    if($rule.AccessControlType -ne [System.Security.AccessControl.AccessControlType]::Allow -or $rule.FileSystemRights -ne [System.Security.AccessControl.FileSystemRights]::FullControl -or $rule.InheritanceFlags -ne [System.Security.AccessControl.InheritanceFlags]'ContainerInherit, ObjectInherit' -or $rule.PropagationFlags -ne [System.Security.AccessControl.PropagationFlags]::None -or $rule.IsInherited) {
      throw 'replacement ACL contains a non-directory full-control allow rule'
    }
  }
  [Console]::Out.WriteLine('PASS: non-canonical legacy DACL rejected; clean RustDesk ACL is protected and canonical')
} catch {
  if(Test-AclSupportException $_.Exception) { Skip-AclRegression $_.Exception.GetType().Name }
  throw
}
