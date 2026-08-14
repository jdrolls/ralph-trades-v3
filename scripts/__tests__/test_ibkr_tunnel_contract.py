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


def test_listener_fails_closed_for_wildcards_foreign_owners_and_non_ssh_verify_owner():
    listener = function_body("Test-LocalListener")
    assert "Get-NetTCPConnection -State Listen -LocalPort $Port" in listener
    assert "$listeners.Count -ne 1" in listener
    assert "$listener.LocalAddress -ne $LocalBindAddress" in listener
    assert "$listener.OwningProcess -ne $ExpectedOwningProcess" in listener
    assert "Get-Process -Id $listener.OwningProcess" in listener
    assert "GetFileName($owner.Path) -ine 'ssh.exe'" in listener
    assert "Test-LocalListener -RequireSshOwner" in function_body("Invoke-Verify")
    assert "Test-LocalListener -ExpectedOwningProcess $proc.Id" in function_body("Invoke-Supervise")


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


def test_supervision_logs_a_defined_fail_closed_reason_when_ssh_exits_before_listener_probe():
    supervisor = function_body("Invoke-Supervise")
    assert "$listener = [pscustomobject]@{ up = $false; reason = 'ssh exited before listener was observed'; owner_pid = $null }" in supervisor
    assert "$listener.reason = \"ssh exited before listener was observed (exit code $($proc.ExitCode))\"" in supervisor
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


def test_acl_failure_aborts_and_host_fingerprint_uses_full_key_line_and_exact_sha256():
    acl = function_body("Assert-StateDirectory")
    known_hosts = function_body("Resolve-KnownHosts")
    assert "throw \"ACL hardening failed" in acl
    assert "ACL_HARDEN_WARN" not in _PS
    assert "Set-Content -LiteralPath $tmp -Value $line" in known_hosts
    assert "$sshKeygen -lf $tmp -E sha256" in known_hosts
    assert "[regex]::Escape($HostKeyFingerprint)" in known_hosts
    assert "finally" in known_hosts and "Remove-Item -LiteralPath $tmp" in known_hosts


def test_restricted_authorized_key_and_no_false_alert_claims_are_preserved():
    expected = 'from="100.70.48.95",command="/bin/true",restrict,port-forwarding,permitopen="127.0.0.1:4001"'
    assert expected in _PS
    assert "pages" not in _PS.lower()
    for flag in ("BatchMode=yes", "ExitOnForwardFailure=yes", "StrictHostKeyChecking=yes", "UserKnownHostsFile", "IdentitiesOnly=yes"):
        assert flag in _PS


def test_tunnel_script_contains_no_embedded_credentials():
    for forbidden in ("BEGIN OPENSSH PRIVATE KEY", "BEGIN RSA PRIVATE KEY", "Authorization: Bearer"):
        assert forbidden not in _PS


def test_output_modes_use_script_exit_code_without_capturing_success_stream():
    verify = function_body("Invoke-Verify")
    uninstall = function_body("Invoke-Uninstall")
    supervise = function_body("Invoke-Supervise")
    for forbidden in ("exit (Invoke-Verify)", "exit (Invoke-Uninstall)", "exit (Invoke-Supervise)"):
        assert forbidden not in _PS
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
