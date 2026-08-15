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
function Resolve-ConsoleOperator([string]$Operator) {
  if([string]::IsNullOrWhiteSpace($Operator)){ throw 'ConsoleOperator is required' }
  try {
    $requested=[System.Security.Principal.NTAccount]::new($Operator.Trim())
    $sid=$requested.Translate([System.Security.Principal.SecurityIdentifier])
    $account=$sid.Translate([System.Security.Principal.NTAccount]).Value
  } catch { throw "ConsoleOperator '$Operator' does not resolve to a Windows account" }
  $serviceSids=@('S-1-5-18','S-1-5-19','S-1-5-20')
  if($serviceSids -contains $sid.Value -or $sid.Value -like 'S-1-5-80-*' -or $account -match '^(NT AUTHORITY|NT SERVICE|BUILTIN)\\'){ throw "ConsoleOperator '$account' is a service or built-in identity" }
  [PSCustomObject]@{ Account=$account; Sid=$sid.Value }
}
if([string]::IsNullOrWhiteSpace($ServerConfig)){ throw 'encrypted ServerConfig is required and is never printed' }
if(($null -eq $UnattendedPassword) -eq [string]::IsNullOrWhiteSpace($UnattendedPasswordFile)){ throw 'provide exactly one permanent unattended password SecureString or protected file' }
$ConsoleOperatorIdentity=Resolve-ConsoleOperator $ConsoleOperator
if($DryRun){ Write-Host "DRY-RUN: validated ConsoleOperator '$($ConsoleOperatorIdentity.Account)' (SID $($ConsoleOperatorIdentity.Sid)); logon trigger and Interactive principal will bind to this operator's VPS virtual-console session" } else { Write-Host "Validated ConsoleOperator '$($ConsoleOperatorIdentity.Account)' (SID $($ConsoleOperatorIdentity.Sid)) for the VPS virtual-console lease monitor" }
Invoke-Checked { New-Item -ItemType Directory -Force -Path $Root, "$Root\recordings" | Out-Null; icacls $Root /inheritance:r /grant:r 'SYSTEM:(OI)(CI)F' 'Administrators:(OI)(CI)F' | Out-Null } 'create restrictive ProgramData recording and lease directories'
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
  & $RustDeskExe --config $ServerConfig
  $exitCode=$LASTEXITCODE
  if($exitCode -ne 0){ throw "RustDesk encrypted ServerConfig import failed with exit code $exitCode" }
  $plain=if($UnattendedPasswordFile){ Get-Content -LiteralPath $UnattendedPasswordFile -Raw -ErrorAction Stop }else{ [System.Net.NetworkCredential]::new('', $UnattendedPassword).Password }
  try {
    if([string]::IsNullOrWhiteSpace($plain)){ throw 'unattended password is empty' }
    & $RustDeskExe --password $plain
    $exitCode=$LASTEXITCODE
    if($exitCode -ne 0){ throw "RustDesk password configuration failed with exit code $exitCode" }
  } finally { $plain=$null }
  & sc.exe config RustDesk start= auto
  $exitCode=$LASTEXITCODE
  if($exitCode -ne 0){ throw "RustDesk service automatic-start configuration failed with exit code $exitCode" }
  $RustDeskService=Get-Service -Name RustDesk -ErrorAction Stop
  if($RustDeskService.Status -ne 'Running'){ Start-Service RustDesk }
  if((Get-Service RustDesk).Status -ne 'Running'){ throw 'RustDesk service is not running' }
  $RustDeskId=Get-RustDeskReadyId -Executable $RustDeskExe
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
  $action=New-ScheduledTaskAction -Execute 'python.exe' -Argument $expectedArguments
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
  if($principalNodes.Count -ne 1 -or $principalNodes[0].SelectSingleNode('task:UserId',$taskNamespaces).InnerText -ne $ConsoleOperatorIdentity.Sid -or $principalNodes[0].SelectSingleNode('task:LogonType',$taskNamespaces).InnerText -ne 'InteractiveToken' -or $principalNodes[0].SelectSingleNode('task:RunLevel',$taskNamespaces).InnerText -ne 'HighestAvailable' -or $triggerNodes.Count -ne 1 -or $logonTriggerNodes.Count -ne 1 -or $logonTriggerNodes[0].SelectSingleNode('task:UserId',$taskNamespaces).InnerText -ne $ConsoleOperatorIdentity.Account -or $actionNodes.Count -ne 1 -or $execNodes.Count -ne 1 -or $execNodes[0].SelectSingleNode('task:Command',$taskNamespaces).InnerText -ne 'python.exe' -or $execNodes[0].SelectSingleNode('task:Arguments',$taskNamespaces).InnerText -ne $expectedArguments){ throw 'lease monitor is not interactive console scoped' }
} "install logon-started Interactive continuous UI monitor for validated VPS virtual-console operator '$($ConsoleOperatorIdentity.Account)'"
Write-Host 'Completed without rebooting, restarting NinjaTrader, or disabling RDP.'
