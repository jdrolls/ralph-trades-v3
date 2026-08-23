[CmdletBinding()]
param(
  [string]$InstallerPath = (Join-Path (Split-Path -Parent $PSScriptRoot) 'ninjatrader-console\Install-RalphSharedConsole.ps1')
)

$ErrorActionPreference='Stop'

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
    'System.Security.Principal.SecurityIdentifier'
  )) {
    if($null -eq ($typeName -as [type])) { Skip-AclRegression "ACL type $typeName is unavailable" }
  }
  if(-not (Test-Path -LiteralPath $InstallerPath -PathType Leaf)) { throw "installer source is missing: $InstallerPath" }
  $source=[System.IO.File]::ReadAllText($InstallerPath)
  $preservationStart=$source.IndexOf('function Get-RustDeskRollbackSnapshotPreservation')
  $preservationEnd=$source.IndexOf('function Get-NonReparseRegularFile')
  if($preservationStart -lt 0 -or $preservationEnd -le $preservationStart) { throw 'RollbackSnapshotPreservationPolicyMissing' }
  Invoke-Expression ($source.Substring($preservationStart,$preservationEnd-$preservationStart))
  $preservationCases=@(
    [PSCustomObject]@{ Name='PreexistingPreReplacementFailure'; Existed=$true; ReplacementAttempted=$false; RollbackRestored=$false; EnrollmentSucceeded=$false; Expected=$true },
    [PSCustomObject]@{ Name='NewSnapshotPreReplacementFailure'; Existed=$false; ReplacementAttempted=$false; RollbackRestored=$false; EnrollmentSucceeded=$false; Expected=$false },
    [PSCustomObject]@{ Name='FullSuccessfulEnrollment'; Existed=$true; ReplacementAttempted=$true; RollbackRestored=$false; EnrollmentSucceeded=$true; Expected=$false },
    [PSCustomObject]@{ Name='ReplacementFailureRollbackUnavailable'; Existed=$true; ReplacementAttempted=$true; RollbackRestored=$false; EnrollmentSucceeded=$false; Expected=$true }
  )
  foreach($case in $preservationCases) {
    $actual=Get-RustDeskRollbackSnapshotPreservation -RollbackSnapshotExistedBeforeInvocation $case.Existed -ReplacementAttempted $case.ReplacementAttempted -RollbackRestored $case.RollbackRestored -EnrollmentSucceeded $case.EnrollmentSucceeded
    if($actual -ne $case.Expected) { throw "RollbackSnapshotPreservationPolicyFailed:$($case.Name)" }
  }
  # Snapshot discovery is a pre-mutation boundary: a retry may reuse exactly
  # one already-hardened anchor, never harden an existing weak file into proof.
  $snapshotDiscovery=$source.IndexOf("`$failureStage='RollbackSnapshotDiscovery'")
  $directoryAcl=$source.IndexOf("`$failureStage='ConfigDirectoryAcl'")
  if($snapshotDiscovery -lt 0 -or $directoryAcl -le $snapshotDiscovery -or $source -notmatch 'Get-RustDeskRollbackSnapshots -Directory \$localServiceConfigDirectory' -or $source -notmatch 'Test-RustDeskHardenedFileAcl -Path \$rollbackPath' -or $source -notmatch 'Set-RustDeskConfigChildrenAcl -Directory \$localServiceConfigDirectory -PreservedRollbackPath \$rollbackPath'){ throw 'RollbackSnapshotProvenanceOrderingInvalid' }
  if($source -notmatch 'if\(\$rollbackSnapshots\.Count -gt 1\)' -or $source -notmatch 'if\(\$null -eq \$rollbackPath -and \(Test-Path'){ throw 'RollbackSnapshotRetrySemanticsMissing' }
  if($source -notmatch 'WindowsIdentity\]::GetCurrent\(\)\.User\.Value' -or $source.IndexOf('$currentIdentity=') -gt $source.IndexOf('& $RustDeskExe --config $ServerConfig')){ throw 'InstallerIdentityPreflightMissing' }
  if($source -notmatch "Start-ScheduledTask -TaskName 'RalphSharedConsoleLeaseMonitor'" -or $source -notmatch '\$monitorTask\.State\.ToString\(\) -eq ''Running'''){ throw 'CurrentSessionMonitorStartMissing' }
  $pythonResolution=$source.IndexOf('function Resolve-ValidatedPythonApplication')
  $pythonSelection=$source.IndexOf('$PythonExe=Resolve-ValidatedPythonApplication -ExpectedOperatorSid $ConsoleOperatorIdentity.Sid')
  $taskAction=$source.IndexOf('$action=New-ScheduledTaskAction -Execute $PythonExe -Argument $expectedArguments')
  $taskRegistration=$source.IndexOf("Register-ScheduledTask -TaskName 'RalphSharedConsoleLeaseMonitor'")
  if($pythonResolution -lt 0 -or $pythonSelection -lt $pythonResolution -or $taskAction -le $pythonSelection -or $taskRegistration -le $taskAction -or $source -notmatch 'Get-Command python\.exe -CommandType Application -All -ErrorAction Stop' -or $source -notmatch 'foreach\(\$application in \$applications\)' -or $source -notmatch 'Get-NonReparseRegularFile -Path \$absolutePath -Description ''resolved python\.exe application''' -or $source -match '\$applications\.Count -ne 1' -or $source -match "New-ScheduledTaskAction -Execute 'python\.exe'" -or $source -notmatch '\$execNodes\[0\]\.SelectSingleNode\(''task:Command'',\$taskNamespaces\)\.InnerText -ne \$PythonExe'){ throw 'ScheduledTaskPythonPinningContractInvalid' }
  $fileValidatorStart=$source.IndexOf('function Get-NonReparseRegularFile')
  $fileValidatorEnd=$source.IndexOf('function Get-RequiredFileHash')
  $pythonResolverEnd=$source.IndexOf('if([string]::IsNullOrWhiteSpace($ServerConfig))',$pythonResolution)
  if($fileValidatorStart -lt 0 -or $fileValidatorEnd -le $fileValidatorStart -or $pythonResolverEnd -le $pythonResolution){ throw 'PythonResolverRegressionSeamMissing' }
  Invoke-Expression ($source.Substring($fileValidatorStart,$fileValidatorEnd-$fileValidatorStart))
  Invoke-Expression ($source.Substring($pythonResolution,$pythonResolverEnd-$pythonResolution))
  $pythonResolverFixture=Join-Path ([System.IO.Path]::GetTempPath()) ('ralph-python-resolver-' + [guid]::NewGuid().ToString('N'))
  try {
    [System.IO.Directory]::CreateDirectory($pythonResolverFixture) | Out-Null
    $realPythonPath=Join-Path $pythonResolverFixture 'python-real.exe'
    $secondPythonPath=Join-Path $pythonResolverFixture 'python-second.exe'
    $aliasPythonPath=Join-Path $pythonResolverFixture 'python-windowsapps-alias.exe'
    [System.IO.File]::WriteAllBytes($realPythonPath,[byte[]]@(1))
    [System.IO.File]::WriteAllBytes($secondPythonPath,[byte[]]@(2))
    [System.IO.File]::WriteAllBytes($aliasPythonPath,[byte[]]@())
    $realPython=Get-Command -Name $realPythonPath -CommandType Application -ErrorAction Stop
    $secondPython=Get-Command -Name $secondPythonPath -CommandType Application -ErrorAction Stop
    $aliasPython=Get-Command -Name $aliasPythonPath -CommandType Application -ErrorAction Stop
    $currentSid=[System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    $selectedPython=Resolve-ValidatedPythonApplication -ExpectedOperatorSid $currentSid -ApplicationCandidates @($realPython,$aliasPython)
    if($selectedPython -cne $realPythonPath){ throw 'PythonResolverDidNotSelectOnlySafeCandidate' }
    $ambiguousRejected=$false
    try { $null=Resolve-ValidatedPythonApplication -ExpectedOperatorSid $currentSid -ApplicationCandidates @($realPython,$secondPython) } catch {
      if($_.Exception.Message -cne 'python.exe application resolution is ambiguous after safe candidate validation'){ throw 'PythonResolverAmbiguousFailureWasNotSanitized' }
      $ambiguousRejected=$true
    }
    if(-not $ambiguousRejected){ throw 'PythonResolverAcceptedMultipleSafeCandidates' }
    $unavailableRejected=$false
    try { $null=Resolve-ValidatedPythonApplication -ExpectedOperatorSid $currentSid -ApplicationCandidates @($aliasPython) } catch {
      if($_.Exception.Message -cne 'python.exe application is unavailable after safe candidate validation'){ throw 'PythonResolverUnavailableFailureWasNotSanitized' }
      $unavailableRejected=$true
    }
    if(-not $unavailableRejected){ throw 'PythonResolverAcceptedOnlyZeroLengthAlias' }
  } finally {
    if(Test-Path -LiteralPath $pythonResolverFixture){ Remove-Item -LiteralPath $pythonResolverFixture -Recurse -Force -ErrorAction SilentlyContinue }
  }
  $directoryStart=$source.IndexOf('function Assert-NonReparseDirectory')
  $directoryEnd=$source.IndexOf('function Get-RustDeskConfigEndpoint')
  $start=$source.IndexOf('function New-RustDeskHardenedAcl')
  $end=$source.IndexOf('function Get-RustDeskPublishRegularFile')
  if($directoryStart -lt 0 -or $directoryEnd -le $directoryStart -or $start -lt 0 -or $end -le $start) { throw 'could not locate the hardened RustDesk ACL seam' }
  $directorySource=$source.Substring($directoryStart,$directoryEnd-$directoryStart)
  $aclSource=$source.Substring($start,$end-$start)
  if($aclSource -match 'S-1-5-19|ExistingAcl|GetOwner\(') { throw 'installer ACL seam preserves an untrusted principal or owner' }
  if($aclSource -notmatch 'Get-ChildItem -LiteralPath \$Directory -Force -ErrorAction Stop' -or $aclSource -notmatch '\[System\.IO\.FileAttributes\]::ReparsePoint' -or $aclSource -notmatch 'Set-RustDeskHardenedAcl -Path \$file\.FullName -IsDirectory \$false') { throw 'installer does not enumerate and harden every safe direct configuration child' }
  Invoke-Expression $directorySource
  Invoke-Expression $aclSource
  $sharedConsoleStart=$source.IndexOf('function Test-RustDeskHardenedFileAcl')
  $sharedConsoleEnd=$source.IndexOf('function Restore-RustDeskConfig')
  if($sharedConsoleStart -lt 0 -or $sharedConsoleEnd -le $sharedConsoleStart) { throw 'could not locate the hardened shared-console ACL seam' }
  Invoke-Expression ($source.Substring($sharedConsoleStart,$sharedConsoleEnd-$sharedConsoleStart))

  $system=[System.Security.Principal.SecurityIdentifier]::new('S-1-5-18')
  $administrators=[System.Security.Principal.SecurityIdentifier]::new('S-1-5-32-544')
  $localService=[System.Security.Principal.SecurityIdentifier]::new('S-1-5-19')
  foreach($isDirectory in @($true,$false)) {
    $result=New-RustDeskHardenedAcl -IsDirectory $isDirectory
    if(-not $result.AreAccessRulesProtected) { throw 'replacement ACL is not protected' }
    if(-not $result.AreAccessRulesCanonical) { throw 'replacement ACL is not canonical' }
    if($result.GetOwner([System.Security.Principal.SecurityIdentifier]).Value -cne $system.Value) { throw 'replacement ACL is not owned by SYSTEM' }
    $rules=@($result.GetAccessRules($true,$true,[System.Security.Principal.SecurityIdentifier]))
    if($rules.Count -ne 2) { throw "replacement ACL has $($rules.Count) ACEs; expected exactly two" }
    $expected=@('S-1-5-18','S-1-5-32-544')
    $actual=@($rules | ForEach-Object { $_.IdentityReference.Value } | Sort-Object)
    if(@(Compare-Object -ReferenceObject ($expected | Sort-Object) -DifferenceObject $actual).Count -ne 0) { throw 'replacement ACL identities do not match SYSTEM and Administrators' }
    foreach($rule in $rules) {
      $expectedInheritance=if($isDirectory){ [System.Security.AccessControl.InheritanceFlags]'ContainerInherit, ObjectInherit' }else{ [System.Security.AccessControl.InheritanceFlags]::None }
      if($rule.IdentityReference.Value -eq $localService.Value -or $rule.IsInherited -or $rule.AccessControlType -ne [System.Security.AccessControl.AccessControlType]::Allow -or $rule.FileSystemRights -ne [System.Security.AccessControl.FileSystemRights]::FullControl -or $rule.InheritanceFlags -ne $expectedInheritance -or $rule.PropagationFlags -ne [System.Security.AccessControl.PropagationFlags]::None) { throw 'replacement ACL contains an unexpected rule' }
    }
  }
  $fixtureDirectory=Join-Path ([System.IO.Path]::GetTempPath()) ('ralph-rustdesk-acl-' + [guid]::NewGuid().ToString('N'))
  try {
    [System.IO.Directory]::CreateDirectory($fixtureDirectory) | Out-Null
    foreach($name in @('RustDesk.toml','RustDesk2.toml','.RustDesk2.toml.stage-0123456789abcdef0123456789abcdef','.RustDesk2.toml.rollback-0123456789abcdef0123456789abcdef','other.toml')){
      [System.IO.File]::WriteAllBytes((Join-Path $fixtureDirectory $name),[byte[]]@(0))
    }
    [System.IO.Directory]::CreateDirectory((Join-Path $fixtureDirectory 'unsafe-child')) | Out-Null
    $unsafeChildRejected=$false
    try { $null=Get-RustDeskConfigDirectChildren -Directory $fixtureDirectory } catch { $unsafeChildRejected=$true }
    if(-not $unsafeChildRejected) { throw 'direct directory child was not rejected' }
    Remove-Item -LiteralPath (Join-Path $fixtureDirectory 'unsafe-child') -Force -ErrorAction Stop
    Set-RustDeskConfigChildrenAcl -Directory $fixtureDirectory
    foreach($name in @('RustDesk.toml','RustDesk2.toml','.RustDesk2.toml.stage-0123456789abcdef0123456789abcdef','.RustDesk2.toml.rollback-0123456789abcdef0123456789abcdef','other.toml')){
      $acl=Get-Acl -LiteralPath (Join-Path $fixtureDirectory $name) -ErrorAction Stop
      $rules=@($acl.GetAccessRules($true,$true,[System.Security.Principal.SecurityIdentifier]))
      if($acl.GetOwner([System.Security.Principal.SecurityIdentifier]).Value -cne $system.Value -or -not $acl.AreAccessRulesProtected -or $rules.Count -ne 2 -or @($rules | Where-Object { $_.IdentityReference.Value -eq $localService.Value }).Count -ne 0) { throw "direct child ACL was not hardened: $name" }
    }
  } finally {
    if(Test-Path -LiteralPath $fixtureDirectory){ Remove-Item -LiteralPath $fixtureDirectory -Recurse -Force -ErrorAction SilentlyContinue }
  }
  # The ProgramData lease/evidence root is consumed by the elevated monitor.
  # These fixtures prove that it is normalized without losing regular runtime
  # data, while junctions are rejected before their targets are touched.
  function Assert-SharedConsoleDirectoryAcl([string]$Path,[string]$Description) {
    if(-not (Test-RalphSharedConsoleHardenedDirectoryAcl -Path $Path -Description $Description)) { throw "SharedConsoleDirectoryAclInvalid:$Description" }
  }
  function New-TestJunction([string]$Path,[string]$Target) {
    $output=@(& cmd.exe /d /c "mklink /J `"$Path`" `"$Target`"" 2>&1)
    if($LASTEXITCODE -ne 0) { throw 'JunctionFixtureCreateFailed' }
  }
  $sharedFixture=Join-Path ([System.IO.Path]::GetTempPath()) ('ralph-shared-console-acl-' + [guid]::NewGuid().ToString('N'))
  try {
    [System.IO.Directory]::CreateDirectory($sharedFixture) | Out-Null
    $sharedRoot=Join-Path $sharedFixture 'RalphSharedConsole'
    Initialize-RalphSharedConsoleDirectory -Path $sharedRoot -Description 'shared console fresh root' -AllowedDirectoryName 'recordings'
    $sharedRecordings=Join-Path $sharedRoot 'recordings'
    Initialize-RalphSharedConsoleDirectory -Path $sharedRecordings -Description 'shared console fresh recordings'
    Assert-SharedConsoleDirectoryAcl -Path $sharedRoot -Description 'shared console fresh root'
    Assert-SharedConsoleDirectoryAcl -Path $sharedRecordings -Description 'shared console fresh recordings'

    $leaseFile=Join-Path $sharedRoot 'ui-lease.json'; $captureFile=Join-Path $sharedRecordings 'existing.capture'
    [System.IO.File]::WriteAllText($leaseFile,'lease-data'); [System.IO.File]::WriteAllText($captureFile,'recording-data')
    $weakAcl=[System.Security.AccessControl.DirectorySecurity]::new()
    $currentSid=[System.Security.Principal.WindowsIdentity]::GetCurrent().User
    $weakAcl.SetOwner($currentSid); $weakAcl.SetAccessRuleProtection($true,$false)
    $weakAcl.AddAccessRule([System.Security.AccessControl.FileSystemAccessRule]::new($currentSid,[System.Security.AccessControl.FileSystemRights]::FullControl,[System.Security.AccessControl.InheritanceFlags]'ContainerInherit, ObjectInherit',[System.Security.AccessControl.PropagationFlags]::None,[System.Security.AccessControl.AccessControlType]::Allow))
    Set-Acl -LiteralPath $sharedRoot -AclObject $weakAcl -ErrorAction Stop
    Initialize-RalphSharedConsoleDirectory -Path $sharedRoot -Description 'shared console normalized root' -AllowedDirectoryName 'recordings'
    Initialize-RalphSharedConsoleDirectory -Path $sharedRecordings -Description 'shared console normalized recordings'
    Assert-SharedConsoleDirectoryAcl -Path $sharedRoot -Description 'shared console normalized root'
    Assert-SharedConsoleDirectoryAcl -Path $sharedRecordings -Description 'shared console normalized recordings'
    if([System.IO.File]::ReadAllText($leaseFile) -cne 'lease-data' -or [System.IO.File]::ReadAllText($captureFile) -cne 'recording-data'){ throw 'SharedConsoleExistingDataWasNotPreserved' }
    if(-not (Test-RustDeskHardenedFileAcl -Path $leaseFile) -or -not (Test-RustDeskHardenedFileAcl -Path $captureFile)){ throw 'SharedConsoleExistingFileAclWasNotNormalized' }

    $rootTarget=Join-Path $sharedFixture 'root-target'; [System.IO.Directory]::CreateDirectory($rootTarget) | Out-Null
    $rootTargetMarker=Join-Path $rootTarget 'marker'; [System.IO.File]::WriteAllText($rootTargetMarker,'unchanged')
    $rootTargetSddl=(Get-Acl -LiteralPath $rootTarget).Sddl; $rootJunction=Join-Path $sharedFixture 'root-junction'; New-TestJunction -Path $rootJunction -Target $rootTarget
    $rootRejected=$false
    try { Initialize-RalphSharedConsoleDirectory -Path $rootJunction -Description 'shared console junction root' -AllowedDirectoryName 'recordings' } catch { $rootRejected=$true }
    if(-not $rootRejected){ throw 'SharedConsoleRootJunctionWasAccepted' }
    if((Get-Acl -LiteralPath $rootTarget).Sddl -cne $rootTargetSddl -or [System.IO.File]::ReadAllText($rootTargetMarker) -cne 'unchanged'){ throw 'SharedConsoleRootJunctionTargetMutated' }

    $recordingRoot=Join-Path $sharedFixture 'recording-root'; [System.IO.Directory]::CreateDirectory($recordingRoot) | Out-Null
    $recordingTarget=Join-Path $sharedFixture 'recording-target'; [System.IO.Directory]::CreateDirectory($recordingTarget) | Out-Null
    $recordingTargetMarker=Join-Path $recordingTarget 'marker'; [System.IO.File]::WriteAllText($recordingTargetMarker,'unchanged')
    $recordingTargetSddl=(Get-Acl -LiteralPath $recordingTarget).Sddl; New-TestJunction -Path (Join-Path $recordingRoot 'recordings') -Target $recordingTarget
    $recordingRejected=$false
    try { Initialize-RalphSharedConsoleDirectory -Path $recordingRoot -Description 'shared console recording junction root' -AllowedDirectoryName 'recordings' } catch { $recordingRejected=$true }
    if(-not $recordingRejected){ throw 'SharedConsoleRecordingsJunctionWasAccepted' }
    if((Get-Acl -LiteralPath $recordingTarget).Sddl -cne $recordingTargetSddl -or [System.IO.File]::ReadAllText($recordingTargetMarker) -cne 'unchanged'){ throw 'SharedConsoleRecordingsJunctionTargetMutated' }

    $rootSetup=$source.IndexOf("Initialize-RalphSharedConsoleDirectory -Path `$Root -Description 'RalphSharedConsole root'")
    $recordingsSetup=$source.IndexOf("Initialize-RalphSharedConsoleDirectory -Path `$recordingsRoot -Description 'RalphSharedConsole recordings directory'")
    $taskRegistration=$source.IndexOf("Register-ScheduledTask -TaskName 'RalphSharedConsoleLeaseMonitor'")
    if($rootSetup -lt 0 -or $recordingsSetup -le $rootSetup -or $taskRegistration -le $recordingsSetup -or $source -match 'icacls\s+\$Root'){ throw 'SharedConsoleRootRecordingsOrderingOrLegacyAclInvalid' }
  } finally {
    if(Test-Path -LiteralPath $sharedFixture){ Remove-Item -LiteralPath $sharedFixture -Recurse -Force -ErrorAction SilentlyContinue }
  }
  [Console]::Out.WriteLine('PASS: hardened RustDesk and shared-console ACLs are SYSTEM-owned, protected, canonical, and two-principal')
} catch {
  if(Test-AclSupportException $_.Exception) { Skip-AclRegression $_.Exception.GetType().Name }
  throw
}
