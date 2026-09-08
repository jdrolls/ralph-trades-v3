import hashlib,hmac,json,math,os,pathlib,re,subprocess,sys,threading,time,xml.etree.ElementTree as ET
import pytest
sys.path.insert(0,str(pathlib.Path(__file__).parents[1]/"ninjatrader-console"))
import nt_ui_lease
import record_computer_use
from nt_ui_lease import LeaseStore,LeaseError,FREE,AGENT_OWNED,HUMAN_OWNED,_is_control_center_window
from record_computer_use import ComputerUseRecorder,RecordingError,RETENTION_DAYS
class Probe:
 def __init__(self): self.human=self.rdp=False; self.ready=True; self.monitor_in_active_console=True; self.fail=False
 def human_input_fresh(self):
  if self.fail: raise RuntimeError("probe")
  return self.human
 def rdp_active(self):
  if self.fail: raise RuntimeError("probe")
  return self.rdp
 def console_ready(self): return self.ready and self.monitor_in_active_console
class Handle:
 def __init__(self,alive=True): self.alive=alive; self.stopped=False
 def is_alive(self): return self.alive
 def stop(self): self.stopped=True; self.alive=False
class Capture:
 def __init__(self,create=True,alive=True,payload=b"capture"): self.create,self.alive,self.payload,self.calls,self.handles=create,alive,payload,[],[]
 def start(self,path):
  self.calls.append("start")
  if self.create:path.write_bytes(self.payload)
  handle=Handle(self.alive);self.handles.append(handle);return handle
def store(path,p=None,clock=None): return LeaseStore(path,p or Probe(),stale_seconds=10,clock=clock or time.time)
def active(tmp,c=None):
 p=Probe(); lease=store(tmp/"lease",p); return ComputerUseRecorder(tmp/"evidence",lease,c or Capture(),[r"token=",r"password"],clock=lambda:1000),lease,p
def artifacts(tmp,bad=False):
 tmp.mkdir(parents=True,exist_ok=True); out={}
 for key in ("metadata","logs","ocr_text"):
  f=tmp/key; f.write_text("password=secret" if bad and key=="logs" else "safe"); out[key]=[f]
 return out
def test_transitions_concurrent_stale_malformed_and_validation(tmp_path):
 now=[100.]; p=Probe(); s=store(tmp_path,p,lambda:now[0]); assert s.status()["state"]==FREE; a=s.acquire("agent.1")
 with pytest.raises(LeaseError):s.acquire("bad owner!")
 with pytest.raises(LeaseError):s.heartbeat(True)
 assert s.heartbeat(a["generation"])["state"]==AGENT_OWNED; now[0]+=11; assert s.status()["state"]==HUMAN_OWNED
 s.path.write_text(json.dumps({"state":FREE,"generation":False,"updated_at":1,"rdp_latched":False,"owner":None}))
 with pytest.raises(LeaseError):s.status()
 for stamp in (float("nan"),float("inf"),True):
  q=store(tmp_path/str(len(str(stamp))),Probe(),lambda:100); q.path.parent.mkdir(exist_ok=True); q.path.write_text(json.dumps({"state":FREE,"generation":0,"updated_at":stamp,"rdp_latched":False,"owner":None}))
  with pytest.raises(LeaseError):q.status()
 q=store(tmp_path/"clock",Probe(),lambda:1); q.path.parent.mkdir(exist_ok=True); q.path.write_text(json.dumps({"state":FREE,"generation":0,"updated_at":2,"rdp_latched":False,"owner":None}))
 with pytest.raises(LeaseError):q.status()
 p=Probe(); s=store(tmp_path/"race",p); gate=threading.Barrier(3); results=[]
 def get():
  gate.wait()
  try:results.append(s.acquire()["state"])
  except LeaseError:results.append("denied")
 ts=[threading.Thread(target=get) for _ in range(2)]; [t.start() for t in ts];gate.wait();[t.join() for t in ts];assert sorted(results)==["AGENT_OWNED","denied"]
def test_takeover_rdp_recovery_and_probe_failure_latches(tmp_path):
 p=Probe(); s=store(tmp_path,p); s.acquire(); p.human=True; assert s.status()["state"]==HUMAN_OWNED
 p.human=False;p.rdp=True
 with pytest.raises(LeaseError):s.recover_ready()
 assert s._read()["state"]==HUMAN_OWNED and s._read()["rdp_latched"]
 p.rdp=False;p.monitor_in_active_console=False
 with pytest.raises(LeaseError):s.recover_ready()
 p.monitor_in_active_console=True; assert s.recover_ready()["state"]==FREE
 s.acquire();p.fail=True
 with pytest.raises(LeaseError):s.status()
 assert s._read()["state"]==HUMAN_OWNED
def test_release_probes_and_latches_takeover_before_freeing(tmp_path):
 p=Probe(); s=store(tmp_path,p); generation=s.acquire()["generation"]
 p.human=True
 with pytest.raises(LeaseError): s.release(generation)
 assert s._read()["state"]==HUMAN_OWNED
 for takeover in ("rdp","failure"):
  p=Probe(); s=store(tmp_path/takeover,p); generation=s.acquire()["generation"]
  if takeover=="rdp": p.rdp=True
  else: p.fail=True
  with pytest.raises(LeaseError): s.release(generation)
  assert s._read()["state"]==HUMAN_OWNED

def test_windows_lock_seam_uses_one_non_append_byte(tmp_path,monkeypatch):
 s=store(tmp_path,Probe()); observed=[]; real_open=os.open
 def tracked_open(path,flags,mode):
  observed.append(flags); return real_open(path,flags,mode)
 monkeypatch.setattr(nt_ui_lease.os,"open",tracked_open)
 with s._open_lock_file() as handle:
  handle.seek(0); handle.write(b"0"); handle.flush()
 assert observed and observed[0] & os.O_RDWR and observed[0] & os.O_CREAT and not observed[0] & os.O_APPEND
 source=pathlib.Path(nt_ui_lease.__file__).read_text(encoding="utf-8")
 assert "msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)" in source
 assert "handle.seek(0); msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)" in source
 lock_start=source.index("msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)")
 sentinel_read=source.index("if handle.read(1) != b\"0\":")
 assert lock_start < sentinel_read

@pytest.mark.skipif(os.name != "nt",reason="Windows msvcrt process locking is required")
def test_windows_lock_serializes_independent_processes(tmp_path):
 root=tmp_path/"lease-root"; root.mkdir(); marker=tmp_path/"markers"; start=tmp_path/"start"
 (root/"ui-lease.lock").write_bytes(b"0")
 child="""
import pathlib,sys,time
sys.path.insert(0,sys.argv[1])
from nt_ui_lease import LeaseStore
root,marker,start=map(pathlib.Path,sys.argv[2:])
deadline=time.monotonic()+5
while not start.exists():
 if time.monotonic() >= deadline: raise RuntimeError("start signal timed out")
 time.sleep(0.01)
with LeaseStore(root)._locked():
 with marker.open("a",encoding="utf-8") as output:
  output.write("start\\n"); output.flush()
 time.sleep(0.25)
 with marker.open("a",encoding="utf-8") as output:
  output.write("end\\n"); output.flush()
"""
 module_directory=str(pathlib.Path(nt_ui_lease.__file__).parent)
 processes=[subprocess.Popen([sys.executable,"-c",child,module_directory,str(root),str(marker),str(start)],stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True) for _ in range(2)]
 try:
  time.sleep(0.1); start.write_text("go",encoding="utf-8")
  results=[process.communicate(timeout=10) for process in processes]
 except subprocess.TimeoutExpired:
  for process in processes: process.kill()
  for process in processes: process.communicate()
  raise
 assert all(process.returncode == 0 for process in processes),results
 assert marker.read_text(encoding="utf-8").splitlines()==["start","end","start","end"]

@pytest.mark.skipif(os.name != "nt",reason="Windows junction attributes are required")
def test_windows_reparse_roots_are_rejected_without_target_mutation(tmp_path):
 def junction(link,target):
  result=subprocess.run(["cmd.exe","/d","/c",f'mklink /J "{link}" "{target}"'],capture_output=True,text=True)
  assert result.returncode==0,result.stderr
 lease_target=tmp_path/"lease-target"; lease_target.mkdir(); lease_root=tmp_path/"lease-root"; junction(lease_root,lease_target)
 with pytest.raises(LeaseError): store(lease_root,Probe()).status()
 assert not (lease_target/"ui-lease.lock").exists() and not (lease_target/"ui-lease.json").exists()
 evidence_target=tmp_path/"evidence-target"; evidence_target.mkdir(); evidence_root=tmp_path/"evidence-root"; junction(evidence_root,evidence_target)
 with pytest.raises(RecordingError): ComputerUseRecorder(evidence_root,object(),Capture(),[r"token="])
 assert not (evidence_target/"recordings").exists() and not (evidence_target/"evidence-hmac.key").exists()
 recordings_target=tmp_path/"recordings-target"; recordings_target.mkdir(); evidence_root=tmp_path/"evidence-real"; evidence_root.mkdir(); junction(evidence_root/"recordings",recordings_target)
 with pytest.raises(RecordingError): ComputerUseRecorder(evidence_root,object(),Capture(),[r"token="])
 assert not any(recordings_target.iterdir())

def test_vps_virtual_console_topology_is_explicit_and_has_no_legacy_wording():
 root=pathlib.Path(__file__).parents[2]
 artifacts=[root/"docs/NT_SHARED_CONSOLE.md",root/"scripts/ninjatrader-console/nt_ui_lease.py",root/"scripts/ninjatrader-console/Install-RalphSharedConsole.ps1"]
 text="\n".join(path.read_text(encoding="utf-8") for path in artifacts).lower()
 assert "vps virtual-console" in text and "ninjatrader-jdr\\administrator" in text
 assert "tscon.exe <authenticated-session-id> /dest:console" in text
 assert "macos or iphone rustdesk client" in text
 assert "wtsgetactiveconsolesessionid" in text and "monitor_session" in text
 assert "physical" + "-console" not in text and "physical" + " console" not in text

def test_recorded_control_center_window_requires_ninjatrader_owner_and_anchored_title():
 actual={"title":"Control Center - Accounts","class_name":"HwndWrapper[NinjaTrader.exe;UI thread 0;740aa23d-35de-4819-9c6f-ac66e738abda]","process_basename":"NinjaTrader.exe"}
 assert _is_control_center_window(**actual)
 assert not _is_control_center_window("Control Center - Accounts",actual["class_name"],"explorer.exe")
 assert not _is_control_center_window("Control Center spoof",actual["class_name"],"NinjaTrader.exe")
 assert not _is_control_center_window("Accounts - Control Center",actual["class_name"],"NinjaTrader.exe")

def test_runbook_stages_reviewed_artifacts_without_windows_github_access_and_prompts_for_secrets():
 root=pathlib.Path(__file__).parents[2]
 text=(root/"docs/NT_SHARED_CONSOLE.md").read_text(encoding="utf-8")
 normalized=" ".join(text.lower().split())
 assert "never fetch these private reviewed artifacts from `raw.githubusercontent.com`" in normalized
 assert "never place a github credential on windows" in normalized
 for artifact in ("install-ralphsharedconsole.ps1","invoke-ralphsharedconsolerecovery.ps1","nt_ui_lease.py","record_computer_use.py"): assert artifact in normalized
 assert "four reviewed recovery artifacts" in normalized
 assert "through `ralph-live` to `nt-windows`" in normalized
 assert "sha-256 equality for each artifact at the source, jump host, and windows destination" in normalized
 assert "$serverconfig = read-host" in normalized and "$unattendedpassword = read-host -assecurestring" in normalized
 assert normalized.count("-serverconfig $serverconfig -unattendedpassword $unattendedpassword")==2
 assert "finally" in normalized and "remove-variable -name serverconfig" in normalized and "remove-variable -name unattendedpassword" in normalized
 assert "after the real installation returns, **stop**. keep the rdp session active." in normalized
 assert "do not run `tscon` yet" in normalized and "until every existing pre-transfer gate" in normalized
 assert "secret values in command history, documentation examples, github, or output" in normalized

def test_runbook_requires_privileged_macos_private_relay_preflight_and_connection_proof():
 root=pathlib.Path(__file__).parents[2]
 text=(root/"docs/NT_SHARED_CONSOLE.md").read_text(encoding="utf-8")
 assert 'sudo "$RUSTDESK_BIN" --option custom-rendezvous-server "$RUSTDESK_RENDEZVOUS"' in text
 assert 'sudo "$RUSTDESK_BIN" --option relay-server "$RUSTDESK_RELAY"' in text
 assert 'sudo "$RUSTDESK_BIN" --option key "$RUSTDESK_PUBLIC_KEY"' in text
 assert "A non-privileged `--option` invocation can misleadingly exit `0`" in text
 assert "Installation and administrative privileges required!" in text
 assert "exit status from `--option` alone is insufficient" in text
 assert "Never display or read back the key value" in text
 assert "close and reopen RustDesk, then perform the connection drill" in text
 assert "sanitized client transport evidence" in text
 for marker in ("`rendezvous server`","`relay_server`","`secure_connection ok`"): assert marker in text
 assert "Sanitize peer IDs and endpoints in all retained evidence" in text
 assert "sanitized readback" not in text
 assert "rs-ny.rustdesk.com" in text

def test_runbook_uses_client_side_normal_and_forced_relay_same_session_drills():
 root=pathlib.Path(__file__).parents[2]
 text=(root/"docs/NT_SHARED_CONSOLE.md").read_text(encoding="utf-8")
 assert '"$RUSTDESK_BIN" --connect "$RUSTDESK_PEER_ID"' in text
 assert '"$RUSTDESK_BIN" --connect "$RUSTDESK_PEER_ID" --relay' in text
 required_drills=text[text.index("## Required drills and evidence"):text.index("## Rollback")]
 assert "Select `RDP: Administrator (running)`" in required_drills
 assert "never `Console`" in required_drills
 assert "session ID 2" in required_drills
 assert "NinjaTrader Control Center chrome" in required_drills
 assert "Install-RalphRustDeskRelay.sh --mode forced-relay" not in required_drills
 assert "do not mutate or restart the relay server for this drill" in required_drills or "do not mutate or restart the relay server" in required_drills

def test_runbook_current_state_records_passed_1615_gates_and_1632_synthetic_coverage():
 root=pathlib.Path(__file__).parents[2]
 text=(root/"docs/NT_SHARED_CONSOLE.md").read_text(encoding="utf-8")
 current=text[text.index("### Historical #1615 evidence"):text.index("## Rollback")]
 for evidence in (
  "Running, Automatic, and LocalSystem",
  "SAFE_RECOVERY_RESULT PASS",
  "four reviewed recovery artifacts",
  "normal/default connection",
  "RustDesk --connect <peer-id> --relay",
  "RDP: Administrator (running)",
  "session ID 2",
  "exactly one responsive NinjaTrader process",
  "passed #1615 transport gates",
 ):
  assert evidence in current
 for remaining in ("iPhone direct (#1630)","human-takeover/lease behavior","RDP recovery (#1631)"):
  assert remaining in current
 assert "The #1632 integration is covered by a synthetic, non-secret session drill" in current
 assert "Issue #1631 is complete." in current

def test_windows_installer_reconciles_partial_vps_power_before_registering_task():
 root=pathlib.Path(__file__).parents[2]
 script=(root/"scripts/ninjatrader-console/Install-RalphSharedConsole.ps1").read_text(encoding="utf-8")
 assert "function Invoke-PowerCfg([string[]]$PowerCfgArguments,[string]$What)" in script
 assert "& powercfg @PowerCfgArguments 2>&1\n  $exitCode=$LASTEXITCODE\n  if($exitCode -ne 0){ throw \"powercfg $What failed with exit code $exitCode; correct the active Windows power scheme and retry\" }" in script
 commands=(
  ("/setacvalueindex","SUB_VIDEO","VIDEOIDLE","AC display"),
  ("/setdcvalueindex","SUB_VIDEO","VIDEOIDLE","DC display"),
  ("/setacvalueindex","SUB_SLEEP","STANDBYIDLE","AC standby"),
  ("/setdcvalueindex","SUB_SLEEP","STANDBYIDLE","DC standby"),
 )
 for operation,subgroup,setting,label in commands:
  assert f"Invoke-PowerCfg @('{operation}','SCHEME_CURRENT','{subgroup}','{setting}','0') 'set active-scheme {label} timeout'" in script
 assert "Invoke-PowerCfg @('/hibernate','off') 'disable hibernate'" in script
 assert "Invoke-PowerCfg @('/setactive','SCHEME_CURRENT') 'refresh the active scheme'" in script
 assert "Assert-ZeroPower 'SUB_VIDEO' 'VIDEOIDLE'" in script
 assert "Assert-ZeroPower 'SUB_SLEEP' 'STANDBYIDLE'" in script
 assert "if(!(Test-Path $RustDeskExe) -or $null -eq $RustDeskService)" in script
 assert "RustDesk is already installed; reconciling its configuration and service." in script
 power_start=script.index("Invoke-PowerCfg @('/setacvalueindex','SCHEME_CURRENT','SUB_VIDEO','VIDEOIDLE','0')")
 task_start=script.index("Register-ScheduledTask -TaskName 'RalphSharedConsoleLeaseMonitor'")
 assert power_start < task_start
 assert "/change" not in script

def test_windows_installer_accepts_and_verifies_canonical_windows_server_interactive_task_xml():
 root=pathlib.Path(__file__).parents[2]
 script=(root/"scripts/ninjatrader-console/Install-RalphSharedConsole.ps1").read_text(encoding="utf-8")
 sid="S-1-5-21-973052549-841589505-625096330-500"; account="NINJATRADER-JDR\\Administrator"; python_executable=r"C:\Users\Administrator\AppData\Local\Programs\Python\Python312\python.exe"
 observed=ET.fromstring(f'''<Task xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task"><Principals><Principal><UserId>{sid}</UserId><LogonType>InteractiveToken</LogonType><RunLevel>HighestAvailable</RunLevel></Principal></Principals><Triggers><LogonTrigger><UserId>{account}</UserId></LogonTrigger></Triggers><Actions><Exec><Command>{python_executable}</Command><Arguments>"C:\\ProgramData\\RalphSharedConsole\\nt_ui_lease.py" --root "C:\\ProgramData\\RalphSharedConsole" monitor --interval 0.1</Arguments></Exec></Actions></Task>''')
 ns={"task":"http://schemas.microsoft.com/windows/2004/02/mit/task"}
 principal=observed.find("task:Principals/task:Principal",ns); trigger=observed.find("task:Triggers/task:LogonTrigger",ns); action=observed.find("task:Actions/task:Exec",ns)
 assert principal.findtext("task:UserId",namespaces=ns)==sid
 assert principal.findtext("task:LogonType",namespaces=ns)=="InteractiveToken"
 assert principal.findtext("task:RunLevel",namespaces=ns)=="HighestAvailable"
 assert trigger.findtext("task:UserId",namespaces=ns)==account
 assert action.findtext("task:Command",namespaces=ns)==python_executable and action.findtext("task:Arguments",namespaces=ns).endswith("monitor --interval 0.1")
 assert "$principal=New-ScheduledTaskPrincipal -UserId $ConsoleOperatorIdentity.Account -LogonType Interactive -RunLevel Highest" in script
 assert "$trigger=New-ScheduledTaskTrigger -AtLogOn -User $ConsoleOperatorIdentity.Account" in script
 assert "$taskXml=[xml](Export-ScheduledTask -TaskName 'RalphSharedConsoleLeaseMonitor')" in script
 assert "$task.Principal.UserId" not in script
 assert "$principalNodes[0].SelectSingleNode('task:UserId',$taskNamespaces).InnerText -ne $ConsoleOperatorIdentity.Sid" in script
 assert "$principalNodes[0].SelectSingleNode('task:LogonType',$taskNamespaces).InnerText -ne 'InteractiveToken'" in script
 assert "$principalNodes[0].SelectSingleNode('task:RunLevel',$taskNamespaces).InnerText -ne 'HighestAvailable'" in script
 assert "$logonTriggerNodes[0].SelectSingleNode('task:UserId',$taskNamespaces).InnerText -ne $ConsoleOperatorIdentity.Account" in script
 assert "$execNodes[0].SelectSingleNode('task:Command',$taskNamespaces).InnerText -ne $PythonExe" in script
 assert "$execNodes[0].SelectSingleNode('task:Arguments',$taskNamespaces).InnerText -ne $expectedArguments" in script

def test_windows_installer_pins_a_validated_absolute_python_application_before_task_registration():
 root=pathlib.Path(__file__).parents[2]
 script=(root/"scripts/ninjatrader-console/Install-RalphSharedConsole.ps1").read_text(encoding="utf-8")
 resolver_start=script.index("function Resolve-ValidatedPythonApplication")
 resolver_end=script.index("if([string]::IsNullOrWhiteSpace($ServerConfig))",resolver_start)
 resolver=script[resolver_start:resolver_end]
 assert "Get-Command python.exe -CommandType Application -All -ErrorAction Stop" in resolver
 assert "$PSBoundParameters.ContainsKey('ApplicationCandidates')" in resolver
 assert "foreach($application in $applications)" in resolver
 assert "$application -isnot [System.Management.Automation.ApplicationInfo]" in resolver
 assert "[System.IO.Path]::IsPathRooted($candidatePath)" in resolver
 assert "Get-NonReparseRegularFile -Path $absolutePath -Description 'resolved python.exe application'" in resolver
 assert "$pythonFile.Extension -ine '.exe'" in resolver
 assert "$safeApplications.Count -eq 0" in resolver
 assert "$safeApplications.Count -gt 1" in resolver
 assert "python.exe application is unavailable after safe candidate validation" in resolver
 assert "python.exe application resolution is ambiguous after safe candidate validation" in resolver
 assert "$applications.Count -ne 1" not in resolver
 assert "WindowsIdentity]::GetCurrent().User.Value" in resolver
 resolution=script.index("$PythonExe=Resolve-ValidatedPythonApplication -ExpectedOperatorSid $ConsoleOperatorIdentity.Sid")
 action=script.index("$action=New-ScheduledTaskAction -Execute $PythonExe -Argument $expectedArguments")
 registration=script.index("Register-ScheduledTask -TaskName 'RalphSharedConsoleLeaseMonitor'")
 assert resolution < action < registration
 assert "New-ScheduledTaskAction -Execute 'python.exe'" not in script
 assert "$execNodes[0].SelectSingleNode('task:Command',$taskNamespaces).InnerText -ne $PythonExe" in script
 # A bare action command cannot match the resolved absolute executable contract.
 assert "python.exe" != r"C:\Users\Administrator\AppData\Local\Programs\Python\Python312\python.exe"
 regression=(root/"scripts/__tests__/nt_shared_console_acl_regression.ps1").read_text(encoding="utf-8")
 for case in ("PythonResolverDidNotSelectOnlySafeCandidate","PythonResolverAcceptedMultipleSafeCandidates","PythonResolverAcceptedOnlyZeroLengthAlias"):
  assert case in regression
 assert "ApplicationCandidates @($realPython,$aliasPython)" in regression
 assert "ApplicationCandidates @($realPython,$secondPython)" in regression
 assert "python.exe application resolution is ambiguous after safe candidate validation" in regression
 assert "python.exe application is unavailable after safe candidate validation" in regression

def test_windows_installer_polls_rustdesk_id_readiness_before_power_reconciliation():
 root=pathlib.Path(__file__).parents[2]
 script=(root/"scripts/ninjatrader-console/Install-RalphSharedConsole.ps1").read_text(encoding="utf-8")
 start=script.index("function Get-RustDeskReadyId")
 readiness=script[start:script.index("function Resolve-ConsoleOperator",start)]
 assert "[int]$TimeoutSeconds=60,[int]$PollSeconds=2" in readiness
 assert "$deadline=(Get-Date).AddSeconds($TimeoutSeconds)" in readiness
 assert "while($true)" in readiness and "Start-Sleep -Seconds $PollSeconds" in readiness
 assert "& $Executable --get-id" not in readiness
 assert "$LASTEXITCODE" not in readiness
 for setting in (
  "$startInfo.FileName=$Executable",
  "$startInfo.Arguments='--get-id'",
  "$startInfo.UseShellExecute=$false",
  "$startInfo.RedirectStandardOutput=$true",
  "$startInfo.RedirectStandardError=$true",
  "$startInfo.CreateNoWindow=$true",
 ):
  assert setting in readiness
 assert "[System.Diagnostics.ProcessStartInfo]::new()" in readiness
 assert "[System.Diagnostics.Process]::new()" in readiness
 assert "$process.Start()" in readiness
 assert "$process.StandardOutput.ReadToEndAsync()" in readiness
 assert "$process.StandardError.ReadToEndAsync()" in readiness
 assert "$process.WaitForExit($attemptMilliseconds)" in readiness
 assert "$idExitCode=$process.ExitCode" in readiness
 assert "$process.Dispose()" in readiness
 assert "finally" in readiness
 assert "$idExitCode -eq 0 -and $id -match '^\\d{6,20}$'" in readiness
 assert "return $id" in readiness
 assert "if((Get-Date) -ge $deadline){ break }" in readiness
 assert "Get-Service -Name RustDesk -ErrorAction SilentlyContinue" in readiness
 assert "@(Get-Process -Name RustDesk -ErrorAction SilentlyContinue).Count" in readiness
 assert "RustDesk ID readiness timed out" in readiness
 assert "service state: $serviceState; RustDesk process count: $processCount" in readiness
 assert "last --get-id exit code: $idExitCode" in readiness
 assert "last --get-id attempt failure: $idAttemptFailure" in readiness
 ready_call=script.index("$RustDeskId=Get-RustDeskReadyId -Executable $RustDeskExe")
 power_start=script.index("Invoke-PowerCfg @('/setacvalueindex','SCHEME_CURRENT','SUB_VIDEO','VIDEOIDLE','0')")
 assert ready_call < power_start

def test_windows_installer_enrolls_localservice_application_config_from_operator_profile_with_atomic_rollback():
 root=pathlib.Path(__file__).parents[2]
 script=(root/"scripts/ninjatrader-console/Install-RalphSharedConsole.ps1").read_text(encoding="utf-8")
 assert '$profileKey="HKLM:\\SOFTWARE\\Microsoft\\Windows NT\\CurrentVersion\\ProfileList\\$($ConsoleOperatorIdentity.Sid)"' in script
 assert "Get-ItemPropertyValue -LiteralPath $profileKey -Name ProfileImagePath -ErrorAction Stop" in script
 assert "$operatorRustDeskConfig=Join-Path $operatorProfilePath 'AppData\\Roaming\\RustDesk\\config\\RustDesk2.toml'" in script
 assert "Get-NonReparseRegularFile -Path $operatorRustDeskConfig -Description 'ConsoleOperator RustDesk configuration'" in script
 assert "item.Length -le 0" in script and "[System.IO.FileAttributes]::ReparsePoint" in script
 assert "$localServiceConfigDirectory=Join-Path $env:WINDIR 'ServiceProfiles\\LocalService\\AppData\\Roaming\\RustDesk\\config'" in script
 assert "$localServiceRustDeskConfig=Join-Path $localServiceConfigDirectory 'RustDesk2.toml'" in script
 assert "$serviceConfig=@(& sc.exe qc RustDesk 2>&1)" in script
 assert "$serviceIdentity=$serviceIdentityMatch.Groups[1].Value.Trim()" in script
 assert "$serviceIdentity -notin @('LocalSystem','NT AUTHORITY\\SYSTEM')" in script
 assert "RustDesk service identity must be LocalSystem (NT AUTHORITY\\SYSTEM)" in script
 assert "RustDesk service identity must be NT AUTHORITY\\LocalService" not in script
 assert "ServiceProfiles\\SystemProfile\\AppData\\Roaming\\RustDesk\\config" not in script
 assert "Wait-RustDeskServiceState -ExpectedState 'Stopped'" in script
 assert "function Get-RustDeskConfigDirectChildren([string]$Directory)" in script
 assert "function Set-RustDeskConfigChildrenAcl([string]$Directory,[string]$PreservedRollbackPath=$null)" in script
 children=script[script.index("function Get-RustDeskConfigDirectChildren"):script.index("function Get-RustDeskPublishRegularFile")]
 assert "Get-ChildItem -LiteralPath $Directory -Force -ErrorAction Stop" in children
 assert "-Recurse" not in children
 assert "$child -isnot [System.IO.FileInfo]" in children and "[System.IO.FileAttributes]::ReparsePoint" in children
 assert "throw 'RustDesk LocalService configuration directory contains an unsafe direct child'" in children
 assert "RustDesk.toml" in children and "RustDesk2.toml" in children
 assert "foreach($child in (Get-RustDeskConfigDirectChildren -Directory $Directory))" in children
 assert "Set-RustDeskHardenedAcl -Path $file.FullName -IsDirectory $false" in children
 assert "function Get-RustDeskPublishRegularFile([string]$Path,[string]$Description)" in script
 assert "function Publish-RustDeskConfigAtomically([string]$StagePath,[string]$DestinationPath)" in script
 publisher=script[script.index("function Get-RustDeskPublishRegularFile"):script.index("function Restore-RustDeskConfig")]
 assert "$stageFullPath=[System.IO.Path]::GetFullPath($StagePath)" in publisher
 assert "$destinationFullPath=[System.IO.Path]::GetFullPath($DestinationPath)" in publisher
 assert "[string]::Equals($stageDirectory,$destinationDirectory,[System.StringComparison]::OrdinalIgnoreCase)" in publisher
 assert "Get-RustDeskPublishRegularFile -Path $stageFullPath -Description 'RustDesk staging configuration'" in publisher
 assert '$item.Length -le 0' in publisher
 assert "$destinationItem=Get-Item -LiteralPath $destinationFullPath -Force -ErrorAction Stop" in publisher
 assert "must be absent or a nonreparse regular file" in publisher
 assert "RalphSharedConsoleRustDeskPublishNative" in publisher
 assert "MoveFileEx" in publisher and "MOVEFILE_REPLACE_EXISTING" in publisher and "MOVEFILE_WRITE_THROUGH" in publisher
 assert "Write-Host" not in publisher and "Write-Output" not in publisher and "Marshal.GetLastWin32Error" not in publisher and ".Message" not in publisher
 assert "[System.IO.File]::Replace(" not in script and "[System.IO.File]::Move(" not in script
 assert "Publish-RustDeskConfigAtomically -StagePath $stagePath -DestinationPath $localServiceRustDeskConfig" in script
 assert "Publish-RustDeskConfigAtomically -StagePath $restoreStage -DestinationPath $DestinationPath" in script
 assert "Assert-RustDeskPrivateRelayConfig -Path $localServiceRustDeskConfig" in script
 assert "rs-ny\\.rustdesk\\.com" in script
 assert "Restore-RustDeskConfig -RollbackPath $rollbackPath -ExpectedHash $priorConfigHash" in script
 assert "VerifiedRollbackUnavailableServiceStopped" in script
 assert "New-ScheduledTaskPrincipal -UserId 'NT AUTHORITY\\LocalService'" not in script
 assert "Register-ScheduledTask -TaskName 'RustDesk" not in script
 assert "$configCommandOutput=@(& $RustDeskExe --config $ServerConfig 2>&1)" in script
 assert "$passwordCommandOutput=@(& $RustDeskExe --password $plain 2>&1)" in script
 import_config=script.index("& $RustDeskExe --config $ServerConfig")
 set_password=script.index("& $RustDeskExe --password $plain")
 source_validation=script.index("Get-NonReparseRegularFile -Path $operatorRustDeskConfig")
 stop=script.index("Stop-Service -Name RustDesk -ErrorAction Stop",source_validation)
 stage_and_hashes=script.index("Copy-Item -LiteralPath $operatorRustDeskConfig -Destination $stagePath")
 atomic_publish=script.index("Publish-RustDeskConfigAtomically -StagePath $stagePath -DestinationPath $localServiceRustDeskConfig")
 final_hash=script.index("$finalConfigHash=Get-RequiredFileHash")
 relay_validation=script.index("Assert-RustDeskPrivateRelayConfig -Path $localServiceRustDeskConfig")
 start=script.index("Start-Service -Name RustDesk -ErrorAction Stop", relay_validation)
 ready=script.index("$RustDeskId=Get-RustDeskReadyId -Executable $RustDeskExe")
 assert import_config < set_password < source_validation < stop < stage_and_hashes < atomic_publish < final_hash < relay_validation < start < ready
 config_directory_acl=script.index("$failureStage='ConfigDirectoryAcl'")
 config_children_acl=script.index("$failureStage='ConfigChildrenAcl'")
 direct_child_hardening=script.index("Set-RustDeskConfigChildrenAcl -Directory $localServiceConfigDirectory")
 assert stop < config_directory_acl < config_children_acl < direct_child_hardening < stage_and_hashes < atomic_publish < start
 acl=script[script.index("function New-RustDeskHardenedAcl"):script.index("function Get-RustDeskPublishRegularFile")]
 setter=acl[acl.index("function Set-RustDeskHardenedAcl") :]
 assert "New-RustDeskHardenedAcl -IsDirectory $IsDirectory" in setter
 assert "Get-Acl -LiteralPath $Path" not in setter and "RemoveAccessRuleAll" not in acl
 assert "$system=[System.Security.Principal.SecurityIdentifier]::new('S-1-5-18')" in acl
 assert "$acl.SetOwner($system)" in acl
 assert "$acl.SetAccessRuleProtection($true,$false)" in acl
 assert "[System.Security.AccessControl.DirectorySecurity]::new()" in acl
 assert "[System.Security.AccessControl.FileSecurity]::new()" in acl
 assert "$inheritance=if($IsDirectory){ [System.Security.AccessControl.InheritanceFlags]'ContainerInherit, ObjectInherit' }else{ [System.Security.AccessControl.InheritanceFlags]::None }" in acl
 assert "@('S-1-5-18','S-1-5-32-544')" in acl and "S-1-5-19" not in acl
 password=script.index("& $RustDeskExe --password $plain")
 directory_acl=script.index("$failureStage='ConfigDirectoryAcl'")
 assert password < directory_acl
 for line in script.splitlines():
  if "Write-Host" in line or "Write-Output" in line:
   assert "ServerConfig" not in line and "$plain" not in line and "Hash" not in line and "password" not in line.lower()
 runbook=(root/"docs/NT_SHARED_CONSOLE.md").read_text(encoding="utf-8").lower()
 assert "installation-readiness" in runbook and "installer exit `0` or a rustdesk id alone are not proof" in runbook
 assert "rustdesk windows service must run as **localsystem**" in runbook
 assert "%windir%\\serviceprofiles\\localservice\\appdata\\roaming\\rustdesk\\config\\rustdesk2.toml" in runbook
 assert "localservice does not own the windows service" in runbook
 assert "successful macos direct connection and then a successful forced-relay connection" in runbook
 assert "same recorded windows session" in runbook
def test_windows_acl_regression_exercises_clean_builder_and_password_precedes_directory_acl():
 root=pathlib.Path(__file__).parents[2]
 script=(root/"scripts/ninjatrader-console/Install-RalphSharedConsole.ps1").read_text(encoding="utf-8")
 regression=(root/"scripts/__tests__/nt_shared_console_acl_regression.ps1").read_text(encoding="utf-8")
 assert "function New-RustDeskHardenedAcl" in script
 assert "function Set-RustDeskHardenedAcl" in script
 assert "function Get-RustDeskRollbackSnapshotPreservation([bool]$RollbackSnapshotExistedBeforeInvocation,[bool]$ReplacementAttempted,[bool]$RollbackRestored,[bool]$EnrollmentSucceeded)" in script
 assert "Get-Acl -LiteralPath $Path" not in script[script.index("function Set-RustDeskHardenedAcl"):script.index("function Get-RustDeskPublishRegularFile")]
 assert "New-RustDeskHardenedAcl -IsDirectory $isDirectory" in regression
 assert "Invoke-Expression ($source.Substring($preservationStart,$preservationEnd-$preservationStart))" in regression
 for case in ("PreexistingPreReplacementFailure","NewSnapshotPreReplacementFailure","FullSuccessfulEnrollment","ReplacementFailureRollbackUnavailable"):
  assert case in regression
 assert "Get-RustDeskConfigDirectChildren -Directory $fixtureDirectory" in regression
 assert "Set-RustDeskConfigChildrenAcl -Directory $fixtureDirectory" in regression
 assert "'RustDesk.toml'" in regression and "'RustDesk2.toml'" in regression
 assert "direct directory child was not rejected" in regression
 assert "ReparsePoint" in regression
 assert "AreAccessRulesProtected" in regression and "AreAccessRulesCanonical" in regression
 assert "replacement ACL has $($rules.Count) ACEs; expected exactly two" in regression
 assert "replacement ACL is not owned by SYSTEM" in regression
 assert "S-1-5-19" not in script[script.index("function New-RustDeskHardenedAcl"):script.index("function Get-RustDeskPublishRegularFile")]
 assert "SKIP:" in regression and "PlatformNotSupportedException" in regression
 assert script.index("& $RustDeskExe --password $plain") < script.index("$failureStage='ConfigDirectoryAcl'")

def test_acl_harness_prioritizes_windows_powershell_and_derives_an_absolute_regression_path():
 root=pathlib.Path(__file__).parents[2]
 harness=(root/"scripts/__tests__/nt_shared_console_stub_harness.sh").read_text(encoding="utf-8")
 windows_exe=harness.index("if command -v powershell.exe >/dev/null 2>&1; then")
 windows_shell=harness.index("elif command -v powershell >/dev/null 2>&1; then")
 pwsh=harness.index("elif command -v pwsh >/dev/null 2>&1; then")
 assert windows_exe < windows_shell < pwsh
 assert '"$powershell_runtime" -NoProfile -NonInteractive -File "$repo/scripts/__tests__/nt_shared_console_acl_regression.ps1" -InstallerPath "$win"' in harness
 assert "if [ -n \"$powershell_runtime\" ]; then" in harness
 assert "SKIP: no PowerShell runtime available; Windows ACL regression not executed" in harness
 assert 'repo=$(cd "$(dirname "$0")/../.." && pwd)' in harness
 assert 'python3 - "$win" "$repo" "$work/assert-enrollment-failure.ps1"' in harness
 assert 'python3 - "$win" "$repo" <<\'PY\'' in harness
 assert "repo=pathlib.Path(sys.argv[2])" in harness
 assert "assert repo.is_absolute()" in harness
 assert "regression_path=repo / 'scripts' / '__tests__' / 'nt_shared_console_acl_regression.ps1'" in harness
 assert "assert regression_path.is_absolute()" in harness
 assert "regression_path='scripts/__tests__/nt_shared_console_acl_regression.ps1'" not in harness


def test_windows_installer_rolls_back_after_id_readiness_failure_and_validates_reviewed_relay_only():
 root=pathlib.Path(__file__).parents[2]
 script=(root/"scripts/ninjatrader-console/Install-RalphSharedConsole.ps1").read_text(encoding="utf-8")
 ready=script.index("$RustDeskId=Get-RustDeskReadyId -Executable $RustDeskExe")
 rollback=script.index("$restored=$false",ready)
 assert ready < rollback
 rollback_block=script[rollback:script.index("  } finally",rollback)]
 assert "Stop-RustDeskServiceForRollback" in rollback_block
 assert "Restore-RustDeskConfig -RollbackPath $rollbackPath -ExpectedHash $priorConfigHash" in rollback_block
 assert rollback_block.index("Stop-RustDeskServiceForRollback") < rollback_block.index("Restore-RustDeskConfig -RollbackPath $rollbackPath -ExpectedHash $priorConfigHash")
 assert "Start-Service -Name RustDesk -ErrorAction Stop" in rollback_block
 assert "Wait-RustDeskServiceState -ExpectedState 'Running'" in rollback_block
 assert "no hash-verified prior RustDesk LocalService configuration is available" in rollback_block
 assert "VerifiedRollbackUnavailableServiceStopped" in rollback_block
 assert "$serviceStopped=$false" not in script
 assert "function Get-RustDeskConfigEndpoint([string]$Config,[string]$Setting)" in script
 assert "$PrivateRelayHost='100.92.182.40'" in script
 assert "Get-RustDeskConfigEndpoint -Config $config -Setting 'custom-rendezvous-server'" in script
 assert "Get-RustDeskConfigEndpoint -Config $config -Setting 'relay-server'" in script
 assert "does not target the reviewed private relay" in script
 reviewed_endpoint=re.compile(r"^100\.92\.182\.40(?::(?:[1-9]\d{0,3}|[1-5]\d{4}|6[0-4]\d{3}|65[0-4]\d{2}|655[0-2]\d|6553[0-5]))?$")
 assert reviewed_endpoint.fullmatch("100.92.182.40:65535")
 assert not reviewed_endpoint.fullmatch("203.0.113.7")  # arbitrary public host
 assert not reviewed_endpoint.fullmatch("100.92.182.41")  # wrong private host

def test_windows_installer_safely_recovers_pre_and_post_replacement_failures_without_leaking_diagnostics():
 root=pathlib.Path(__file__).parents[2]
 script=(root/"scripts/ninjatrader-console/Install-RalphSharedConsole.ps1").read_text(encoding="utf-8")
 transaction=script[script.index("$serviceWasStopped=$false"):script.index("  } finally",script.index("$serviceWasStopped=$false"))]
 expected_stages={
  "ServiceStop","ConfigDirectoryCreate","ConfigDirectoryAssert","RollbackSnapshotDiscovery","RollbackSnapshotProvenance","ConfigDirectoryAcl","ConfigChildrenAcl","OriginalConfigPresenceCheck",
  "OriginalConfigHash","RollbackSnapshotCreate","RollbackSnapshotAcl","RollbackSnapshotHash",
  "StagePathCreate","StageCopy","StageAcl","SourceConfigHash","StageConfigHash","StageHashCompare",
  "ReplacementAttempt","FinalDirectoryAcl","FinalFileAcl","FinalConfigHash","RelayValidation","ServiceStart","IdReadiness",
 }
 assert set(re.findall(r"\$failureStage='([A-Za-z]+)'",transaction))==expected_stages
 assert "$replacementAttempted=$false" in transaction
 assert "$rollbackRestored=$false" in transaction
 assert "$rollbackSnapshotExistedBeforeInvocation=$false" in transaction
 assert "$enrollmentSucceeded=$false" in transaction
 assert "$rollbackSnapshotExistedBeforeInvocation=$true" in transaction
 assert "$preserveRollbackSnapshot=$true" in transaction
 assert "$enrollmentSucceeded=$true" in transaction
 replacement=transaction[transaction.index("$failureStage='ReplacementAttempt'"):transaction.index("$failureStage='FinalDirectoryAcl'")]
 assert re.search(r"\$replacementAttempted=\$true\s*\n\s*Publish-RustDeskConfigAtomically -StagePath \$stagePath -DestinationPath \$localServiceRustDeskConfig",replacement)
 assert "[System.IO.File]::Replace(" not in script and "[System.IO.File]::Move(" not in script
 pre_replacement=transaction[transaction.index("if(-not $replacementAttempted)"):transaction.index("$restored=$false")]
 assert "Start-Service -Name RustDesk -ErrorAction Stop" in pre_replacement
 assert "Wait-RustDeskServiceState -ExpectedState 'Running'" in pre_replacement
 assert "Restore-RustDeskConfig" not in pre_replacement
 assert "UnchangedConfigurationServiceRunning" in pre_replacement
 assert "UnchangedConfigurationCouldNotBeRestoredToServiceStopped" in pre_replacement
 post_replacement=transaction[transaction.index("$restored=$false"):]
 assert "Stop-RustDeskServiceForRollback" in post_replacement
 assert "if(-not $hadPriorConfig -or $null -eq $rollbackPath -or $null -eq $priorConfigHash)" in post_replacement
 assert "Restore-RustDeskConfig -RollbackPath $rollbackPath -ExpectedHash $priorConfigHash" in post_replacement
 assert "VerifiedRollbackServiceRunning" in post_replacement
 finally_block=script[script.index("  } finally",script.index("$serviceWasStopped=$false")):script.index("  }\n} 'install or reconcile RustDesk",script.index("$serviceWasStopped=$false"))]
 assert "Get-RustDeskRollbackSnapshotPreservation -RollbackSnapshotExistedBeforeInvocation $rollbackSnapshotExistedBeforeInvocation -ReplacementAttempted $replacementAttempted -RollbackRestored $rollbackRestored -EnrollmentSucceeded $enrollmentSucceeded" in finally_block
 assert "if(-not $preserveRollbackSnapshot -and $null -ne $rollbackPath" in finally_block
 helper=script[script.index("function New-RustDeskEnrollmentFailure"):script.index("function Get-NonReparseRegularFile")]
 assert "[System.InvalidOperationException]::new" in helper
 assert "RuntimeException" not in helper
 assert '"RustDesk enrollment failure stage=$Stage exceptionType=$ExceptionType recovery=$RecoveryDisposition"' in helper
 assert "$failureExceptionType='UnknownException'" in transaction
 assert "if($null -ne $_ -and $null -ne $_.Exception){" in transaction
 assert ".Message" not in transaction and ".Message" not in helper
 assert "throw $enrollmentFailure" not in transaction
 runbook=(root/"docs/NT_SHARED_CONSOLE.md").read_text(encoding="utf-8")
 assert "controlled failure stage, exception type, and recovery disposition" in runbook

def test_shared_console_recovery_wrapper_is_prompt_gated_sanitized_and_non_operational():
 root=pathlib.Path(__file__).parents[2]
 wrapper=root/'scripts/ninjatrader-console/Invoke-RalphSharedConsoleRecovery.ps1'
 docs=root/'docs/NT_SHARED_CONSOLE.md'
 text=wrapper.read_text(encoding='utf-8')
 assert text.count("'SAFE_RECOVERY_WRAPPER_READY'")==1
 assert text.count("'SAFE_RECOVERY_WRAPPER_INPUT_READY'")==1
 assert text.count("'SAFE_RECOVERY_RESULT FAIL:InputReadinessNotConfirmed'")==1
 assert text.count("'SAFE_RECOVERY_RESULT FAIL:PasswordConfirmationMismatch'")==1
 assert text.count("'SAFE_RECOVERY_RESULT PASS'")==1
 ready=text.index('SAFE_RECOVERY_WRAPPER_READY'); acknowledgement=text.index("Read-Host -Prompt 'Type READY")
 input_ready=text.index('SAFE_RECOVERY_WRAPPER_INPUT_READY'); first_secret=text.index('Read-Host -AsSecureString')
 assert ready < acknowledgement < input_ready < first_secret
 assert text.count('Read-Host -AsSecureString')==3
 assert 'function Trim-SurroundingReadinessArtifacts([string]$Acknowledgement)' in text
 assert 'Normalize-ReadinessAcknowledgement' not in text
 assert 'NormalizationForm' not in text and '.Normalize(' not in text
 assert 'function Get-UnicodeScalarLength([string]$Value,[int]$Index)' in text
 assert 'function Get-PreviousUnicodeScalarIndex([string]$Value,[int]$EndIndex)' in text
 assert '[char]::IsHighSurrogate($Value[$Index])' in text
 assert '[char]::IsLowSurrogate($Value[$index])' in text
 assert 'function Test-SurroundingReadinessCharacter([string]$Value,[int]$Index)' in text
 assert '[char]::IsWhiteSpace($Value[$Index])' in text
 assert '[System.Globalization.CharUnicodeInfo]::GetUnicodeCategory($Value,$Index) -eq [System.Globalization.UnicodeCategory]::Format' in text
 assert '$trimmedAcknowledgement=Trim-SurroundingReadinessArtifacts -Acknowledgement $acknowledgement' in text
 assert "if($trimmedAcknowledgement -cne 'READY')" in text
 assert '.Trim(' not in text
 assert 'Write-RecoveryMarker $acknowledgement' not in text and 'Write-RecoveryMarker $trimmedAcknowledgement' not in text
 mismatch=text.index("if(-not [string]::Equals($replacementPlaintext, $confirmationPlaintext, [System.StringComparison]::Ordinal))")
 invoke=text.index('& $installerPath -ConsoleOperator')
 assert mismatch < invoke and text.count('& $installerPath -ConsoleOperator')==1
 assert "-ConsoleOperator 'NINJATRADER-JDR\\Administrator'" in text
 assert '-UnattendedPassword $installerPassword -ServerConfig $relayPlaintext *> $null' in text
 installer_call=text.index('& $installerPath -ConsoleOperator')
 invocation_result=text.index('$installerInvocationSucceeded = $?',installer_call)
 installer_result=text.index('$installerExitCode = $LASTEXITCODE',invocation_result)
 result_gate=text.index('if($installerInvocationSucceeded -and ($null -eq $installerExitCode -or $installerExitCode -eq 0))',installer_result)
 assert installer_call < invocation_result < installer_result < result_gate
 assert text.count('$installerInvocationSucceeded = $?')==1
 assert text.count('$installerExitCode = $LASTEXITCODE')==1
 assert "'SAFE_RECOVERY_RESULT FAIL:InstallerReturnedFailure'" in text
 assert 'FAIL:InstallerReturnedFailure code=' not in text
 assert 'FAIL:InstallerReturnedFailure path=' not in text
 assert 'FAIL:InstallerReturnedFailure message=' not in text
 assert "'^RustDesk enrollment failure stage=(?<stage>('" in text
 assert 'ServiceStop|ConfigDirectoryCreate' in text and 'VerifiedRollbackServiceRunning' in text
 assert 'exceptionType=(?<exceptionType>[A-Za-z][A-Za-z0-9_]{0,127})' in text
 reviewed=re.compile(r'^RustDesk enrollment failure stage=(?:ServiceStop|ConfigDirectoryCreate) exceptionType=[A-Za-z][A-Za-z0-9_]{0,127} recovery=(?:UnchangedConfigurationServiceRunning|VerifiedRollbackServiceRunning)$')
 assert reviewed.fullmatch('RustDesk enrollment failure stage=ServiceStop exceptionType=InvalidOperationException recovery=VerifiedRollbackServiceRunning')
 assert not reviewed.fullmatch('RustDesk enrollment failure stage=Unexpected exceptionType=InvalidOperationException recovery=VerifiedRollbackServiceRunning')
 assert not reviewed.fullmatch('RustDesk enrollment failure stage=ServiceStop exceptionType=InvalidOperationException recovery=VerifiedRollbackServiceRunning arbitrary-value')
 assert 'Write-SanitizedInstallerFailure -Exception $_.Exception' in text
 assert 'Write-RecoveryMarker ("SAFE_RECOVERY_RESULT FAIL:InstallerFailure exceptionType={0}" -f $safeType)' in text
 assert 'Original arbitrary' not in text and 'Write-RecoveryMarker $message' not in text
 for name in ('replacementPlaintext','confirmationPlaintext','relayPlaintext'):
  assert text.count(f'${name} = $null')>=2
 assert 'foreach($secureValue in @($replacementSecret, $confirmationSecret, $encryptedRelaySecret, $installerPassword))' in text
 assert '$secureValue.Dispose()' in text
 assert '[System.GC]::Collect()' in text and '[System.GC]::WaitForPendingFinalizers()' in text
 for forbidden in ('tscon','restart-computer','stop-computer','shutdown','reboot','stop-service','start-service','restart-service','set-service','sc.exe','set-itemproperty','register-scheduledtask','rustdesk.exe','clipboard'):
  assert forbidden not in text.lower()
 runbook=docs.read_text(encoding='utf-8')
 assert '& \\Users\\Administrator\\RalphSharedConsole\\Invoke-RalphSharedConsoleRecovery.ps1' in runbook
 assert 'known **C:** elevated PowerShell context' in runbook
 assert '`SAFE_RECOVERY_WRAPPER_READY`' in runbook and '`SAFE_RECOVERY_WRAPPER_INPUT_READY`' in runbook
 assert 'visible literal non-secret value `READY`' in runbook
 assert 'Unicode FormKC compatibility normalization' not in runbook
 assert 'only surrounding Unicode whitespace or format-control characters' in runbook
 assert 'exactly case-sensitive ASCII `READY`' in runbook
 assert 'fullwidth, mixed compatibility-glyph, punctuation, extra-text, and internal-control inputs are rejected.' in runbook
 assert 'compatible glyphs may normalize to `READY`' not in runbook
 assert 'no secrets may be entered before that marker' in runbook
 assert 'before any direct Keychain typing' in runbook
 assert 'only if the final marker is exactly `SAFE_RECOVERY_RESULT PASS`' in runbook
 assert 'mandatory SHA-256 parity of the committed installer and wrapper across Mac, jump, and Windows' in runbook
 assert 'wrapper does not replace that three-hop provenance check' in runbook
 assert 'Do not print or record hashes.' in runbook
 assert 'delete the exposed old Keychain entry' in runbook
 assert 'rotate through a separate safe process' in runbook

def test_rustdesk_rollback_recovery_is_nonsecret_fixed_target_and_has_a_windows_fixture_regression():
 root=pathlib.Path(__file__).parents[2]
 recovery=(root/'scripts/ninjatrader-console/Invoke-RustDeskRollbackRecovery.ps1').read_text(encoding='utf-8')
 regression=(root/'scripts/__tests__/nt_rustdesk_rollback_recovery_regression.ps1').read_text(encoding='utf-8')
 harness=(root/'scripts/__tests__/nt_shared_console_stub_harness.sh').read_text(encoding='utf-8')
 installer=(root/'scripts/ninjatrader-console/Install-RalphSharedConsole.ps1').read_text(encoding='utf-8')
 assert 'param()' in recovery
 assert "$configDirectory=Join-Path $env:WINDIR 'ServiceProfiles\\LocalService\\AppData\\Roaming\\RustDesk\\config'" in recovery
 assert "'RustDesk2.toml'" in recovery and "'^\\.RustDesk2\\.toml\\.rollback-[0-9a-f]{32}$'" in recovery
 assert 'Get-RecoveryRegularFile' in recovery and 'Assert-RecoveryDirectory' in recovery
 assert '[System.IO.File]::Replace(' not in recovery
 assert 'Copy-Item -LiteralPath $snapshot.FullName -Destination $stagePath' in recovery
 assert 'RalphRustDeskRecoveryNative' in recovery
 assert 'RalphSharedConsoleRustDeskPublishNative' in installer
 assert 'RalphRustDeskRecoveryNative' not in installer
 assert 'MoveFileEx' in recovery and 'MOVEFILE_REPLACE_EXISTING' in recovery and 'MOVEFILE_WRITE_THROUGH' in recovery
 assert 'Remove-Item -LiteralPath $destinationPath' not in recovery
 assert 'Move-Item -LiteralPath $stagePath -Destination $destinationPath' not in recovery
 assert 'SnapshotAnchorMismatch' not in recovery
 assert 'function Assert-InstallerRollbackSnapshotProvenance([string]$Path)' in recovery
 assert 'AreAccessRulesProtected' in recovery and 'AreAccessRulesCanonical' in recovery
 assert "@('S-1-5-18','S-1-5-32-544')" in recovery
 assert "GetOwner([System.Security.Principal.SecurityIdentifier]).Value -cne $system.Value" in recovery
 assert "S-1-5-19" not in recovery
 assert 'SnapshotProvenanceRejected' in recovery
 assert 'function Get-RecoveryDirectChildren([string]$Directory)' in recovery
 assert 'function New-RecoveryHardenedAcl([bool]$IsDirectory)' in recovery
 assert 'function Set-RecoveryConfigAcl([string]$Path)' in recovery
 recovery_acl=recovery[recovery.index('function Get-RecoveryDirectChildren'):recovery.index('function Set-RecoveryStageAcl')]
 assert 'Get-ChildItem -LiteralPath $Directory -Force -ErrorAction Stop' in recovery_acl
 assert '-Recurse' not in recovery_acl
 assert '$child -isnot [System.IO.FileInfo]' in recovery_acl and '[System.IO.FileAttributes]::ReparsePoint' in recovery_acl
 assert '[System.Security.AccessControl.DirectorySecurity]::new()' in recovery_acl
 assert '[System.Security.AccessControl.FileSecurity]::new()' in recovery_acl
 assert '$acl.SetOwner($system)' in recovery_acl and '$acl.SetAccessRuleProtection($true,$false)' in recovery_acl
 assert "@('S-1-5-18','S-1-5-32-544')" in recovery_acl
 assert 'Set-Acl -LiteralPath $directory.FullName' in recovery_acl
 assert 'Set-Acl -LiteralPath $current.FullName' in recovery_acl
 assert '$productionDirectoryAcl={ param($Path) Set-RecoveryConfigAcl -Path $Path }' in recovery
 assert 'RecoveryBoundaryAclDoesNotHaveExactlyTwoAces' in regression
 assert 'RecoveryDirectDirectoryWasAccepted' in regression and 'RecoveryDirectReparseWasAccepted' in regression
 assert "'RustDesk.toml'" in regression and 'unrelated-direct-config.toml' in regression
 assert '$productionSnapshotProvenance={ param($Path) Assert-InstallerRollbackSnapshotProvenance -Path $Path }' in recovery
 assert '-AssertSnapshotProvenance $productionSnapshotProvenance' in recovery
 assert '$snapshotVerified=$true' in recovery
 assert recovery.index('$snapshotVerified=$true') < recovery.index('& $SetDirectoryAcl $ConfigDirectory')
 stage_hash_check=recovery.index("if((Get-RecoveryHash -Path $stagePath) -cne $snapshotHash)")
 publish=recovery.index('& $AtomicPublish $stagePath $destinationPath')
 destination_hash_check=recovery.rindex("if((Get-RecoveryHash -Path $destinationPath) -cne $snapshotHash)")
 service_start=recovery.index('& $ServiceAdapter.Start')
 assert stage_hash_check < publish < destination_hash_check < service_start
 assert 'Remove-StaleRecoveryStages' in recovery
 assert "$entryStatus=& $ServiceAdapter.GetStatus" in recovery and "if($entryStatus -cne 'Stopped')" in recovery
 assert '& $ServiceAdapter.Start' in recovery and "$startStatus=& $ServiceAdapter.GetStatus" in recovery and "$serviceRunning=($startStatus -ceq 'Running')" in recovery
 assert "try { & $ServiceAdapter.Stop } catch { }" in recovery
 assert '$stopAttemptFailed' not in recovery
 assert '$finalStatus=& $ServiceAdapter.GetStatus' in recovery
 assert 'snapshotHashVerified={1} destinationVerified={2} serviceRunning={3}' in recovery
 assert '[scriptblock]$AssertSnapshotProvenance,[scriptblock]$SetDirectoryAcl,[scriptblock]$SetStageAcl,[scriptblock]$AtomicPublish' in recovery
 assert "FailureCode='ServiceNotStopped'" in recovery
 assert "'InternalFailure'" in recovery and 'Get-RecoveryFailureCode' in recovery
 assert '$maximumExceptions=16' in recovery
 assert '[object]::ReferenceEquals($seenException,$current)' in recovery
 assert '$current.InnerException' in recovery and '$current.ErrorRecord' in recovery
 assert recovery.index('$destination=Get-RecoveryRegularFile -Path $destinationPath') < recovery.index('$snapshot=Get-InstallerRollbackSnapshot -ConfigDirectory $ConfigDirectory')
 assert 'serviceStopped={4}' in recovery
 assert 'Set-RecoveryStageAcl' in recovery
 assert 'ancestor protection' not in recovery.lower()
 for forbidden in ('ServerConfig','password','clipboard','session-transfer','reboot','logoff','trading'):
  assert forbidden.lower() not in recovery.lower()
 assert 'RecoveryUsesFileReplace' in regression and 'RecoveryCanExposeRawContent' in regression
 assert 'fixture-rollback-A' in regression and 'fixture-attempted-replacement-B' in regression
 assert 'ServiceStartedBeforeSnapshotDestinationEquality' in regression
 assert 'SnapshotProvenanceWasNotRefused' in regression and 'SnapshotProvenanceMutatedBeforeRejection' in regression
 assert 'MultiSnapshotWasNotRefused' in regression and 'ServiceNotStoppedHadSideEffect' in regression
 assert 'RuntimeWrappedSentinelWasNotClassified' in regression
 assert 'RecoveryFailureUnwrapSafetyMissing' in regression
 assert "'FAIL:UnsafeObject'" in regression and 'MissingDestinationMutatedBeforeAnchor' in regression
 assert 'StartFailureDidNotEndVerifiedStopped' in regression
 assert 'StageHashMismatchWasNotRefused' in regression and 'DestinationHashMismatchWasNotRefused' in regression
 assert "$env:OS -eq 'Windows_NT'" in regression
 assert 'InstallerUsesLegacyFilePublication' in regression
 assert 'RestoreDoesNotUseAtomicPublisher' in regression and 'PrimaryDoesNotMarkThenUseAtomicPublisher' in regression
 assert 'Invoke-Expression ($installerSource.Substring($publisherStart,$restoreStart-$publisherStart))' in regression
 assert 'Publish-RustDeskConfigAtomically -StagePath $installerStage -DestinationPath $installerDestination' in regression
 assert 'InstallerPublishDidNotRemoveStage' in regression and 'InstallerPublishDestinationHashMismatch' in regression
 assert 'nt_rustdesk_rollback_recovery_regression.ps1' in harness
 assert harness.index('if command -v powershell.exe >/dev/null 2>&1; then') < harness.index('elif command -v powershell >/dev/null 2>&1; then') < harness.index('elif command -v pwsh >/dev/null 2>&1; then')
 assert installer.index('& $RustDeskExe --password $plain') < installer.index("$failureStage='ReplacementAttempt'")


def test_acl_repair_is_fixed_target_sanitized_and_fail_closed():
 root=pathlib.Path(__file__).parents[2]
 repair=(root/'scripts/ninjatrader-console/Repair-RalphSharedConsoleAcl.ps1').read_text(encoding='utf-8')
 assert '[CmdletBinding()]\nparam()' in repair
 assert "$configDirectory=Join-Path $env:WINDIR 'ServiceProfiles\\LocalService\\AppData\\Roaming\\RustDesk\\config'" in repair
 assert "'RustDesk.toml'" in repair and "'RustDesk2.toml'" in repair
 assert 'Assert-RepairElevatedAdministrator' in repair and 'Assert-RepairRustDeskLocalSystem' in repair
 assert 'Get-CimInstance -ClassName Win32_Service' in repair
 assert '$after.Status -cne $before.Status -or $after.ProcessId -ne $before.ProcessId' in repair
 for forbidden in ('Get-Content','ReadAllText','Get-FileHash','Start-Service','Stop-Service','Restart-Service','Set-Service','Remove-Item -Recurse','ServerConfig','password'):
  assert forbidden not in repair
 assert "'S-1-5-19'" in repair and "if($sid -eq 'S-1-5-19'" in repair
 assert "@('S-1-5-18','S-1-5-32-544')" in repair
 assert 'AreAccessRulesProtected' in repair and 'AreAccessRulesCanonical' in repair
 assert "Test-RecognizedTransientArtifact" in repair and "(?:stage|restore|recovery-stage)" in repair
 assert "Get-RepairRollbackSnapshots" in repair and "RollbackSnapshotAmbiguous" in repair and "RollbackSnapshotProvenanceRejected" in repair
 assert "Test-RepairHardenedRollbackSnapshot" in repair and "if($null -ne $preservedRollbackPath" in repair
 assert 'Get-RepairDirectChildren' in repair and "throw 'UnsafeChild'" in repair
 assert "SAFE_RUSTDESK_ACL_REPAIR PASS" in repair and "SAFE_RUSTDESK_ACL_REPAIR FAIL:{0}" in repair
 assert 'Write-Host' not in repair and 'Write-Output' not in repair and '.Message' not in repair


def test_installer_snapshot_identity_task_and_disposition_contracts_are_fail_closed():
 root=pathlib.Path(__file__).parents[2]
 installer=(root/'scripts/ninjatrader-console/Install-RalphSharedConsole.ps1').read_text(encoding='utf-8')
 recovery=(root/'scripts/ninjatrader-console/Invoke-RalphSharedConsoleRecovery.ps1').read_text(encoding='utf-8')
 standalone=(root/'scripts/ninjatrader-console/Invoke-RustDeskRollbackRecovery.ps1').read_text(encoding='utf-8')
 assert "[System.Security.Principal.NTAccount]::new('NINJATRADER-JDR\\Administrator')" in installer
 assert "$sid.Value -cne $canonicalSid.Value" in installer
 assert "WindowsIdentity]::GetCurrent().User.Value" in installer
 assert installer.index("$currentIdentity=") < installer.index("& $RustDeskExe --config $ServerConfig") < installer.index("& $RustDeskExe --password $plain")
 assert "Get-RustDeskRollbackSnapshots -Directory $localServiceConfigDirectory" in installer
 assert installer.index("$failureStage='RollbackSnapshotDiscovery'") < installer.index("$failureStage='ConfigDirectoryAcl'")
 assert "Test-RustDeskHardenedFileAcl -Path $rollbackPath" in installer
 assert "Set-RustDeskConfigChildrenAcl -Directory $localServiceConfigDirectory -PreservedRollbackPath $rollbackPath" in installer
 assert "VerifiedRollbackServiceStopUnconfirmed" in installer
 assert "Start-ScheduledTask -TaskName 'RalphSharedConsoleLeaseMonitor'" in installer
 assert "$monitorDeadline=(Get-Date).AddSeconds(30)" in installer and "$monitorTask.State.ToString() -eq 'Running'" in installer
 assert "ServiceIdentityRejected" in standalone and "function Assert-RecoveryRustDeskLocalSystem" in standalone
 assert standalone.index("Assert-RecoveryRustDeskLocalSystem") < standalone.index("Invoke-RustDeskRollbackRecoveryTransaction -ConfigDirectory $configDirectory")
 stages=set(re.findall(r"\$failureStage='([A-Za-z]+)'",installer))
 dispositions=set(re.findall(r"-RecoveryDisposition '([A-Za-z]+)'",installer))
 stage_list=re.search(r"\$stages = '([^']+)'",recovery).group(1).split('|')
 disposition_list=re.search(r"\$recoveries = '([^']+)'",recovery).group(1).split('|')
 assert stages <= set(stage_list)
 assert dispositions <= set(disposition_list)

def test_recorder_requires_valid_compiled_secret_detectors(tmp_path):
 lease=store(tmp_path/"lease",Probe())
 for patterns in ((),"token=",[""],["   "],[r"("],["token=",None],None):
  with pytest.raises(RecordingError):ComputerUseRecorder(tmp_path/str(len(str(patterns))),lease,Capture(),patterns)
 recorder=ComputerUseRecorder(tmp_path/"valid",lease,Capture(),[r"token=abc"])
 assert len(recorder.patterns)==1 and recorder.patterns[0].search("TOKEN=ABC")
def test_mandatory_session_blocks_lifecycle_bypass_and_unsafe_actions(tmp_path):
 source=pathlib.Path(nt_ui_lease.__file__).read_text()
 cli_choices=source[source.index('parser.add_argument("command"'):source.index('parser.add_argument("--interval"')]
 assert "agent-acquire" not in cli_choices and '"heartbeat"' not in cli_choices and '"release"' not in cli_choices
 r,_,_=active(tmp_path/"bypass")
 for operation in (lambda:r.start("i","s"),lambda:r.assert_safe({}),lambda:r.finalize({})):
  with pytest.raises(RecordingError,match="mandatory Computer Use session broker required"):operation()
 actions=[];r,_,p=active(tmp_path/"action")
 with pytest.raises(RecordingError):
  with r.session("i","action",artifacts(tmp_path/"action-artifacts"),True,heartbeat_interval=.05) as session:
   assert r.capture_backend.calls==["start"]
   session.action(lambda:actions.append("safe"))
   p.human=True
   session.action(lambda:actions.append("unsafe"))
 assert actions==["safe"]
 evidence=json.loads((r.root/"action.evidence.json").read_text())
 assert evidence["scrub_verdict"]=="not_clean"

def test_capture_negative_start_health_empty_and_bounded_heartbeat(tmp_path):
 for c in (Capture(False),Capture(alive=False)):
  r,_,_=active(tmp_path/str(id(c)),c)
  with pytest.raises(RecordingError):
   with r.session("i","s",artifacts(tmp_path/("artifacts-"+str(id(c)))),True,heartbeat_interval=.05):pass
 r,_,_=active(tmp_path/"empty",Capture(payload=b""))
 with pytest.raises(RecordingError):
  with r.session("i","empty",artifacts(tmp_path/"empty-artifacts"),True,heartbeat_interval=.05):pass
 r,lease,_=active(tmp_path/"heartbeat");calls=[];heartbeat=lease.heartbeat
 def counted(generation):calls.append(generation);return heartbeat(generation)
 lease.heartbeat=counted
 with r.session("i","heartbeat",artifacts(tmp_path/"heartbeat-artifacts"),True,heartbeat_interval=.05):time.sleep(.13)
 assert len(calls)>=2
 r,_,_=active(tmp_path/"dead");capture=r.capture_backend
 with pytest.raises(RecordingError):
  with r.session("i","dead",artifacts(tmp_path/"dead-artifacts"),True,heartbeat_interval=.05) as session:
   capture.handles[-1].alive=False
   session.action(lambda:pytest.fail("dead capture allowed UI action"))
def test_recording_scrub_evidence_and_retention_recordings(tmp_path):
 r,_,_=active(tmp_path); session=r.session("incident","session",artifacts(tmp_path),True,heartbeat_interval=.05);session.__enter__();assert session.action(lambda:"synthetic-ui-action")=="synthetic-ui-action"
 clean=session.finish(); assert clean["scrub_verdict"]=="clean" and len(clean["recording_sha256"])==64
 key=(r.root/"evidence-hmac.key").read_bytes(); changed=dict(clean); sig=changed.pop("evidence_hmac_sha256");changed["host"]="changed";assert not hmac.compare_digest(sig,hmac.new(key,json.dumps(changed,sort_keys=True,separators=(",",":")).encode(),hashlib.sha256).hexdigest())
 r,_,_=active(tmp_path/"bad")
 with pytest.raises(RecordingError) as error:
  with r.session("i","bad",artifacts(tmp_path/"bad-artifacts",True),True,heartbeat_interval=.05):pass
 assert error.value.evidence["scrub_verdict"]=="not_clean" and (r.root/"bad.evidence.json").exists()
 r,_,_=active(tmp_path/"missing")
 with pytest.raises(RecordingError):
  with r.session("i","m",{},False,heartbeat_interval=.05):pass
 r,_,_=active(tmp_path/"empty-coverage");empty=artifacts(tmp_path/"empty-coverage-artifacts");empty["ocr_text"][0].write_text("")
 with pytest.raises(RecordingError) as empty_error:
  with r.session("i","empty-coverage",empty,True,heartbeat_interval=.05):pass
 assert empty_error.value.evidence["scrub_verdict"]=="not_clean"
 old=r.recordings/"old.capture";old.write_text("x");os.utime(old,(0,0)); boundary=r.recordings/"boundary.capture";boundary.write_text("x");os.utime(boundary,(1,1))
 outside=tmp_path/"outside";outside.write_text("keep");link=r.recordings/"link";link.symlink_to(outside)
 removed=r.prune(now=RETENTION_DAYS*86400+1);assert "recordings/old.capture" in removed and boundary.exists() and outside.exists() and link.exists()

def test_with_session_exposes_written_clean_and_not_clean_evidence(tmp_path):
 r,_,_=active(tmp_path/"clean")
 with r.session("incident","clean",artifacts(tmp_path/"clean-artifacts"),True,heartbeat_interval=.05) as session:
  assert session.action(lambda:"synthetic-ui-action")=="synthetic-ui-action"
 assert session.evidence["scrub_verdict"]=="clean" and len(session.evidence["recording_sha256"])==64
 assert len(session.evidence["evidence_hmac_sha256"])==64 and "evidence-hmac.key" not in session.evidence
 r,_,_=active(tmp_path/"not-clean")
 session=r.session("incident","not-clean",artifacts(tmp_path/"not-clean-artifacts",True),True,heartbeat_interval=.05)
 with pytest.raises(RecordingError) as error:
  with session: pass
 assert session.evidence is error.value.evidence and session.evidence["scrub_verdict"]=="not_clean"
 assert len(session.evidence["recording_sha256"])==64 and len(session.evidence["evidence_hmac_sha256"])==64 and "evidence-hmac.key" not in session.evidence

def test_heartbeat_start_failure_stops_capture_and_releases_lease(tmp_path,monkeypatch):
 class StartFailsThread:
  def __init__(self,*args,**kwargs): pass
  def start(self): raise RuntimeError("synthetic thread start failure")
 monkeypatch.setattr(record_computer_use.threading,"Thread",StartFailsThread)
 r,lease,_=active(tmp_path)
 session=r.session("incident","thread-start",artifacts(tmp_path/"artifacts"),True,heartbeat_interval=.05)
 with pytest.raises(RuntimeError,match="synthetic thread start failure"): session.__enter__()
 assert r.capture_backend.handles[-1].stopped and lease.status()["state"]==FREE

def test_finish_skips_unstarted_join_and_finalizes_after_join_failure(tmp_path,monkeypatch):
 class SyntheticThread:
  def __init__(self,*args,**kwargs): self.started=False; self.join_calls=0
  def start(self): self.started=True
  def join(self,timeout):
   self.join_calls+=1
   if self.started: raise RuntimeError("synthetic join failure")
   pytest.fail("finish joined an unstarted heartbeat")
  def is_alive(self): return False
 monkeypatch.setattr(record_computer_use.threading,"Thread",SyntheticThread)
 r,lease,_=active(tmp_path)
 session=r.session("incident","join-failure",artifacts(tmp_path/"artifacts"),True,heartbeat_interval=.05)
 with pytest.raises(RecordingError) as error:
  with session: pass
 assert session._thread.join_calls==1 and session.evidence is error.value.evidence
 assert session.evidence["scrub_verdict"]=="not_clean" and lease.status()["state"]==FREE
 # A session with a constructed-but-unstarted heartbeat must finalize without
 # calling join, preserving the same cleanup guarantee.
 r,lease,_=active(tmp_path/"unstarted")
 session=r.session("incident","unstarted",artifacts(tmp_path/"unstarted-artifacts"),True,heartbeat_interval=.05)
 session.__enter__(); session._thread_started=False
 assert session.finish()["scrub_verdict"]=="clean" and session._thread.join_calls==0 and lease.status()["state"]==FREE
