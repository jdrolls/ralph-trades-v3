from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import inspect
import json
import os
import subprocess
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from copier_coverage_reconcile import CopierExclusion, Seat
from copier_desired_repair import (
    DETECTION_SLA_SECONDS,
    apply_exact_onoff_repairs,
    load_exclusion_evidence,
    run_repair_cycle,
)
from copier_sim_mirror_canary import FAIL_NO_MIRROR, PASS, SimFill, prove_sim_mirror

NOW = datetime(2026, 9, 9, 12, 0, tzinfo=timezone.utc)
XML = """<Workspace>
  <ApexCopierRootNode>
    <Controls><account>SimCT-Tradeify-2</account><instrument>GC 12-26</instrument></Controls>
    <Account1><account>SimRalph-2</account><onoff>false</onoff></Account1>
    <Account2><account>SimRalph-Off</account><onoff>false</onoff></Account2>
  </ApexCopierRootNode>
</Workspace>"""


def seat(follower: str = "SimRalph-2") -> Seat:
    return Seat(
        "1", "SimCT-Tradeify-2", "GC.v.0", "33", follower, "tradeify", "eval_passed",
        "2026-07-01", role="live", execution_status="execution_verified", account_active=True,
    )


def exclusions(*followers: str) -> str:
    entries = [
        {
            "master": "SimCT-Tradeify-2",
            "instrument_root": "GC",
            "resolved_contract": "GC 12-26",
            "follower": follower,
            "reason": "deliberate-sim-exclusion",
        }
        for follower in followers
    ]
    return json.dumps({
        "source": "reviewed:1617",
        "attested_at": "2026-09-09T12:00:00+00:00",
        "entries": entries,
    })


def test_disarmed_eligible_follower_is_repaired_within_sla() -> None:
    evidence = load_exclusion_evidence(exclusions("SimRalph-Off"), now=NOW)
    result = run_repair_cycle(
        [seat(), seat("SimRalph-Off")], XML, evidence, apply=True, now=NOW,
    )
    assert result.within_sla
    assert result.elapsed_seconds < DETECTION_SLA_SECONDS
    assert result.repaired_actions == ("arm_follower",)
    assert result.converged_after is True
    assert "SimRalph-2" in (result.repaired_xml or "")
    assert ">true<" in (result.repaired_xml or "")
    second = run_repair_cycle(
        [seat(), seat("SimRalph-Off")], result.repaired_xml or XML, evidence, apply=True, now=NOW,
    )
    assert second.repaired_actions == ()
    assert second.converged_after is True


def test_excluded_follower_is_not_rearmed() -> None:
    evidence = load_exclusion_evidence(exclusions("SimRalph-Off"), now=NOW)
    result = run_repair_cycle(
        [seat(), seat("SimRalph-Off")], XML, evidence, apply=True, now=NOW,
    )
    assert "SimRalph-Off" in (result.repaired_xml or "")
    off_block = (result.repaired_xml or "").split("SimRalph-Off", 1)[1][:80]
    assert "false" in off_block
    assert all(diff.route.follower != "SimRalph-Off" or diff.action != "arm_follower" for diff in result.plan.diffs)


def test_refuses_funded_repair_in_simulation_mode() -> None:
    xml = XML.replace("SimRalph-2", "TDFY-1")
    evidence = load_exclusion_evidence(exclusions(), now=NOW)
    funded = seat("TDFY-1")
    with pytest.raises(ValueError, match="non-simulation"):
        run_repair_cycle([funded], xml, evidence, apply=True, now=NOW)


def test_wrapper_rejects_apply_before_any_xml_publish(tmp_path: Path) -> None:
    wrapper = Path(__file__).resolve().parents[1] / "copier-desired-repair-wrapper.sh"
    text = wrapper.read_text(encoding="utf-8")
    assert "--write-xml" not in text
    assert "scp" not in text
    log = tmp_path / "copier-wrapper-test.log"
    lock = tmp_path / "copier-wrapper-test.lock"
    result = subprocess.run(
        ["bash", str(wrapper)],
        env={
            **os.environ,
            "COPIER_DESIRED_REPAIR_APPLY": "1",
            "COPIER_REPAIR_LOG_FILE": str(log),
            "COPIER_REPAIR_LOCK_FILE": str(lock),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    assert "typed copier executor required" in log.read_text(encoding="utf-8")


def test_wrapper_rejects_invalid_apply_value(tmp_path: Path) -> None:
    wrapper = Path(__file__).resolve().parents[1] / "copier-desired-repair-wrapper.sh"
    log = tmp_path / "copier-wrapper-invalid.log"
    lock = tmp_path / "copier-wrapper-invalid.lock"
    result = subprocess.run(
        ["bash", str(wrapper)],
        env={
            **os.environ,
            "COPIER_DESIRED_REPAIR_APPLY": "yes",
            "COPIER_REPAIR_LOG_FILE": str(log),
            "COPIER_REPAIR_LOCK_FILE": str(lock),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    assert "expected 0 or 1" in log.read_text(encoding="utf-8")


def test_repair_module_never_calls_global_cancel() -> None:
    import ast
    import copier_desired_repair as module
    tree = ast.parse(inspect.getsource(module))
    names = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    names.update(node.id for node in ast.walk(tree) if isinstance(node, ast.Name))
    assert "cancel_all_orders" not in names
    assert "cancelallorders" not in {item.lower() for item in names}


def test_apply_rejects_ambiguous_follower_nodes() -> None:
    xml = XML.replace(
        "<Account2><account>SimRalph-Off</account><onoff>false</onoff></Account2>",
        "<Account2><account>SimRalph-2</account><onoff>false</onoff></Account2>",
    )
    evidence = load_exclusion_evidence(exclusions(), now=NOW)
    with pytest.raises(ValueError, match="ambiguous"):
        run_repair_cycle([seat()], xml, evidence, apply=True, now=NOW)


def test_omitted_exclusions_cannot_mean_exclude_none() -> None:
    with pytest.raises(ValueError, match="source"):
        load_exclusion_evidence("{}", now=NOW)


def test_isolated_sim_canary_proves_mirror_and_rejects_prop_accounts() -> None:
    leader = (SimFill("SimCT-Tradeify-2", "GC AUG26", "Buy", 1, 1000),)
    follower = (SimFill("SimRalph-2", "GC AUG26", "Buy", 1, 1005),)
    assert prove_sim_mirror(
        leader_account="SimCT-Tradeify-2", follower_account="SimRalph-2",
        instrument="GC AUG26", leader_fills=leader, follower_fills=follower,
    ) == PASS
    assert prove_sim_mirror(
        leader_account="SimCT-Tradeify-2", follower_account="SimRalph-2",
        instrument="GC AUG26", leader_fills=leader, follower_fills=(),
    ) == FAIL_NO_MIRROR
    with pytest.raises(ValueError, match="simulation account"):
        prove_sim_mirror(
            leader_account="SimCT-Tradeify-2", follower_account="TDFY-1",
            instrument="GC AUG26", leader_fills=leader, follower_fills=follower,
        )


def test_apply_without_write_xml_is_refused(tmp_path: Path) -> None:
    from copier_desired_repair import main
    xml = tmp_path / "x.xml"
    seats = tmp_path / "s.json"
    excl = tmp_path / "e.json"
    xml.write_text(XML)
    seats.write_text(json.dumps([{
        "live_strategy_id": "1", "master": "SimCT-Tradeify-2", "instrument_id": "GC.v.0",
        "pfa_id": "33", "follower": "SimRalph-2", "firm": "tradeify", "status": "eval_passed",
        "eval_start_date": "2026-07-01", "role": "live", "execution_status": "execution_verified",
        "account_active": True,
    }]))
    fresh = json.loads(exclusions())
    fresh["attested_at"] = datetime.now(timezone.utc).isoformat()
    excl.write_text(json.dumps(fresh))
    with pytest.raises(SystemExit, match="write-xml"):
        main(["--xml-file", str(xml), "--exclusions-file", str(excl), "--seats-json", str(seats), "--apply"])


def test_cli_returns_nonzero_when_fast_cycle_is_not_converged(tmp_path: Path) -> None:
    from copier_desired_repair import main
    xml = tmp_path / "x.xml"
    seats = tmp_path / "s.json"
    excl = tmp_path / "e.json"
    xml.write_text(XML.replace("GC 12-26", "GC 10-26"))
    seats.write_text(json.dumps([{
        "live_strategy_id": "1", "master": "SimCT-Tradeify-2", "instrument_id": "GC.v.0",
        "pfa_id": "33", "follower": "SimRalph-2", "firm": "tradeify", "status": "eval_passed",
        "eval_start_date": "2026-07-01", "role": "live", "execution_status": "execution_verified",
        "account_active": True,
    }]))
    fresh = json.loads(exclusions())
    fresh["attested_at"] = datetime.now(timezone.utc).isoformat()
    excl.write_text(json.dumps(fresh))

    assert main([
        "--xml-file", str(xml), "--exclusions-file", str(excl), "--seats-json", str(seats),
    ]) == 2


def test_observed_contract_cannot_become_desired_contract_authority() -> None:
    evidence = load_exclusion_evidence(exclusions(), now=NOW)
    stale_xml = XML.replace("GC 12-26", "GC 10-26")

    result = run_repair_cycle([seat()], stale_xml, evidence, apply=False, now=NOW)

    assert result.converged_after is False
    assert [(diff.status, diff.action, diff.route.resolved_contract) for diff in result.plan.diffs] == [
        ("wrong_contract", "repair_contract", "GC 12-26"),
    ]


def test_applyable_repair_cannot_hide_unsupported_residual_diff() -> None:
    evidence = load_exclusion_evidence(exclusions(), now=NOW)

    result = run_repair_cycle(
        [seat(), seat("SimRalph-Missing")], XML, evidence, apply=True, now=NOW,
    )

    assert result.repaired_actions == ("arm_follower",)
    assert result.converged_after is False
    assert [(diff.status, diff.action, diff.route.follower) for diff in result.plan.diffs] == [
        ("missing_follower", "add_follower", "SimRalph-Missing"),
    ]


def test_apply_helper_is_importable_for_exact_actions() -> None:
    from copier_coverage_reconcile import CopierRoute, CopierRouteDiff, CopierStatePlan
    route = CopierRoute("SimCT-Tradeify-2", "GC", "GC 12-26", "SimRalph-2", "tradeify", "1", "33")
    plan = CopierStatePlan((CopierRouteDiff(route, "follower_off", "disarmed", "arm_follower"),), ())
    repaired = apply_exact_onoff_repairs(XML, plan, simulation_only=True)
    assert repaired.count("true") == 1
