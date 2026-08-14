[CmdletBinding()]
param(
  [switch]$DryRun,
  [Parameter(Mandatory=$true)][string]$ServerConfig,
  [SecureString]$UnattendedPassword,
  [string]$UnattendedPasswordFile = ""
)
$ErrorActionPreference = 'Stop'
$Version='1.4.9'; $Url='https://github.com/rustdesk/rustdesk/releases/download/1.4.9/rustdesk-1.4.9-x86_64.exe'
$Sha256='eaedeb0088e687bf46f7c46a9c6ea5493ce51f3134dfd6acbedb47b5b9136274'; $Root=Join-Path $env:ProgramData 'RalphSharedConsole'
function Invoke-Checked([scriptblock]$Action,[string]$What) { if($DryRun){ Write-Host "DRY-RUN: $What" } else { & $Action } }
function Assert-ZeroPower([string]$Subgroup,[string]$Setting) { $out=& powercfg /query SCHEME_CURRENT $Subgroup $Setting | Out-String; if($out -notmatch 'Current AC Power Setting Index:\s+0x00000000' -or $out -notmatch 'Current DC Power Setting Index:\s+0x00000000'){ throw "power setting $Setting was not disabled for both AC/DC" } }
if([string]::IsNullOrWhiteSpace($ServerConfig)){ throw 'encrypted ServerConfig is required and is never printed' }
if(($null -eq $UnattendedPassword) -eq [string]::IsNullOrWhiteSpace($UnattendedPasswordFile)){ throw 'provide exactly one permanent unattended password SecureString or protected file' }
Invoke-Checked { New-Item -ItemType Directory -Force -Path $Root, "$Root\recordings" | Out-Null; icacls $Root /inheritance:r /grant:r 'SYSTEM:(OI)(CI)F' 'Administrators:(OI)(CI)F' | Out-Null } 'create restrictive ProgramData recording and lease directories'
$Installer=Join-Path $env:TEMP "rustdesk-$Version.exe"; $RustDeskExe=Join-Path ${env:ProgramFiles} 'RustDesk\RustDesk.exe'
Invoke-Checked {
  Invoke-WebRequest -Uri $Url -OutFile $Installer -UseBasicParsing
  if((Get-FileHash $Installer -Algorithm SHA256).Hash.ToLowerInvariant() -ne $Sha256){ throw 'RustDesk SHA256 mismatch' }
  Start-Process -FilePath $Installer -ArgumentList '--silent-install' -Wait -NoNewWindow
  if(!(Test-Path $RustDeskExe)){ throw 'RustDesk executable was not installed' }
  & $RustDeskExe --config $ServerConfig; if($LASTEXITCODE -ne 0){ throw 'RustDesk encrypted ServerConfig import failed' }
  $plain=if($UnattendedPasswordFile){ Get-Content -LiteralPath $UnattendedPasswordFile -Raw -ErrorAction Stop }else{ [System.Net.NetworkCredential]::new('', $UnattendedPassword).Password }
  try { if([string]::IsNullOrWhiteSpace($plain)){ throw 'unattended password is empty' }; & $RustDeskExe --password $plain; if($LASTEXITCODE -ne 0){ throw 'RustDesk password configuration failed' } } finally { $plain=$null }
  & sc.exe config RustDesk start= auto | Out-Null; Start-Service RustDesk
  if((Get-Service RustDesk).Status -ne 'Running'){ throw 'RustDesk service is not running' }
  $id=& $RustDeskExe --get-id; if([string]::IsNullOrWhiteSpace(($id|Out-String))){ throw 'RustDesk ID verification failed' }
} 'download, SHA256-verify, --silent-install, import encrypted config, and verify service/ID'
Invoke-Checked { powercfg /change monitor-timeout-ac 0; powercfg /change monitor-timeout-dc 0; powercfg /change standby-timeout-ac 0; powercfg /change standby-timeout-dc 0; powercfg /hibernate off; Assert-ZeroPower 'SUB_VIDEO' 'VIDEOIDLE'; Assert-ZeroPower 'SUB_SLEEP' 'STANDBYIDLE'; if((Get-ItemPropertyValue -Path 'HKLM:\SYSTEM\CurrentControlSet\Control\Power' -Name HibernateEnabled) -ne 0){ throw 'hibernate disable could not be verified' } } 'disable display/system sleep and hibernate on AC/DC and verify values'
Invoke-Checked { New-Item -Path 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate\AU' -Force | Out-Null; Set-ItemProperty -Path 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate\AU' -Name NoAutoRebootWithLoggedOnUsers -Type DWord -Value 1; if((Get-ItemPropertyValue -Path 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate\AU' -Name NoAutoRebootWithLoggedOnUsers) -ne 1){ throw 'NoAutoRebootWithLoggedOnUsers verification failed' }; if((Get-ItemPropertyValue -Path 'HKLM:\System\CurrentControlSet\Control\Terminal Server' -Name fDenyTSConnections) -ne 0){ throw 'RDP break-glass is not enabled' } } 'disable logged-on automatic update reboot while preserving enabled RDP'
$Lease=Join-Path $PSScriptRoot 'nt_ui_lease.py'
Invoke-Checked {
  $user=(Get-CimInstance Win32_ComputerSystem).UserName; if([string]::IsNullOrWhiteSpace($user)){ throw 'no interactive operator is logged on for console-session monitor' }
  $action=New-ScheduledTaskAction -Execute 'python.exe' -Argument "`"$Lease`" --root `"$Root`" monitor --interval 0.1"
  $trigger=New-ScheduledTaskTrigger -AtLogOn -User $user
  $principal=New-ScheduledTaskPrincipal -UserId $user -LogonType InteractiveToken -RunLevel Highest
  $settings=New-ScheduledTaskSettingsSet -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero)
  Register-ScheduledTask -TaskName 'RalphSharedConsoleLeaseMonitor' -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null
  $task=Get-ScheduledTask -TaskName 'RalphSharedConsoleLeaseMonitor'
  if($task.Principal.LogonType -ne 'InteractiveToken' -or $task.Principal.UserId -ne $user -or $task.Actions.Arguments -notmatch 'monitor --interval 0.1'){ throw 'lease monitor is not interactive console scoped' }
} 'install logon-started interactive-token continuous UI monitor in the Computer Use console session'
Write-Host 'Completed without rebooting, restarting NinjaTrader, or disabling RDP.'
