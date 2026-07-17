from pathlib import Path
import json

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
    assert "-DefaultsPath" in TASK_WRAPPER
    assert "($To - $From + 1) -gt $BatchSize" in REQUEST
    assert "($request.to - $request.from + 1) -gt $request.batch_size" in TASK_WRAPPER
    assert "($To - $From + 1) -gt $BatchSize" in PROVISION


def test_ui_inspector_is_interactive_and_read_only():
    assert "UserInteractive" in INSPECTOR
    assert "Condition]::TrueCondition" in INSPECTOR
    assert "Set-Content" in INSPECTOR
    assert "Invoke" not in INSPECTOR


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
