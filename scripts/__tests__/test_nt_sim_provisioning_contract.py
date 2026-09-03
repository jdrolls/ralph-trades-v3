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


def test_remote_launcher_only_stages_a_bounded_request_then_starts_interactive_task():
    assert "ValidateRange(1, 600)" in REQUEST
    assert "ValidateRange(1, 50)" in REQUEST
    assert "request.json" in REQUEST
    assert "schtasks.exe /Run" in REQUEST
    assert "task-last-run.log" in TASK_WRAPPER
    assert "-DefaultsPath" not in TASK_WRAPPER
    assert "($To - $From + 1) -gt $BatchSize" in REQUEST
    assert "Provision-SimRalphAccounts.ps1" not in TASK_WRAPPER
    assert "($To - $From + 1) -gt $BatchSize" in PROVISION


def test_default_provisioning_request_is_not_a_dispatchable_capability():
    producer_mode = re.search(r"\bmode\s*=\s*'([^']+)'", REQUEST)
    allowed_modes = re.search(r"\$allowedModes\s*=\s*@\((.*?)\n    \)", TASK_WRAPPER, re.DOTALL)

    assert producer_mode is not None
    assert allowed_modes is not None
    assert producer_mode.group(1) == "provision"
    assert producer_mode.group(1) not in re.findall(r"'([^']+)'", allowed_modes.group(1))
    assert "Provision-SimRalphAccounts.ps1" not in TASK_WRAPPER


def test_ui_inspector_is_interactive_and_read_only():
    assert "UserInteractive" in INSPECTOR
    assert "Condition]::TrueCondition" in INSPECTOR
    assert "Set-Content" in INSPECTOR
    assert "Invoke" not in INSPECTOR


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
        "inspect-context",
        "inspect-dialog",
        "recover-dialog",
        "lookup-account",
        "enumerate-accounts",
        "probe-account-grid",
        "pywinauto-probe",
        "ahk-menu-probe",
        "ahk-select-add-probe",
        "open-accounts-context",
        "dismiss-reconnect-notice",
        "capture-desktop",
        "probe-connections-menu",
    )

    for mode in preserved_modes:
        assert TASK_WRAPPER.count(f"'{mode}'") == 2
    assert "'provision'" not in TASK_WRAPPER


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
