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
  foreach($failureCode in @('SnapshotProvenanceRejected','SnapshotUnavailable','UnsafeObject','ACLUnavailable','AtomicPublishUnavailable','RestoreVerificationFailed','ServiceStartUnavailable','ServiceNotStopped','InternalFailure')){
    if($recoverySource -notmatch [regex]::Escape($failureCode)){ throw 'RecoveryFailureWhitelistIncomplete' }
  }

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
  if($missing.FailureCode -cne 'UnsafeObject' -or $missing.SnapshotVerified -or $missing.DestinationVerified -or -not $missing.ServiceStopped){ throw 'MissingDestinationWasNotRefused' }
  if($script:aclCalls -ne 0 -or $script:stageAclCalls -ne 0 -or $script:atomicCalls -ne 0 -or $script:startCalls -ne 0){ throw 'MissingDestinationMutatedBeforeAnchor' }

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

  # Native MoveFileEx behavior is exercised only on Windows; all transaction seams
  # above remain portable and do not substitute for this platform probe.
  if($env:OS -eq 'Windows_NT'){
    $nativeRoot=Join-Path ([System.IO.Path]::GetTempPath()) ('rustdesk-recovery-native-' + [guid]::NewGuid().ToString('N'))
    try {
      New-Item -ItemType Directory -Path $nativeRoot -ErrorAction Stop | Out-Null
      $nativeSource=Join-Path $nativeRoot 'source.toml'
      $nativeStage=Join-Path $nativeRoot 'stage.toml'
      $nativeDestination=Join-Path $nativeRoot 'destination.toml'
      [System.IO.File]::WriteAllText($nativeSource,'native-source-A')
      [System.IO.File]::WriteAllText($nativeStage,'native-source-A')
      [System.IO.File]::WriteAllText($nativeDestination,'native-destination-B')
      $nativeSourceHash=Get-RecoveryHash -Path $nativeSource
      if((Get-RecoveryHash -Path $nativeDestination) -ceq $nativeSourceHash){ throw 'NativePublishFixtureWasNotDistinct' }
      Publish-RecoveryAtomically -StagePath $nativeStage -DestinationPath $nativeDestination
      if(Test-Path -LiteralPath $nativeStage -PathType Leaf){ throw 'NativePublishDidNotRemoveStage' }
      if((Get-RecoveryHash -Path $nativeDestination) -cne $nativeSourceHash){ throw 'NativePublishDestinationHashMismatch' }
    } finally {
      if($null -ne $nativeRoot -and (Test-Path -LiteralPath $nativeRoot)){ Remove-Item -LiteralPath $nativeRoot -Recurse -Force -ErrorAction SilentlyContinue }
    }
  } else {
    [Console]::Out.WriteLine('SKIP: native MoveFileEx regression requires Windows_NT')
  }

  $installerSource=[System.IO.File]::ReadAllText($InstallerPath)
  if($installerSource.IndexOf('function Restore-RustDeskConfig') -lt 0 -or $installerSource.IndexOf('[System.IO.File]::Replace($restoreStage,$DestinationPath,$null)') -lt 0){ throw 'LegacyRestoreDoesNotUseFileReplace' }
  [Console]::Out.WriteLine('PASS: rollback recovery uses safe fixed diagnostics and verified service markers')
} finally {
  if($null -ne $fixtureRoot -and (Test-Path -LiteralPath $fixtureRoot)){ Remove-Item -LiteralPath $fixtureRoot -Recurse -Force -ErrorAction SilentlyContinue }
}
