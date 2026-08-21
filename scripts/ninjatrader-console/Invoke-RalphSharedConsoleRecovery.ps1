[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'

function Write-RecoveryMarker([string]$Marker) {
  [Console]::Out.WriteLine($Marker)
}

function Get-UnicodeScalarLength([string]$Value,[int]$Index) {
  if([char]::IsHighSurrogate($Value[$Index]) -and ($Index + 1) -lt $Value.Length -and [char]::IsLowSurrogate($Value[$Index + 1])) {
    return 2
  }
  return 1
}

function Get-PreviousUnicodeScalarIndex([string]$Value,[int]$EndIndex) {
  $index=$EndIndex - 1
  if($index -gt 0 -and [char]::IsLowSurrogate($Value[$index]) -and [char]::IsHighSurrogate($Value[$index - 1])) {
    return $index - 1
  }
  return $index
}

function Test-SurroundingReadinessCharacter([string]$Value,[int]$Index) {
  if([char]::IsWhiteSpace($Value[$Index])) { return $true }
  return [System.Globalization.CharUnicodeInfo]::GetUnicodeCategory($Value,$Index) -eq [System.Globalization.UnicodeCategory]::Format
}

function Trim-SurroundingReadinessArtifacts([string]$Acknowledgement) {
  if($null -eq $Acknowledgement) { return $null }
  $start=0
  $end=$Acknowledgement.Length
  while($start -lt $end -and (Test-SurroundingReadinessCharacter -Value $Acknowledgement -Index $start)) {
    $start=$start + (Get-UnicodeScalarLength -Value $Acknowledgement -Index $start)
  }
  while($end -gt $start) {
    $previousIndex=Get-PreviousUnicodeScalarIndex -Value $Acknowledgement -EndIndex $end
    if(-not (Test-SurroundingReadinessCharacter -Value $Acknowledgement -Index $previousIndex)) { break }
    $end=$previousIndex
  }
  return $Acknowledgement.Substring($start,$end - $start)
}

function ConvertTo-InMemoryPlaintext([System.Security.SecureString]$SecureValue) {
  $bstr = [System.IntPtr]::Zero
  try {
    $bstr = [System.Runtime.InteropServices.Marshal]::SecureStringToBSTR($SecureValue)
    return [System.Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr)
  } finally {
    if($bstr -ne [System.IntPtr]::Zero) {
      [System.Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
    }
  }
}

function Get-SafeExceptionType([System.Exception]$Exception) {
  if($null -eq $Exception) { return 'UnknownException' }
  $typeName = $Exception.GetType().Name
  if($typeName -match '^[A-Za-z][A-Za-z0-9_]{0,127}$') { return $typeName }
  return 'UnknownException'
}

function Write-SanitizedInstallerFailure([System.Exception]$Exception) {
  $safeType = Get-SafeExceptionType -Exception $Exception
  $message = if($null -eq $Exception) { '' } else { [string]$Exception.Message }
  $stages = 'ServiceStop|ConfigDirectoryCreate|ConfigDirectoryAssert|RollbackSnapshotDiscovery|RollbackSnapshotProvenance|ConfigDirectoryAcl|ConfigChildrenAcl|OriginalConfigPresenceCheck|OriginalConfigHash|RollbackSnapshotCreate|RollbackSnapshotAcl|RollbackSnapshotHash|StagePathCreate|StageCopy|StageAcl|SourceConfigHash|StageConfigHash|StageHashCompare|ReplacementAttempt|FinalDirectoryAcl|FinalFileAcl|FinalConfigHash|RelayValidation|ServiceStart|IdReadiness'
  $recoveries = 'UnchangedConfigurationCouldNotBeRestoredToServiceStopped|UnchangedConfigurationCouldNotBeRestoredToServiceStopUnconfirmed|UnchangedConfigurationServiceRunning|VerifiedRollbackServiceRunning|VerifiedRollbackServiceStopped|VerifiedRollbackServiceStopUnconfirmed|VerifiedRollbackUnavailableServiceStopped|VerifiedRollbackUnavailableServiceStopUnconfirmed|ServiceStopUnconfirmedNoConfigurationRecovery'
  $pattern = '^RustDesk enrollment failure stage=(?<stage>(' + $stages + ')) exceptionType=(?<exceptionType>[A-Za-z][A-Za-z0-9_]{0,127}) recovery=(?<recovery>(' + $recoveries + '))$'
  $match = [regex]::Match($message, $pattern, [System.Text.RegularExpressions.RegexOptions]::CultureInvariant)
  if($match.Success) {
    Write-RecoveryMarker ("SAFE_RECOVERY_RESULT FAIL:InstallerFailure stage={0} exceptionType={1} recovery={2}" -f $match.Groups['stage'].Value, $match.Groups['exceptionType'].Value, $match.Groups['recovery'].Value)
    return
  }
  Write-RecoveryMarker ("SAFE_RECOVERY_RESULT FAIL:InstallerFailure exceptionType={0}" -f $safeType)
}

$replacementSecret = $null
$confirmationSecret = $null
$encryptedRelaySecret = $null
$installerPassword = $null
$replacementPlaintext = $null
$confirmationPlaintext = $null
$relayPlaintext = $null
$acknowledgement = $null
$trimmedAcknowledgement = $null
$exitCode = 1

try {
  Write-RecoveryMarker 'SAFE_RECOVERY_WRAPPER_READY'
  $acknowledgement = Read-Host -Prompt 'Type READY to confirm keyboard fidelity'
  $trimmedAcknowledgement=Trim-SurroundingReadinessArtifacts -Acknowledgement $acknowledgement
  if($trimmedAcknowledgement -cne 'READY') {
    Write-RecoveryMarker 'SAFE_RECOVERY_RESULT FAIL:InputReadinessNotConfirmed'
  } else {
    Write-RecoveryMarker 'SAFE_RECOVERY_WRAPPER_INPUT_READY'
    $replacementSecret = Read-Host -AsSecureString -Prompt 'Enter NEW replacement unattended password'
    $confirmationSecret = Read-Host -AsSecureString -Prompt 'Confirm NEW replacement unattended password'
    $encryptedRelaySecret = Read-Host -AsSecureString -Prompt 'Enter encrypted relay configuration'

    $replacementPlaintext = ConvertTo-InMemoryPlaintext -SecureValue $replacementSecret
    $confirmationPlaintext = ConvertTo-InMemoryPlaintext -SecureValue $confirmationSecret
    if(-not [string]::Equals($replacementPlaintext, $confirmationPlaintext, [System.StringComparison]::Ordinal)) {
      Write-RecoveryMarker 'SAFE_RECOVERY_RESULT FAIL:PasswordConfirmationMismatch'
    } else {
      $relayPlaintext = ConvertTo-InMemoryPlaintext -SecureValue $encryptedRelaySecret
      $installerPassword = ConvertTo-SecureString -String $replacementPlaintext -AsPlainText -Force
      $replacementPlaintext = $null
      $confirmationPlaintext = $null
      $installerPath = Join-Path -Path $PSScriptRoot -ChildPath 'Install-RalphSharedConsole.ps1'
      if(-not (Test-Path -LiteralPath $installerPath -PathType Leaf)) {
        throw [System.IO.FileNotFoundException]::new('Reviewed installer is unavailable')
      }
      & $installerPath -ConsoleOperator 'NINJATRADER-JDR\Administrator' -UnattendedPassword $installerPassword -ServerConfig $relayPlaintext *> $null
      $installerInvocationSucceeded = $?
      $installerExitCode = $LASTEXITCODE
      if($installerInvocationSucceeded -and ($null -eq $installerExitCode -or $installerExitCode -eq 0)) {
        Write-RecoveryMarker 'SAFE_RECOVERY_RESULT PASS'
        $exitCode = 0
      } else {
        Write-RecoveryMarker 'SAFE_RECOVERY_RESULT FAIL:InstallerReturnedFailure'
      }
    }
  }
} catch {
  Write-SanitizedInstallerFailure -Exception $_.Exception
} finally {
  $replacementPlaintext = $null
  $confirmationPlaintext = $null
  $relayPlaintext = $null
  $acknowledgement = $null
  $trimmedAcknowledgement = $null
  foreach($secureValue in @($replacementSecret, $confirmationSecret, $encryptedRelaySecret, $installerPassword)) {
    if($null -ne $secureValue) { $secureValue.Dispose() }
  }
  $replacementSecret = $null
  $confirmationSecret = $null
  $encryptedRelaySecret = $null
  $installerPassword = $null
  [System.GC]::Collect()
  [System.GC]::WaitForPendingFinalizers()
  [System.GC]::Collect()
}

exit $exitCode
