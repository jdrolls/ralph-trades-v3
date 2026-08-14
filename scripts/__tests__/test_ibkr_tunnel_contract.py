"""Linux-runnable contracts for the hardened loopback-only IBKR SSH tunnel."""
from __future__ import annotations

from pathlib import Path
import re

import pytest

_PS1 = Path(__file__).resolve().parents[1] / "ninjatrader-ibkr" / "Install-RalphIbkrTunnel.ps1"
if not _PS1.exists():
    pytest.skip("Install-RalphIbkrTunnel.ps1 not present", allow_module_level=True)
_PS = _PS1.read_text(encoding="utf-8")


def test_source_is_ascii_for_windows_powershell_51():
    source = _PS1.read_text(encoding="utf-8")
    assert source.isascii()


def test_public_key_path_matches_ssh_keygen_output_and_cannot_be_empty():
    assert '$PublicKeyPath = "$PrivateKeyPath.pub"' in _PS
    dedicated = function_body("Get-DedicatedKey")
    public = function_body("Get-PublicKey")
    assert "$sshKeygen -y -f $PrivateKeyPath" in dedicated
    assert "PUBLIC_KEY_RECOVERED" in dedicated
    assert "Dedicated public key is missing" in public
    assert "Dedicated public key is empty" in public


def function_body(name: str) -> str:
    match = re.search(rf"^function {re.escape(name)}(?:\(|\s*\{{)", _PS, re.MULTILINE)
    assert match is not None, f"function {name} was not found"
    start = match.start()
    following = _PS.find("\nfunction ", start + 1)
    return _PS[start:] if following == -1 else _PS[start:following]


def test_forward_and_both_bind_parameters_are_exact_loopback():
    body = function_body("Get-TunnelSshArgs")
    assert "[ValidatePattern('^127\\.0\\.0\\.1$')][string]$LocalBindAddress" in _PS
    assert "[ValidatePattern('^127\\.0\\.0\\.1$')][string]$RemoteBindAddress" in _PS
    assert "'-L', \"${LocalBindAddress}:${LocalPort}:${RemoteBindAddress}:${RemotePort}\"" in body
    assert "${LocalBindAddress}:${LocalPort}:${RemoteHost}:${RemotePort}" not in body
    assert "0.0.0.0" not in body


def test_hardened_empty_config_is_reset_on_install_and_verified_before_ssh_use():
    install = function_body("Invoke-Install")
    initialize = function_body("Initialize-SshConfig")
    config = function_body("Assert-SshConfig")
    assert "function Assert-SshConfigFileType" in _PS
    assert "[System.IO.File]::WriteAllBytes($SshConfigPath, [byte[]]@())" in initialize
    assert "Assert-SshConfigFileType" in config
    assert "$item.Length -ne 0" in config
    assert "Initialize-SshConfig" in install
    assert install.index("Initialize-SshConfig") < install.index("Test-SshAuthorization")
    assert "Assert-SshConfig" in function_body("Test-SshAuthorization")
    assert "Assert-SshConfig" in function_body("Invoke-Supervise")
    assert "Assert-SshConfig" in function_body("Invoke-Verify")
    assert "'-F', $SshConfigPath" in function_body("Get-TunnelSshArgs")


def test_managed_listener_fails_closed_for_wildcards_foreign_owners_and_state_mismatch():
    listener = function_body("Test-LocalListener")
    managed = function_body("Test-ManagedTunnelListener")
    verify = function_body("Invoke-Verify")
    supervisor = function_body("Invoke-Supervise")
    assert "Get-NetTCPConnection -State Listen -LocalPort $Port" in listener
    assert "$listeners.Count -ne 1" in listener
    assert "$listener.LocalAddress -ne $LocalBindAddress" in listener
    assert "$listener.OwningProcess -ne $ExpectedOwningProcess" in listener
    assert "Get-Process -Id $listener.OwningProcess" in listener
    assert "GetFileName($owner.Path) -ine 'ssh.exe'" in listener
    # Verify must prove a supervisor-written state record, exact listener PID,
    # and the ssh command-line contract rather than merely an ssh.exe listener.
    assert "Test-ManagedTunnelListener" in verify
    assert "Test-LocalListener -RequireSshOwner" not in verify
    assert "Get-Content -LiteralPath $TunnelListenerStatePath -Raw | ConvertFrom-Json" in managed
    assert "Test-LocalListener -ExpectedOwningProcess ([int]$state.ssh_pid)" in managed
    assert "Get-CimInstance Win32_Process -Filter" in managed
    assert "ProcessId = $([int]$state.supervisor_pid)" in managed
    assert "'-File' $ScriptPath" in managed
    assert "'-Mode' 'supervise'" in managed
    for expected in ("'-F' $SshConfigPath", "'-i' $PrivateKeyPath", "'-L' $forward", "$TunnelTarget"):
        assert expected in managed
    assert "[int]$state.supervisor_pid -le 0" in managed
    # Supervisor's startup proof remains a direct child-PID listener check.
    assert "Test-LocalListener -ExpectedOwningProcess $activeSshProcess.Id" in supervisor


def test_auth_probe_waits_past_connect_timeout_and_proves_its_own_temp_listener():
    probe = function_body("Test-SshAuthorization")
    assert "Get-TemporaryLoopbackPort" in probe
    assert "${LocalBindAddress}:${probePort}:${RemoteBindAddress}:${RemotePort}" in probe
    assert "AddSeconds($ConnectTimeoutSeconds + 2)" in probe
    assert "Test-LocalListener -Port $probePort -ExpectedOwningProcess $process.Id" in probe
    assert "$process.Kill()" in probe
    assert "WaitForExit(3000)" not in probe
    assert "return $true" in probe and "if ($proof.up)" in probe


def test_task_uses_script_scope_path_restarts_and_install_proves_started_listener():
    register = function_body("Register-TunnelTask")
    install = function_body("Invoke-Install")
    assert "$ScriptPath = $PSCommandPath" in _PS
    assert "$MyInvocation.MyCommand.Path" not in _PS
    assert "Get-SystemTaskArguments $ScriptPath" in register
    assert "AtStartup" in register and "MultipleInstances = 'IgnoreNew'" in register
    assert "RestartCount" in register and "RestartInterval" in register
    assert install.index("Register-TunnelTask") < install.index("Start-TunnelTaskAndWait")
    assert "Start-ScheduledTask -TaskName $TaskName" in function_body("Start-TunnelTaskAndWait")
    assert "did not appear within $ListenerWaitSeconds" in function_body("Start-TunnelTaskAndWait")


def test_supervision_uses_nonstale_mutex_and_recovers_abandoned_owner():
    supervisor = function_body("Invoke-Supervise")
    assert "System.Threading.Mutex" in supervisor
    assert "WaitOne(0)" in supervisor
    assert "AbandonedMutexException" in supervisor
    assert "ReleaseMutex" in supervisor and "Dispose()" in supervisor
    assert "supervise.lock" not in _PS


def test_supervisor_writes_and_clears_a_managed_listener_state_record():
    write_state = function_body("Write-ManagedTunnelListener")
    clear_state = function_body("Clear-ManagedTunnelListener")
    supervisor = function_body("Invoke-Supervise")
    start = function_body("Start-TunnelTaskAndWait")
    verify = function_body("Invoke-Verify")
    assert "$TunnelListenerStatePath = Join-Path $StateDirectory 'managed_tunnel_listener.json'" in _PS
    assert "Write-AtomicStateJson" in write_state
    for field in ("status = 'active'", "ssh_pid = $Process.Id", "supervisor_pid = $PID", "local_endpoint", "remote_endpoint", "remote_target", "private_key_path", "ssh_config_path"):
        assert field in write_state
    assert "status = 'stale'" in clear_state and "reason = $Reason" in clear_state
    assert "Clear-ManagedTunnelListener \"before_child_launch" in supervisor
    assert "Write-ManagedTunnelListener $activeSshProcess" in supervisor
    assert "Clear-ManagedTunnelListener \"child_exit" in supervisor
    assert "Clear-ManagedTunnelListener \"child_not_ready_or_exited" in supervisor
    assert "Clear-ManagedTunnelListener 'supervisor_exit'" in supervisor
    assert "Test-ManagedTunnelListener" in start
    assert "Test-ManagedTunnelListener" in verify


def test_task_snapshot_and_rollback_stops_replacement_before_restore_or_unregister():
    snapshot = function_body("Get-TunnelTaskSnapshot")
    restore = function_body("Restore-TunnelTask")
    install = function_body("Invoke-Install")
    assert "Get-ScheduledTask -TaskName $TaskName" in snapshot
    assert "Export-ScheduledTask -TaskName $TaskName" in snapshot
    assert "was_running = ($task.State -eq 'Running')" in snapshot
    assert "$snapshot = Get-TunnelTaskSnapshot" in install
    assert "$replacementRegistered = $false" in install
    assert "Register-TunnelTask" in install
    assert "$replacementRegistered = $true" in install
    assert "Restore-TunnelTask $snapshot $replacementRegistered" in install
    replacement_stop = restore.index("Stop-ScheduledTask -TaskName $TaskName -ErrorAction Stop")
    restore_prior = restore.index("Register-ScheduledTask -TaskName $TaskName -Xml $Snapshot.xml -Force")
    unregister_new = restore.index("Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false")
    assert replacement_stop < restore_prior
    assert replacement_stop < unregister_new
    assert "TASK_ROLLBACK_STOPPED_REPLACEMENT" in restore
    assert "if ($Snapshot.was_running) { Start-ScheduledTask -TaskName $TaskName" in restore


def test_supervision_logs_a_defined_fail_closed_reason_when_ssh_exits_before_listener_probe():
    supervisor = function_body("Invoke-Supervise")
    assert "$listener = [pscustomobject]@{ up = $false; reason = 'ssh exited before listener was observed'; owner_pid = $null }" in supervisor
    assert "$listener.reason = \"ssh exited before listener was observed (exit code $($activeSshProcess.ExitCode))\"" in supervisor
    assert "listener_not_up reason=$($listener.reason)" in supervisor


def test_uninstall_is_idempotent_only_when_task_and_exact_ssh_listener_are_absent():
    uninstall = function_body("Invoke-Uninstall")
    assert "Get-ScheduledTask -TaskName $TaskName -ErrorAction Stop" in uninstall
    assert "ErrorCategory]::ObjectNotFound" in uninstall
    assert "already_absent=True" in uninstall
    assert "Stop-ScheduledTask -TaskName $TaskName -ErrorAction Stop" in uninstall
    assert "Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction Stop" in uninstall
    assert "Test-LocalListener -RequireSshOwner" in uninstall
    assert "$listener.up" in uninstall
    assert "Kill()" not in uninstall


def test_acl_failure_aborts_and_all_known_host_sources_use_one_exact_pin_filter():
    acl = function_body("Assert-StateDirectory")
    trusted = function_body("Get-TrustedKnownHostLines")
    known_hosts = function_body("Resolve-KnownHosts")
    assert "throw \"ACL hardening failed" in acl
    assert "ACL_HARDEN_WARN" not in _PS
    # Fingerprint matching belongs in one filter and receives complete key lines.
    assert "Set-Content -LiteralPath $tmp -Value $line" in trusted
    assert "$sshKeygen -lf $tmp -E sha256" in trusted
    assert "[regex]::Escape($HostKeyFingerprint)" in trusted
    assert "finally" in trusted and "Remove-Item -LiteralPath $tmp" in trusted
    # Existing, imported, and scanned sources all flow through the same filter;
    # a pin persists only matching lines rather than sibling algorithms/keys.
    for source_kind in ("'existing'", "'imported'", "'scanned'"):
        assert source_kind in known_hosts
    assert "$trusted = @(Get-TrustedKnownHostLines $source)" in known_hosts
    assert "Set-Content -LiteralPath $KnownHostsFile -Value $trusted -Encoding Ascii" in known_hosts
    assert "return $explicit" in trusted
    assert "return $matched" in trusted
    assert "if ($matched.Count -eq 0)" in trusted


def test_restricted_authorized_key_and_no_false_alert_claims_are_preserved():
    expected = 'from="100.70.48.95",command="/bin/true",restrict,port-forwarding,permitopen="127.0.0.1:4001"'
    assert expected in _PS
    assert "pages" not in _PS.lower()
    for flag in ("BatchMode=yes", "ExitOnForwardFailure=yes", "StrictHostKeyChecking=yes", "UserKnownHostsFile", "IdentitiesOnly=yes"):
        assert flag in _PS


def test_tunnel_script_contains_no_embedded_credentials():
    for forbidden in ("BEGIN OPENSSH PRIVATE KEY", "BEGIN RSA PRIVATE KEY", "Authorization: Bearer"):
        assert forbidden not in _PS


def test_private_key_acl_is_exactly_system_owned_and_hardened_after_admin_auth_probe():
    acl = function_body("Assert-PrivateKeyAcl")
    harden = function_body("Set-PrivateKeyAcl")
    install = function_body("Invoke-Install")
    verify = function_body("Invoke-Verify")
    supervisor = function_body("Invoke-Supervise")
    assert "GetOwner([System.Security.Principal.SecurityIdentifier]).Value -ne $systemSid" in acl
    assert "$acl.AreAccessRulesProtected" in acl
    assert "$rules.Count -ne 2" in acl
    for required in ("AccessControlType]::Allow", "FileSystemRights]::FullControl", "InheritanceFlags]::None", "PropagationFlags]::None", "-not $_.IsInherited"):
        assert required in acl
    assert "SID ${sid}:" in acl  # PowerShell 5.1 requires braces before a literal colon.
    assert "$acl.SetOwner($system)" in harden
    assert "$acl.SetAccessRuleProtection($true, $false)" in harden
    assert "Set-Acl -LiteralPath $PrivateKeyPath -AclObject $acl -ErrorAction Stop" in harden
    assert "Assert-PrivateKeyAcl" in harden
    assert install.index("Test-SshAuthorization") < install.index("Set-PrivateKeyAcl") < install.index("Register-TunnelTask")
    assert "Assert-PrivateKeyAcl" in verify
    assert "private_key_acl_valid" in verify
    assert "Assert-PrivateKeyAcl" in supervisor


def test_atomic_state_replace_uses_non_null_unique_sibling_swap_backup_and_cleans_it():
    atomic = function_body("Invoke-AtomicSameVolumeReplace")
    state = function_body("Write-AtomicStateJson")
    assert "swap-backup-" in atomic
    assert "Join-Path $destinationDirectory" in atomic
    assert "[System.IO.File]::Replace($Source, $Destination, $swapBackup)" in atomic
    assert "Remove-Item -LiteralPath $swapBackup -Force -ErrorAction Stop" in atomic
    assert "non-authoritative" in atomic
    assert "$null)" not in atomic
    assert re.search(r"\[System\.IO\.File\]::Replace\([^\n]*\$null", _PS) is None
    assert "Invoke-AtomicSameVolumeReplace $temp $Destination" in state


def test_supervisor_persists_a_pre_loop_or_ssh_launch_fatal_diagnostic_before_rethrow():
    supervisor = function_body("Invoke-Supervise")
    assert "$sshLaunchAttempted = $false" in supervisor
    assert "$sshLaunchAttempted = $true" in supervisor
    assert "SUPERVISE|FATAL phase=$phase" in supervisor
    assert "-RequirePersistence" in supervisor
    assert "throw $supervisorError" in supervisor


def test_supervisor_runtime_exception_cleans_exact_child_before_fatal_log_and_rethrow():
    supervisor = function_body("Invoke-Supervise")
    assert "$activeSshProcess = $null" in supervisor
    assert "$activeSshProcess = Start-Process -FilePath $ssh -ArgumentList $sshArgs -NoNewWindow -PassThru" in supervisor
    assert "$activeSshProcess.Kill()" in supervisor
    assert "$activeSshProcess.WaitForExit()" in supervisor
    assert "SUPERVISE|EXCEPTIONAL_CHILD_CLEANUP pid=$exceptionalChildProcessId action=killed_waited" in supervisor
    assert "Get-Process" not in supervisor
    assert "Stop-Process" not in supervisor

    exceptional_cleanup = supervisor.index("SUPERVISE|EXCEPTIONAL_CHILD_CLEANUP")
    fatal_log_attempt = supervisor.index(
        'Write-TunnelLog "SUPERVISE|FATAL phase=$phase err=$($supervisorError.Exception.Message)" -RequirePersistence'
    )
    rethrow = supervisor.index("throw $supervisorError")
    final_state_cleanup = supervisor.index("Clear-ManagedTunnelListener 'supervisor_exit'")
    exceptional_cleanup_block = supervisor[supervisor.rfind("if ($activeSshProcess) {", 0, fatal_log_attempt):fatal_log_attempt]
    fatal_logging_failure_handler = supervisor[fatal_log_attempt:rethrow]

    # Exact-child kill/wait and reference clearing finish before the required
    # fatal diagnostic is attempted.
    assert "$activeSshProcess.Kill()" in exceptional_cleanup_block
    assert "$activeSshProcess.WaitForExit()" in exceptional_cleanup_block
    assert "finally {\n                $activeSshProcess = $null\n            }" in exceptional_cleanup_block
    assert exceptional_cleanup < fatal_log_attempt < rethrow < final_state_cleanup

    # Persistence failure is reported directly to stderr, never through the
    # terminating Write-Error path under the script-wide Stop preference.
    assert "[Console]::Error.WriteLine(" in fatal_logging_failure_handler
    assert "FATAL_DIAGNOSTIC_PERSISTENCE_FAILED" in fatal_logging_failure_handler
    assert "Write-Error" not in fatal_logging_failure_handler


def test_output_modes_use_script_exit_code_without_capturing_success_stream():
    verify = function_body("Invoke-Verify")
    uninstall = function_body("Invoke-Uninstall")
    supervise = function_body("Invoke-Supervise")
    for forbidden in ("exit (Invoke-Verify)", "exit (Invoke-Uninstall)", "exit (Invoke-Supervise)"):
        assert forbidden not in _PS
    assert re.search(r"exit\s*\(\s*Invoke-", _PS) is None
    assert "$script:ExitCode = 0" in _PS
    assert "return 0" not in verify and "return 1" not in verify and "return 2" not in verify
    assert "return 0" not in uninstall and "return 2" not in uninstall
    for code in ("0", "1", "2"):
        assert f"$script:ExitCode = {code}" in verify
    for code in ("0", "2"):
        assert f"$script:ExitCode = {code}" in uninstall
    assert "$script:ExitCode = 0" in supervise
    for mode, function in (("verify", "Invoke-Verify"), ("uninstall", "Invoke-Uninstall"), ("supervise", "Invoke-Supervise")):
        assert re.search(rf"'{mode}'\s*\{{\s*{function};\s*exit \$script:ExitCode\s*\}}", _PS)
    assert re.search(r"catch \{\s*Write-Error \$_\s*if \(\$Mode -eq 'verify' -or \$Mode -eq 'uninstall'\) \{ exit 2 \}\s*exit 1\s*\}", _PS)
