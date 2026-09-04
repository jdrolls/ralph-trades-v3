from pathlib import Path
import json
import os
import re
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1] / "ninjatrader-provisioning"
PROVISION = (ROOT / "Provision-SimRalphAccounts.ps1").read_text()
PYWINAUTO_PROVISION = (ROOT / "provision_nt_pywinauto.py").read_text()
INSTALL = (ROOT / "Install-RalphNtProvisionTask.ps1").read_text()
REQUEST = (ROOT / "Set-RalphNtProvisionRequest.ps1").read_text()
TASK_WRAPPER = (ROOT / "Invoke-RalphNtProvisionRequest.ps1").read_text()
INSPECTOR = (ROOT / "Inspect-NinjaTraderUi.ps1").read_text()
AUDIT = (Path(__file__).resolve().parents[1] / "audit_sim_account_capacity.ts").read_text()
RUNBOOK = (Path(__file__).resolve().parents[2] / "docs" / "forward-testing" / "NT_SIM_PROVISIONING.md").read_text()


def test_provisioner_is_interactive_checkpointed_and_fail_closed():
    for required in ("UserInteractive", "checkpoint.json", "Save-Screenshot", "Fail-Closed", "Find-Window", "SimRalph-$i"):
        assert required in PROVISION
    assert "Condition]::TrueCondition" in PROVISION
    assert "NinjaTrader.sqlite" in PROVISION
    assert "DbAdd" in PROVISION
    assert "Substring(3)" in PROVISION
    assert 'form_name = name.removeprefix("Sim")' in PYWINAUTO_PROVISION


def test_task_uses_logged_on_interactive_token_without_credentials():
    assert "-LogonType Interactive" in INSTALL
    assert "WindowsIdentity]::GetCurrent().Name" in INSTALL
    assert "Run only in the logged-on" in INSTALL
    assert "operator desktop session" in INSTALL
    assert "Password" not in INSTALL


def test_installer_revokes_stale_task_and_atomically_verifies_deny_only_wrapper():
    for required in (
        "Disable-ScheduledTask",
        "Stop-ScheduledTask",
        "Stop-StaleProvisioningProcesses",
        "Get-CimInstance -ClassName Win32_Process -ErrorAction Stop",
        "ParentProcessId",
        "Stop-Process -Id $processId -Force",
        "Stale provisioning process tree remains",
        "Unregister-ScheduledTask",
        "Stale scheduled task '$TaskName' remains after revocation.",
        "deny-only",
        "Inspect-NinjaTraderUi.ps1",
        "Recover-RalphNtProvisionDialog.ps1",
        "probe_nt_ahk_select.py",
        "open_nt_accounts_context.py",
        "capture_nt_desktop.py",
        "probe_nt_connections_menu.py",
        "complete_nt_sim_dialog.py",
        "create_nt_sim_from_open_menu.py",
        "dismiss_nt_notice.py",
        "Invoke-CapacityStage.ps1",
        "reconnect_tradify_ui.py",
        "restart_ninjatrader_ui.py",
        "Install-AtomicFile",
        "Install-DenyOnlyWrapper",
        "Quarantine-StaleComponents",
        "[System.IO.File]::Replace",
        ".staging-",
        ".quarantine-",
        "Candidate wrapper contains forbidden mutating token",
        "Installed wrapper verification found a forbidden mutating path",
        "Get-ScheduledTask -TaskName $Name -ErrorAction Stop",
        "CmdletizationQuery_NotFound_TaskName,*",
        "NoMatchingScheduledTask,*",
        "existingTask.Actions",
        "Stop-Process -Id $processId -Force -ErrorAction Stop",
        "Where-Object { $allIds -contains [int]$_.ProcessId }",
        "Disable-ScheduledTask -TaskName $TaskName -ErrorAction Stop",
        "Stop-ScheduledTask -TaskName $TaskName -ErrorAction Stop",
        "Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction Stop",
        "$fileMatch = [regex]::Match",
        "[System.IO.Path]::GetFullPath($staleWrapperPath)",
        "[System.IO.Path]::IsPathRooted($staleWrapperPath)",
        "action -File path must be rooted.",
        "$staleInstallDirectories += $staleInstallDirectory",
        "Stop-StaleProvisioningProcesses -InstallDirectories $staleInstallDirectories",
        "Move-Item -LiteralPath $source -Destination $quarantineDestination -Force -ErrorAction Stop",
        "CAPABILITY_UNAVAILABLE: provisioning wrapper is being migrated and is deny-only.",
        "Revoke-ScheduledTaskFailClosed",
        "$cleanupErrors",
        "unable to establish deny-only wrapper",
        "scheduled-task cleanup failed",
        "stale mutator quarantine failed",
        "stale process cleanup failed",
        "Unable to delete or deny execution for quarantined mutator",
        "FileSystemAccessRule('Everyone','ReadAndExecute','Deny')",
        "Set-Acl -LiteralPath $quarantineDestination -AclObject $acl -ErrorAction Stop",
        "verifiedDeny",
        "catchQuarantineDirectories",
        "try { Install-DenyOnlyWrapper -Path $wrapperPath }",
    ):
        assert required in INSTALL
    assert "Start-ScheduledTask -TaskName" not in INSTALL
    assert "SilentlyContinue" not in INSTALL
    # The requested boundary is replaced before task/process discovery, while
    # any custom legacy wrapper is validated as rooted before canonicalization.
    boundary_write = INSTALL.index("Install-DenyOnlyWrapper -Path $wrapperPath")
    task_lookup = INSTALL.index("$existingTask = Get-ExistingScheduledTask -Name $TaskName")
    first_process_revoke = INSTALL.index("Stop-StaleProvisioningProcesses -InstallDirectories $staleInstallDirectories")
    quarantine = INSTALL.index("Quarantine-StaleComponents -InstallDirectories $staleInstallDirectories")
    disable_task = INSTALL.index("Disable-ScheduledTask -TaskName $TaskName -ErrorAction Stop")
    unregister_task = INSTALL.index("Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction Stop")
    rooted_check = INSTALL.index("[System.IO.Path]::IsPathRooted($staleWrapperPath)")
    canonicalize = INSTALL.index("[System.IO.Path]::GetFullPath($staleWrapperPath)")
    assert boundary_write < task_lookup < disable_task < rooted_check < canonicalize < unregister_task < quarantine < first_process_revoke
    assert INSTALL.count("Stop-StaleProvisioningProcesses -InstallDirectories $staleInstallDirectories") >= 2
    # The old mutating components are only names in the quarantine list; none
    # may be copied back into the active install boundary.
    staging = INSTALL.index("$components = @(")
    for component in (
        "'Provision-SimRalphAccounts.ps1'",
        "'provision_nt_pywinauto.py'",
        "'Recover-RalphNtProvisionDialog.ps1'",
        "'restart_ninjatrader_ui.py'",
        "'open_nt_accounts_context.py'",
        "'probe_nt_ahk_menu.py'",
        "'probe_nt_ahk_select.py'",
        "'probe_nt_connections_menu.py'",
    ):
        assert INSTALL.index(component) < staging
        assert component not in INSTALL[staging:INSTALL.index("$candidateWrapper =", staging)]


def test_installer_bounds_rooted_stale_wrapper_to_the_approved_root():
    assert "$approvedProvisioningRoot = [System.IO.Path]::GetFullPath($InstallDirectory)" in INSTALL
    assert "$approvedProvisioningRootPrefix" in INSTALL
    assert "StartsWith($approvedProvisioningRootPrefix, [System.StringComparison]::OrdinalIgnoreCase)" in INSTALL
    assert "outside the approved provisioning root" in INSTALL
    assert "Never write, quarantine, or otherwise touch an out-of-root" in INSTALL

    rooted_check = INSTALL.index("[System.IO.Path]::IsPathRooted($staleWrapperPath)")
    canonicalize = INSTALL.index("[System.IO.Path]::GetFullPath($staleWrapperPath)")
    root_check = INSTALL.index("StartsWith($approvedProvisioningRootPrefix, [System.StringComparison]::OrdinalIgnoreCase)")
    basename_check = INSTALL.index("GetFileName($staleWrapperPath)")
    stale_wrapper_write = INSTALL.index("Install-DenyOnlyWrapper -Path $staleWrapperPath")
    stale_directory_capture = INSTALL.index("$staleInstallDirectories += $staleInstallDirectory")

    # A rooted path is canonicalized and checked against the approved root
    # before its basename can authorize the in-root deny-only replacement or
    # before its parent can enter stale cleanup.
    assert rooted_check < canonicalize < root_check < basename_check < stale_directory_capture < stale_wrapper_write
    assert "Install-DenyOnlyWrapper -Path $wrapperPath" in INSTALL
    assert "$cleanupInstallDirectories = @($approvedProvisioningRoot)" in INSTALL
    assert "Join-Path $InstallDirectory" not in INSTALL


@pytest.mark.parametrize("start", (False, True))
def test_request_script_preserves_unavailable_exit_code_under_stop_preference(tmp_path: Path, start: bool):
    assert "[Console]::Error.WriteLine" in REQUEST
    assert "Write-Error" not in REQUEST
    assert REQUEST.count("exit 3") == 2

    powershell = shutil.which("pwsh") or shutil.which("powershell.exe") or shutil.which("powershell")
    if powershell is None:
        return

    install_directory = tmp_path / ("install-start" if start else "install-record")
    arguments = [
        powershell,
        "-NoProfile",
        "-NonInteractive",
        "-File",
        str(ROOT / "Set-RalphNtProvisionRequest.ps1"),
        "-From",
        "1",
        "-To",
        "1",
        "-InstallDirectory",
        str(install_directory),
    ]
    if start:
        arguments.append("-Start")
    result = subprocess.run(arguments, capture_output=True, check=False, text=True, timeout=20)

    assert result.returncode == 3, (start, result.stdout, result.stderr)
    assert "CAPABILITY_UNAVAILABLE" in result.stderr
    payload = json.loads((install_directory / "request.json").read_text(encoding="utf-8-sig"))
    assert payload["capability_status"] == "unavailable"


def test_remote_launcher_only_stages_a_bounded_unavailable_request():
    assert "ValidateRange(1, 600)" in REQUEST
    assert "ValidateRange(1, 50)" in REQUEST
    assert "request.json" in REQUEST
    assert "CAPABILITY_UNAVAILABLE" in REQUEST
    assert "capability_status = 'unavailable'" in REQUEST
    assert "schtasks.exe /Run" not in REQUEST
    assert "task-last-run.log" in TASK_WRAPPER
    assert "-DefaultsPath" not in TASK_WRAPPER
    assert "($To - $From + 1) -gt $BatchSize" in REQUEST
    assert "Provision-SimRalphAccounts.ps1" not in TASK_WRAPPER
    assert "OpenAccountContext" not in TASK_WRAPPER
    assert "-OpenAccountContext" not in TASK_WRAPPER
    assert "open_nt_accounts_context.py" not in TASK_WRAPPER
    assert "probe_nt_ahk_menu.py" not in TASK_WRAPPER
    assert "probe_nt_ahk_select.py" not in TASK_WRAPPER
    assert "probe_nt_connections_menu.py" not in TASK_WRAPPER
    assert "($To - $From + 1) -gt $BatchSize" in PROVISION


def test_default_provisioning_request_is_not_a_dispatchable_capability():
    producer_mode = re.search(r"\bmode\s*=\s*'([^']+)'", REQUEST)
    allowed_modes = re.search(r"\$allowedModes\s*=\s*@\((.*?)\n    \)", TASK_WRAPPER, re.DOTALL)

    assert producer_mode is not None
    assert allowed_modes is not None
    assert producer_mode.group(1) == "provision"
    assert producer_mode.group(1) not in re.findall(r"'([^']+)'", allowed_modes.group(1))
    assert "capability_status = 'unavailable'" in REQUEST
    assert "exit 3" in REQUEST
    assert "Provision-SimRalphAccounts.ps1" not in TASK_WRAPPER


def test_ui_inspector_is_interactive_and_read_only():
    assert "UserInteractive" in INSPECTOR
    assert "Condition]::TrueCondition" in INSPECTOR
    assert "Set-Content" in INSPECTOR
    assert "Invoke" not in INSPECTOR
    assert "OpenAccountContext" not in INSPECTOR
    assert "mouse_event(0x0008" not in INSPECTOR
    assert "open_nt_accounts_context.py" not in INSPECTOR
    assert "probe_nt_ahk_menu.py" not in INSPECTOR
    assert "probe_nt_ahk_select.py" not in INSPECTOR
    assert "probe_nt_connections_menu.py" not in INSPECTOR


def test_request_dispatcher_accepts_only_typed_lifecycle_shape_then_fails_closed_without_executor():
    lifecycle_modes = ("restart-ninjatrader-ui", "reconnect-tradify-ui")

    assert "$typedLifecycleModes" in TASK_WRAPPER
    assert "authenticated typed capability field" in TASK_WRAPPER
    assert "CAPABILITY_UNAVAILABLE: no reviewed Windows typed-capability executor is installed." in TASK_WRAPPER
    first_child_dispatch = min(TASK_WRAPPER.index(dispatch) for dispatch in ("& powershell.exe", "cmd.exe /c"))
    assert TASK_WRAPPER.index("$typedLifecycleModes") < first_child_dispatch
    for mode in lifecycle_modes:
        assert TASK_WRAPPER.count(mode) == 1
    assert "restart_ninjatrader_ui.py" not in TASK_WRAPPER
    assert "reconnect_tradify_ui.py" not in TASK_WRAPPER


_MISSING_MODE = object()


def _run_dispatcher_with_child_command_shims(tmp_path: Path, request: dict[str, object]) -> tuple[subprocess.CompletedProcess[str], Path]:
    """Run the dispatcher against marker-writing child-command shims only."""
    powershell = shutil.which("pwsh") or shutil.which("powershell.exe") or shutil.which("powershell")
    if powershell is None:
        pytest.skip("PowerShell runtime is unavailable for dispatcher behavior test")

    install_directory = tmp_path / "install"
    install_directory.mkdir()
    dispatcher = install_directory / "Invoke-RalphNtProvisionRequest.ps1"
    dispatcher.write_text(TASK_WRAPPER)
    (install_directory / "request.json").write_text(json.dumps(request))
    marker = tmp_path / "child-dispatch.marker"
    shim_directory = tmp_path / "child-command-shims"
    shim_directory.mkdir()
    for command in ("powershell.exe", "cmd.exe"):
        shim = shim_directory / command
        shim.write_text(
            "#!/bin/sh\nprintf '%s\\n' \"$(basename \"$0\")\" >> \"$RALPH_TEST_CHILD_DISPATCH_MARKER\"\n"
        )
        shim.chmod(0o700)
    environment = os.environ.copy()
    environment.update({
        "RALPH_TEST_DISPATCHER": str(dispatcher),
        "RALPH_TEST_INSTALL_DIRECTORY": str(install_directory),
        "RALPH_TEST_CHILD_DISPATCH_MARKER": str(marker),
        "PATH": f"{shim_directory}{os.pathsep}{environment.get('PATH', '')}",
    })
    windows_shims = """
function global:powershell.exe {
    Add-Content -LiteralPath $env:RALPH_TEST_CHILD_DISPATCH_MARKER -Value 'powershell.exe'
    $global:LASTEXITCODE = 0
}
function global:cmd.exe {
    Add-Content -LiteralPath $env:RALPH_TEST_CHILD_DISPATCH_MARKER -Value 'cmd.exe'
    $global:LASTEXITCODE = 0
}
""" if os.name == "nt" else ""
    harness = windows_shims + """
& $env:RALPH_TEST_DISPATCHER -InstallDirectory $env:RALPH_TEST_INSTALL_DIRECTORY
exit $LASTEXITCODE
"""
    result = subprocess.run(
        [powershell, "-NoProfile", "-NonInteractive", "-Command", harness],
        capture_output=True,
        check=False,
        env=environment,
        text=True,
        timeout=20,
    )
    return result, marker


@pytest.mark.parametrize(
    ("mode", "case"),
    [
        (["inspect"], "array"),
        ({"value": "inspect"}, "object"),
        (1, "number"),
        (True, "boolean"),
        (None, "null"),
        (_MISSING_MODE, "missing"),
        ("unrecognized-mode", "unknown"),
        ("restart-ninjatrader-ui ", "denied_lifecycle_with_trailing_whitespace"),
        ("reconnect-tradify-ui", "denied_lifecycle"),
    ],
)
def test_request_dispatcher_rejects_non_allowlisted_modes_before_any_child_dispatch(tmp_path, mode, case):
    request = {} if mode is _MISSING_MODE else {"mode": mode}

    result, marker = _run_dispatcher_with_child_command_shims(tmp_path, request)

    assert result.returncode == 2, (case, result.stdout, result.stderr)
    assert not marker.exists(), (case, marker.read_text() if marker.exists() else "")


def test_request_dispatcher_dispatches_an_explicit_read_only_mode_only_to_a_child_command_shim(tmp_path):
    result, marker = _run_dispatcher_with_child_command_shims(tmp_path, {"mode": "inspect"})

    assert result.returncode == 0, (result.stdout, result.stderr)
    assert marker.read_text().splitlines() == ["powershell.exe"]


def test_request_dispatcher_rejects_legacy_mutating_provisioning_mode(tmp_path):
    result, marker = _run_dispatcher_with_child_command_shims(
        tmp_path,
        {"mode": "provision", "from": 1, "to": 1, "batch_size": 1, "dry_run": True},
    )

    assert result.returncode == 2, (result.stdout, result.stderr)
    assert not marker.exists()


def test_request_dispatcher_retains_only_non_mutating_inspection_modes():
    preserved_modes = (
        "inspect",
        "inspect-dialog",
        "lookup-account",
        "enumerate-accounts",
        "probe-account-grid",
        "pywinauto-probe",
    )

    for mode in preserved_modes:
        assert TASK_WRAPPER.count(f"'{mode}'") == 2
    assert "'provision'" not in TASK_WRAPPER
    assert "dismiss-reconnect-notice" not in TASK_WRAPPER
    assert "dismiss_nt_notice.py" not in TASK_WRAPPER
    assert "recover-dialog" not in TASK_WRAPPER
    for legacy_ui_mode in (
        "inspect-context",
        "ahk-menu-probe",
        "ahk-select-add-probe",
        "open-accounts-context",
        "capture-desktop",
        "probe-connections-menu",
    ):
        assert f"'{legacy_ui_mode}'" not in TASK_WRAPPER


def test_defaults_are_deliberately_explicit_and_empty_until_operator_approval():
    assert json.loads((ROOT / "simulation-defaults.json").read_text()) == {"settings": {}}


def test_audit_is_read_only_and_requires_explicit_database_url():
    assert "read_only: true" in AUDIT
    assert "missing DATABASE_URL" in AUDIT
    assert "INSERT INTO" not in AUDIT
    assert "UPDATE " not in AUDIT
    assert "Existing SimRalph accounts outside this batch are not a discrepancy" in AUDIT
    assert "manifest.status !== 'complete'" in AUDIT
    assert "manifest.requested_range?.from !== o.from" in AUDIT
    assert "duplicates" in AUDIT
    assert "verification_scope: 'provider_db'" in AUDIT
    assert "provider_db_agreement" in AUDIT
    assert "exact_agreement: null" in AUDIT
    assert "if (o.ntManifest)" in AUDIT


def test_runbook_reconciliation_is_closed_range_and_capped():
    assert "--dry-run --from 53 --to 56 --limit 4 --json" in RUNBOOK
    assert "must be supplied together" in RUNBOOK
    assert "only exact" in RUNBOOK


def test_capacity_reporter_is_operator_managed_by_default_and_never_provisions():
    capacity = (ROOT / "Invoke-CapacityStage.ps1").read_text()
    assert "ValidateRange(1, 600)" in capacity
    assert "'operator_managed', 'ui_automation'" in capacity
    assert "$ProvisioningMode = 'operator_managed'" in capacity
    assert "provisioning_mode = $ProvisioningMode" in capacity
    assert "provider_db_agreement" in capacity
    assert "provider_db audit must not claim exact_agreement" in capacity
    assert "Provision-SimRalphAccounts" not in capacity
