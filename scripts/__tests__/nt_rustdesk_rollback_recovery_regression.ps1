[CmdletBinding()]
param(
  [string]$RecoveryPath = (Join-Path (Split-Path -Parent $PSScriptRoot) 'ninjatrader-console\Invoke-RustDeskRollbackRecovery.ps1'),
  [string]$InstallerPath = (Join-Path (Split-Path -Parent $PSScriptRoot) 'ninjatrader-console\Install-RalphSharedConsole.ps1')
)

$ErrorActionPreference='Stop'
$fixtureRoot=$null
try {
  $recoverySource=[System.IO.File]::ReadAllText($RecoveryPath)
  $helperStart=$recoverySource.IndexOf('class RustDeskRecoverySentinelException')
  $helperEnd=$recoverySource.IndexOf('$configDirectory=Join-Path $env:WINDIR')
  if($helperStart -lt 0 -or $helperEnd -le $helperStart){ throw 'RecoveryHelperSeamMissing' }
  Invoke-Expression $recoverySource.Substring($helperStart,$helperEnd-$helperStart)
  if($recoverySource -match '\[System\.IO\.File\]::Replace\('){ throw 'RecoveryUsesFileReplace' }
  if($recoverySource -match 'Remove-Item -LiteralPath \$destinationPath|Move-Item -LiteralPath \$stagePath -Destination \$destinationPath'){ throw 'RecoveryHasPublicationGap' }
  if($recoverySource -notmatch 'MoveFileEx' -or $recoverySource -notmatch 'MOVEFILE_REPLACE_EXISTING' -or $recoverySource -notmatch 'MOVEFILE_WRITE_THROUGH'){ throw 'RecoveryDoesNotUseWriteThroughAtomicPublish' }
  if($recoverySource -match 'Write-(Host|Output|Error)|\.Message'){ throw 'RecoveryCanExposeRawContent' }
  if($recoverySource -match 'ServerConfig|password|clipboard|session-transfer|reboot|logoff|trading'){ throw 'RecoveryContainsForbiddenInputOrOperation' }
  if($recoverySource -match 'ancestor protection|redirected ancestor'){ throw 'RecoveryOverclaimsAncestorReparseProtection' }
  # Standalone recovery rejects a non-LocalSystem service identity before the
  # transaction seam is reachable; this fixture makes no ACL/file/service call.
  $wrongIdentityRejected=$false
  try { Assert-RecoveryRustDeskLocalSystem -QueryServiceConfiguration { 'SERVICE_START_NAME : LocalService' } } catch [RustDeskRecoverySentinelException] { $wrongIdentityRejected=($_.Exception.FailureCode -ceq 'ServiceIdentityRejected') }
  if(-not $wrongIdentityRejected){ throw 'StandaloneWrongServiceIdentityWasAccepted' }
  Assert-RecoveryRustDeskLocalSystem -QueryServiceConfiguration { 'SERVICE_START_NAME : NT AUTHORITY\SYSTEM' }
  foreach($failureCode in @('ServiceIdentityRejected','SnapshotProvenanceRejected','SnapshotUnavailable','UnsafeObject','ACLUnavailable','AtomicPublishUnavailable','RestoreVerificationFailed','ServiceStartUnavailable','ServiceNotStopped','InternalFailure')){
    if($recoverySource -notmatch [regex]::Escape($failureCode)){ throw 'RecoveryFailureWhitelistIncomplete' }
  }
  if($recoverySource -notmatch '\$maximumExceptions=16' -or $recoverySource -notmatch '\[object\]::ReferenceEquals\(\$seenException,\$current\)' -or $recoverySource -notmatch '\$current\.ErrorRecord' -or $recoverySource -notmatch '\$current\.InnerException'){ throw 'RecoveryFailureUnwrapSafetyMissing' }
  $directoryAssertionIndex=$recoverySource.IndexOf('$null=Assert-RecoveryDirectory -Path $ConfigDirectory')
  $destinationValidationIndex=$recoverySource.IndexOf('$destination=Get-RecoveryRegularFile -Path $destinationPath')
  $snapshotLookupIndex=$recoverySource.IndexOf('$snapshot=Get-InstallerRollbackSnapshot -ConfigDirectory $ConfigDirectory')
  $provenanceIndex=$recoverySource.IndexOf('$snapshot=& $AssertSnapshotProvenance $snapshot.FullName')
  $snapshotHashIndex=$recoverySource.IndexOf('$snapshotHash=Get-RecoveryHash -Path $snapshot.FullName')
  if($directoryAssertionIndex -lt 0 -or $destinationValidationIndex -le $directoryAssertionIndex -or $snapshotLookupIndex -le $destinationValidationIndex -or $provenanceIndex -le $snapshotLookupIndex -or $snapshotHashIndex -le $provenanceIndex){ throw 'RecoveryDestinationValidationOrderingInvalid' }

  # This uses the RuntimeException constructor available in Windows PowerShell
  # 5.1 and verifies that a sentinel retained as InnerException is classified.
  $runtimeWrappedSentinel=[RustDeskRecoverySentinelException]::new('UnsafeObject')
  $runtimeWrapped=[System.Management.Automation.RuntimeException]::new('fixture-runtime-wrapper',$runtimeWrappedSentinel)
  $runtimeWrappedRecord=[System.Management.Automation.ErrorRecord]::new($runtimeWrapped,'FixtureRuntimeWrapper',[System.Management.Automation.ErrorCategory]::NotSpecified,$null)
  if((Get-RecoveryFailureCode -ErrorRecord $runtimeWrappedRecord) -cne 'UnsafeObject'){ throw 'RuntimeWrappedSentinelWasNotClassified' }

  # Provenance must reject the historical three-principal ACL even when its
  # owner is SYSTEM, and accept only the exact hardened two-principal contract.
  $systemSid=[System.Security.Principal.SecurityIdentifier]::new('S-1-5-18')
  $administratorsSid=[System.Security.Principal.SecurityIdentifier]::new('S-1-5-32-544')
  $localServiceSid=[System.Security.Principal.SecurityIdentifier]::new('S-1-5-19')
  function New-FixtureSnapshotAcl([bool]$IncludeLocalService) {
    $acl=[System.Security.AccessControl.FileSecurity]::new()
    $acl.SetOwner($systemSid)
    $acl.SetAccessRuleProtection($true,$false)
    foreach($sid in @($systemSid,$administratorsSid)) {
      $acl.AddAccessRule([System.Security.AccessControl.FileSystemAccessRule]::new($sid,[System.Security.AccessControl.FileSystemRights]::FullControl,[System.Security.AccessControl.InheritanceFlags]::None,[System.Security.AccessControl.PropagationFlags]::None,[System.Security.AccessControl.AccessControlType]::Allow))
    }
    if($IncludeLocalService) {
      $acl.AddAccessRule([System.Security.AccessControl.FileSystemAccessRule]::new($localServiceSid,[System.Security.AccessControl.FileSystemRights]::FullControl,[System.Security.AccessControl.InheritanceFlags]::None,[System.Security.AccessControl.PropagationFlags]::None,[System.Security.AccessControl.AccessControlType]::Allow))
    }
    return $acl
  }
  Test-InstallerRollbackSnapshotAcl -Acl (New-FixtureSnapshotAcl -IncludeLocalService $false)
  $legacySnapshotRejected=$false
  try { Test-InstallerRollbackSnapshotAcl -Acl (New-FixtureSnapshotAcl -IncludeLocalService $true) } catch [RustDeskRecoverySentinelException] { $legacySnapshotRejected=($_.Exception.FailureCode -ceq 'SnapshotProvenanceRejected') }
  if(-not $legacySnapshotRejected){ throw 'LegacyThreePrincipalSnapshotWasAccepted' }

  $fixtureRoot=Join-Path ([System.IO.Path]::GetTempPath()) ('rustdesk-recovery-fixture-' + [guid]::NewGuid().ToString('N'))
  New-Item -ItemType Directory -Path $fixtureRoot -ErrorAction Stop | Out-Null
  $destination=Join-Path $fixtureRoot 'RustDesk2.toml'
  $snapshot=Join-Path $fixtureRoot ('.RustDesk2.toml.rollback-' + [guid]::NewGuid().ToString('N'))
  # Snapshot A is the pre-replacement installer rollback; destination B is the
  # attempted replacement. Recovery must publish A over B, not anchor to B.
  [System.IO.File]::WriteAllText($snapshot,'fixture-rollback-A')
  [System.IO.File]::WriteAllText($destination,'fixture-attempted-replacement-B')
  $staleStage=Join-Path $fixtureRoot ('.RustDesk2.toml.recovery-stage-' + [guid]::NewGuid().ToString('N'))
  [System.IO.File]::WriteAllText($staleStage,'stale')

  if($env:OS -eq 'Windows_NT'){
    # Standalone recovery must close the whole direct-file boundary, not only
    # the restored destination. This includes the legacy sibling and artifacts
    # that are not part of the successful recovery publication.
    $legacySibling=Join-Path $fixtureRoot 'RustDesk.toml'
    $unrelatedConfig=Join-Path $fixtureRoot 'unrelated-direct-config.toml'
    [System.IO.File]::WriteAllText($legacySibling,'legacy-sibling')
    [System.IO.File]::WriteAllText($unrelatedConfig,'unrelated')

    function Assert-FixtureRecoveryHardenedAcl([string]$Path,[bool]$IsDirectory) {
      $acl=Get-Acl -LiteralPath $Path -ErrorAction Stop
      $system=[System.Security.Principal.SecurityIdentifier]::new('S-1-5-18')
      if($acl.GetOwner([System.Security.Principal.SecurityIdentifier]).Value -cne $system.Value){ throw 'RecoveryBoundaryAclIsNotOwnedBySystem' }
      if(-not $acl.AreAccessRulesProtected -or -not $acl.AreAccessRulesCanonical){ throw 'RecoveryBoundaryAclIsNotProtectedCanonical' }
      $rules=@($acl.GetAccessRules($true,$true,[System.Security.Principal.SecurityIdentifier]))
      if($rules.Count -ne 2){ throw 'RecoveryBoundaryAclDoesNotHaveExactlyTwoAces' }
      $observed=@{}
      $expectedInheritance=if($IsDirectory){ [System.Security.AccessControl.InheritanceFlags]'ContainerInherit, ObjectInherit' }else{ [System.Security.AccessControl.InheritanceFlags]::None }
      foreach($rule in $rules){
        if($rule.IsInherited -or $rule.AccessControlType -ne [System.Security.AccessControl.AccessControlType]::Allow -or $rule.FileSystemRights -ne [System.Security.AccessControl.FileSystemRights]::FullControl -or $rule.InheritanceFlags -ne $expectedInheritance -or $rule.PropagationFlags -ne [System.Security.AccessControl.PropagationFlags]::None -or $rule.IdentityReference -isnot [System.Security.Principal.SecurityIdentifier]){ throw 'RecoveryBoundaryAclRuleIsUnexpected' }
        $observed[$rule.IdentityReference.Value]=$true
      }
      if($observed.Count -ne 2 -or -not $observed.ContainsKey('S-1-5-18') -or -not $observed.ContainsKey('S-1-5-32-544')){ throw 'RecoveryBoundaryAclPrincipalsAreUnexpected' }
    }

    Set-RecoveryConfigAcl -Path $fixtureRoot
    Assert-FixtureRecoveryHardenedAcl -Path $fixtureRoot -IsDirectory $true
    foreach($path in @($legacySibling,$destination,$snapshot,$staleStage,$unrelatedConfig)){ Assert-FixtureRecoveryHardenedAcl -Path $path -IsDirectory $false }

    $unsafeDirectory=Join-Path $fixtureRoot 'unsafe-direct-directory'
    New-Item -ItemType Directory -Path $unsafeDirectory -ErrorAction Stop | Out-Null
    $unsafeDirectoryRejected=$false
    try { $null=Get-RecoveryDirectChildren -Directory $fixtureRoot } catch [RustDeskRecoverySentinelException] { $unsafeDirectoryRejected=($_.Exception.FailureCode -ceq 'UnsafeObject') }
    Remove-Item -LiteralPath $unsafeDirectory -Force -ErrorAction Stop
    if(-not $unsafeDirectoryRejected){ throw 'RecoveryDirectDirectoryWasAccepted' }

    $reparseTarget=Join-Path ([System.IO.Path]::GetTempPath()) ('rustdesk-recovery-reparse-target-' + [guid]::NewGuid().ToString('N'))
    $unsafeReparse=Join-Path $fixtureRoot 'unsafe-direct-reparse'
    try {
      [System.IO.File]::WriteAllText($reparseTarget,'reparse-target')
      New-Item -ItemType SymbolicLink -Path $unsafeReparse -Target $reparseTarget -ErrorAction Stop | Out-Null
      $unsafeReparseRejected=$false
      try { $null=Get-RecoveryDirectChildren -Directory $fixtureRoot } catch [RustDeskRecoverySentinelException] { $unsafeReparseRejected=($_.Exception.FailureCode -ceq 'UnsafeObject') }
      if(-not $unsafeReparseRejected){ throw 'RecoveryDirectReparseWasAccepted' }
    } finally {
      if(Test-Path -LiteralPath $unsafeReparse){ Remove-Item -LiteralPath $unsafeReparse -Force -ErrorAction SilentlyContinue }
      if(Test-Path -LiteralPath $reparseTarget){ Remove-Item -LiteralPath $reparseTarget -Force -ErrorAction SilentlyContinue }
    }
  } else {
    [Console]::Out.WriteLine('SKIP: recovery ACL boundary fixture requires Windows_NT')
  }

  $script:state='Stopped'; $script:provenanceCalls=0; $script:aclCalls=0; $script:stageAclCalls=0; $script:atomicCalls=0; $script:startCalls=0; $script:stopCalls=0; $script:startMode='normal'; $script:startSawSnapshotDestinationEquality=$false
  $adapter=[pscustomobject]@{
    GetStatus={ $script:state }
    Start={
      $script:startCalls++
      # Starting is permitted only after destination now equals snapshot A.
      if((Get-RecoveryHash -Path $destination) -cne (Get-RecoveryHash -Path $snapshot)){ throw 'ServiceStartedBeforeSnapshotDestinationEquality' }
      $script:startSawSnapshotDestinationEquality=$true
      if($script:startMode -eq 'fail'){ $script:state='Running'; throw 'InjectedStartFailure' }
      if($script:startMode -eq 'normal'){ $script:state='Running' }
    }
    Stop={ $script:stopCalls++; $script:state='Stopped' }
  }
  # Provenance and ACL operations are internal seams so the portable fixture never relies on Unix ACL support.
  $fixtureSnapshotProvenance={ param($Path) $script:provenanceCalls++; return (Get-RecoveryRegularFile -Path $Path) }
  $fixtureDirectoryAcl={ param($Path) $script:aclCalls++ }
  $fixtureStageAcl={ param($StagePath,$SnapshotPath) $script:stageAclCalls++ }
  $fixturePublisher={
    param($StagePath,$DestinationPath)
    $script:atomicCalls++
    [System.IO.File]::Copy($StagePath,$DestinationPath,$true)
    Remove-Item -LiteralPath $StagePath -Force -ErrorAction Stop
  }
  function Reset-FixtureState {
    $script:state='Stopped'; $script:provenanceCalls=0; $script:aclCalls=0; $script:stageAclCalls=0; $script:atomicCalls=0; $script:startCalls=0; $script:stopCalls=0; $script:startMode='normal'; $script:startSawSnapshotDestinationEquality=$false
    [System.IO.File]::WriteAllText($destination,'fixture-attempted-replacement-B')
  }

  $result=Invoke-RustDeskRollbackRecoveryTransaction -ConfigDirectory $fixtureRoot -ServiceAdapter $adapter -AssertSnapshotProvenance $fixtureSnapshotProvenance -SetDirectoryAcl $fixtureDirectoryAcl -SetStageAcl $fixtureStageAcl -AtomicPublish $fixturePublisher
  if(-not $result.SnapshotVerified -or -not $result.DestinationVerified -or -not $result.ServiceRunning -or $result.ServiceStopped -or $null -ne $result.FailureCode -or $script:state -cne 'Running'){ throw 'SuccessfulRecoveryStateInvalid' }
  if($script:provenanceCalls -ne 1 -or $script:aclCalls -ne 1 -or $script:stageAclCalls -ne 1 -or $script:atomicCalls -ne 1 -or $script:startCalls -ne 1 -or $script:stopCalls -ne 0 -or -not $script:startSawSnapshotDestinationEquality){ throw 'SuccessfulRecoveryOperationsInvalid' }
  if((Get-FileHash -LiteralPath $destination -Algorithm SHA256).Hash -cne (Get-FileHash -LiteralPath $snapshot -Algorithm SHA256).Hash){ throw 'SuccessfulAnchoredRecoveryHashInvalid' }
  if(-not (Test-Path -LiteralPath $snapshot -PathType Leaf)){ throw 'SuccessfulRecoveryDeletedSnapshot' }
  if(Test-Path -LiteralPath $staleStage -PathType Leaf){ throw 'SuccessfulRecoveryDidNotCleanStaleStage' }

  # A service which was not stopped is a no-side-effect precondition failure.
  Reset-FixtureState; $script:state='Running'
  $notStopped=Invoke-RustDeskRollbackRecoveryTransaction -ConfigDirectory $fixtureRoot -ServiceAdapter $adapter -AssertSnapshotProvenance $fixtureSnapshotProvenance -SetDirectoryAcl $fixtureDirectoryAcl -SetStageAcl $fixtureStageAcl -AtomicPublish $fixturePublisher
  if($notStopped.FailureCode -cne 'ServiceNotStopped' -or -not $notStopped.ServiceRunning -or $notStopped.ServiceStopped){ throw 'ServiceNotStoppedMarkerInvalid' }
  if($script:aclCalls -ne 0 -or $script:stageAclCalls -ne 0 -or $script:atomicCalls -ne 0 -or $script:startCalls -ne 0 -or $script:stopCalls -ne 0 -or $script:state -cne 'Running'){ throw 'ServiceNotStoppedHadSideEffect' }

  # Multiple snapshots are refused before ACL mutation, publication, or start.
  Reset-FixtureState; $extraSnapshot=Join-Path $fixtureRoot ('.RustDesk2.toml.rollback-' + [guid]::NewGuid().ToString('N')); [System.IO.File]::WriteAllText($extraSnapshot,'fixture-rollback')
  $multiple=Invoke-RustDeskRollbackRecoveryTransaction -ConfigDirectory $fixtureRoot -ServiceAdapter $adapter -AssertSnapshotProvenance $fixtureSnapshotProvenance -SetDirectoryAcl $fixtureDirectoryAcl -SetStageAcl $fixtureStageAcl -AtomicPublish $fixturePublisher
  Remove-Item -LiteralPath $extraSnapshot -Force -ErrorAction Stop
  if($multiple.FailureCode -cne 'SnapshotUnavailable' -or $multiple.SnapshotVerified -or $multiple.DestinationVerified -or -not $multiple.ServiceStopped){ throw 'MultiSnapshotWasNotRefused' }
  if($script:aclCalls -ne 0 -or $script:stageAclCalls -ne 0 -or $script:atomicCalls -ne 0 -or $script:startCalls -ne 0 -or $script:stopCalls -ne 1){ throw 'MultiSnapshotHadUnexpectedOperation' }

  # A rejected snapshot-provenance seam fails before ACL mutation, publication, or start.
  Reset-FixtureState
  $rejectedSnapshotProvenance={ param($Path) $script:provenanceCalls++; throw 'InjectedSnapshotProvenanceFailure' }
  $provenanceRejected=Invoke-RustDeskRollbackRecoveryTransaction -ConfigDirectory $fixtureRoot -ServiceAdapter $adapter -AssertSnapshotProvenance $rejectedSnapshotProvenance -SetDirectoryAcl $fixtureDirectoryAcl -SetStageAcl $fixtureStageAcl -AtomicPublish $fixturePublisher
  if($provenanceRejected.FailureCode -cne 'SnapshotProvenanceRejected' -or $provenanceRejected.SnapshotVerified -or $provenanceRejected.DestinationVerified -or -not $provenanceRejected.ServiceStopped){ throw 'SnapshotProvenanceWasNotRefused' }
  if($script:provenanceCalls -ne 1 -or $script:aclCalls -ne 0 -or $script:stageAclCalls -ne 0 -or $script:atomicCalls -ne 0 -or $script:startCalls -ne 0){ throw 'SnapshotProvenanceMutatedBeforeRejection' }

  Reset-FixtureState; Remove-Item -LiteralPath $destination -Force -ErrorAction Stop
  $missing=Invoke-RustDeskRollbackRecoveryTransaction -ConfigDirectory $fixtureRoot -ServiceAdapter $adapter -AssertSnapshotProvenance $fixtureSnapshotProvenance -SetDirectoryAcl $fixtureDirectoryAcl -SetStageAcl $fixtureStageAcl -AtomicPublish $fixturePublisher
  $missingMarker=if($missing.ServiceRunning -and $null -eq $missing.FailureCode){ 'PASS:Restored' }else{ 'FAIL:' + $missing.FailureCode }
  if($missingMarker -cne 'FAIL:UnsafeObject' -or $missing.SnapshotVerified -or $missing.DestinationVerified -or $missing.ServiceRunning -or -not $missing.ServiceStopped){ throw 'MissingDestinationWasNotRefused' }
  if($script:provenanceCalls -ne 0 -or $script:aclCalls -ne 0 -or $script:stageAclCalls -ne 0 -or $script:atomicCalls -ne 0 -or $script:startCalls -ne 0 -or $script:stopCalls -ne 1){ throw 'MissingDestinationMutatedBeforeAnchor' }

  # Stage ACL injection can corrupt the stage; hash verification refuses it before publication.
  Reset-FixtureState
  $corruptStageAcl={ param($StagePath,$SnapshotPath) $script:stageAclCalls++; [System.IO.File]::WriteAllText($StagePath,'corrupt-stage') }
  $stageMismatch=Invoke-RustDeskRollbackRecoveryTransaction -ConfigDirectory $fixtureRoot -ServiceAdapter $adapter -AssertSnapshotProvenance $fixtureSnapshotProvenance -SetDirectoryAcl $fixtureDirectoryAcl -SetStageAcl $corruptStageAcl -AtomicPublish $fixturePublisher
  if($stageMismatch.FailureCode -cne 'RestoreVerificationFailed' -or -not $stageMismatch.SnapshotVerified -or $stageMismatch.DestinationVerified -or -not $stageMismatch.ServiceStopped){ throw 'StageHashMismatchWasNotRefused' }
  if($script:atomicCalls -ne 0 -or $script:startCalls -ne 0){ throw 'StageHashMismatchPublishedOrStarted' }

  # A publisher that writes the wrong destination is detected after publication.
  Reset-FixtureState
  $wrongDestinationPublisher={ param($StagePath,$DestinationPath) $script:atomicCalls++; [System.IO.File]::WriteAllText($DestinationPath,'corrupt-destination'); Remove-Item -LiteralPath $StagePath -Force -ErrorAction Stop }
  $destinationMismatch=Invoke-RustDeskRollbackRecoveryTransaction -ConfigDirectory $fixtureRoot -ServiceAdapter $adapter -AssertSnapshotProvenance $fixtureSnapshotProvenance -SetDirectoryAcl $fixtureDirectoryAcl -SetStageAcl $fixtureStageAcl -AtomicPublish $wrongDestinationPublisher
  if($destinationMismatch.FailureCode -cne 'RestoreVerificationFailed' -or -not $destinationMismatch.SnapshotVerified -or $destinationMismatch.DestinationVerified -or -not $destinationMismatch.ServiceStopped){ throw 'DestinationHashMismatchWasNotRefused' }
  if($script:atomicCalls -ne 1 -or $script:startCalls -ne 0){ throw 'DestinationHashMismatchStartedService' }

  Reset-FixtureState
  $failingPublisher={ param($StagePath,$DestinationPath) $script:atomicCalls++; throw 'InjectedAtomicPublishFailure' }
  $publishFailure=Invoke-RustDeskRollbackRecoveryTransaction -ConfigDirectory $fixtureRoot -ServiceAdapter $adapter -AssertSnapshotProvenance $fixtureSnapshotProvenance -SetDirectoryAcl $fixtureDirectoryAcl -SetStageAcl $fixtureStageAcl -AtomicPublish $failingPublisher
  if($publishFailure.FailureCode -cne 'AtomicPublishUnavailable' -or -not $publishFailure.SnapshotVerified -or $publishFailure.DestinationVerified -or -not $publishFailure.ServiceStopped){ throw 'AtomicPublishFailureDidNotLeaveServiceStopped' }
  if($script:atomicCalls -ne 1 -or $script:startCalls -ne 0 -or -not (Test-Path -LiteralPath $snapshot -PathType Leaf)){ throw 'AtomicPublishFailureOperationsInvalid' }

  # A start attempt that fails is followed by Stop plus a verified stopped marker.
  Reset-FixtureState; $script:startMode='fail'
  $startFailure=Invoke-RustDeskRollbackRecoveryTransaction -ConfigDirectory $fixtureRoot -ServiceAdapter $adapter -AssertSnapshotProvenance $fixtureSnapshotProvenance -SetDirectoryAcl $fixtureDirectoryAcl -SetStageAcl $fixtureStageAcl -AtomicPublish $fixturePublisher
  if($startFailure.FailureCode -cne 'ServiceStartUnavailable' -or -not $startFailure.SnapshotVerified -or -not $startFailure.DestinationVerified -or $startFailure.ServiceRunning -or -not $startFailure.ServiceStopped -or $script:state -cne 'Stopped'){ throw 'StartFailureDidNotEndVerifiedStopped' }
  if($script:startCalls -ne 1 -or $script:stopCalls -ne 1){ throw 'StartFailureDidNotStopOnce' }

  $installerSource=[System.IO.File]::ReadAllText($InstallerPath)
  $publisherStart=$installerSource.IndexOf('function Get-RustDeskPublishRegularFile')
  $restoreStart=$installerSource.IndexOf('function Restore-RustDeskConfig')
  $restoreEnd=$installerSource.IndexOf('function Resolve-ConsoleOperator')
  $replacementStart=$installerSource.IndexOf("`$failureStage='ReplacementAttempt'")
  $replacementEnd=$installerSource.IndexOf("`$failureStage='FinalDirectoryAcl'",$replacementStart)
  if($publisherStart -lt 0 -or $restoreStart -le $publisherStart -or $restoreEnd -le $restoreStart -or $replacementStart -lt 0 -or $replacementEnd -le $replacementStart){ throw 'InstallerAtomicPublisherSeamMissing' }
  if($installerSource -match '\[System\.IO\.File\]::(?:Replace|Move)\('){ throw 'InstallerUsesLegacyFilePublication' }
  $restoreSource=$installerSource.Substring($restoreStart,$restoreEnd-$restoreStart)
  $replacementSource=$installerSource.Substring($replacementStart,$replacementEnd-$replacementStart)
  if($restoreSource -notmatch 'Publish-RustDeskConfigAtomically -StagePath \$restoreStage -DestinationPath \$DestinationPath'){ throw 'RestoreDoesNotUseAtomicPublisher' }
  if($replacementSource -notmatch '\$replacementAttempted=\$true\s*\r?\n\s*Publish-RustDeskConfigAtomically -StagePath \$stagePath -DestinationPath \$localServiceRustDeskConfig'){ throw 'PrimaryDoesNotMarkThenUseAtomicPublisher' }
  if($installerSource -notmatch 'RalphSharedConsoleRustDeskPublishNative' -or $installerSource -notmatch 'MoveFileEx' -or $installerSource -notmatch 'MOVEFILE_REPLACE_EXISTING' -or $installerSource -notmatch 'MOVEFILE_WRITE_THROUGH'){ throw 'InstallerDoesNotUseWriteThroughAtomicPublisher' }
  if($recoverySource -notmatch 'RalphRustDeskRecoveryNative' -or $installerSource -match 'RalphRustDeskRecoveryNative'){ throw 'InstallerNativeTypeCollidesWithRecovery' }

  # This invokes the installer helper itself on Windows PowerShell, rather than
  # treating the recovery helper's native publish probe as a substitute.
  if($env:OS -eq 'Windows_NT'){
    $installerNativeRoot=Join-Path ([System.IO.Path]::GetTempPath()) ('rustdesk-installer-native-' + [guid]::NewGuid().ToString('N'))
    try {
      Invoke-Expression ($installerSource.Substring($publisherStart,$restoreStart-$publisherStart))
      New-Item -ItemType Directory -Path $installerNativeRoot -ErrorAction Stop | Out-Null
      $installerSourcePath=Join-Path $installerNativeRoot 'source.toml'
      $installerStage=Join-Path $installerNativeRoot 'stage.toml'
      $installerDestination=Join-Path $installerNativeRoot 'destination.toml'
      [System.IO.File]::WriteAllText($installerSourcePath,'installer-source-A')
      [System.IO.File]::WriteAllText($installerStage,'installer-source-A')
      [System.IO.File]::WriteAllText($installerDestination,'installer-destination-B')
      $installerSourceHash=(Get-FileHash -LiteralPath $installerSourcePath -Algorithm SHA256 -ErrorAction Stop).Hash.ToLowerInvariant()
      if((Get-FileHash -LiteralPath $installerDestination -Algorithm SHA256 -ErrorAction Stop).Hash.ToLowerInvariant() -ceq $installerSourceHash){ throw 'InstallerPublishFixtureWasNotDistinct' }
      Publish-RustDeskConfigAtomically -StagePath $installerStage -DestinationPath $installerDestination
      if(Test-Path -LiteralPath $installerStage -PathType Leaf){ throw 'InstallerPublishDidNotRemoveStage' }
      if((Get-FileHash -LiteralPath $installerDestination -Algorithm SHA256 -ErrorAction Stop).Hash.ToLowerInvariant() -cne $installerSourceHash){ throw 'InstallerPublishDestinationHashMismatch' }
    } finally {
      if($null -ne $installerNativeRoot -and (Test-Path -LiteralPath $installerNativeRoot)){ Remove-Item -LiteralPath $installerNativeRoot -Recurse -Force -ErrorAction SilentlyContinue }
    }
  } else {
    [Console]::Out.WriteLine('SKIP: installer MoveFileEx regression requires Windows_NT')
  }

  [Console]::Out.WriteLine('PASS: rollback recovery uses safe fixed diagnostics and verified service markers')
} finally {
  if($null -ne $fixtureRoot -and (Test-Path -LiteralPath $fixtureRoot)){ Remove-Item -LiteralPath $fixtureRoot -Recurse -Force -ErrorAction SilentlyContinue }
}
