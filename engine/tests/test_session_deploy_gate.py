"""Tests for the pure non-RTH deploy gate predicates (#599)."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Optional

ENGINE_ROOT = Path(__file__).resolve().parents[1]
if str(ENGINE_ROOT) not in sys.path:
    sys.path.insert(0, str(ENGINE_ROOT))

_GATE_PATH = ENGINE_ROOT / "src" / "core" / "session_deploy_gate.py"
_SPEC = importlib.util.spec_from_file_location("_session_deploy_gate_under_test", _GATE_PATH)
GATE = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = GATE
_SPEC.loader.exec_module(GATE)
evaluate_legality = GATE.evaluate_legality
evaluate_nonrth_deploy_gate = GATE.evaluate_nonrth_deploy_gate
is_rth_only = GATE.is_rth_only
SlippageRecord = GATE.SlippageRecord
validate_mandatory_flat_time = GATE.validate_mandatory_flat_time


def _cfg(
    *,
    overnight_holds_allowed: bool = False,
    mandatory_flat_time: Optional[str] = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        overnight_holds_allowed=overnight_holds_allowed,
        mandatory_flat_time=mandatory_flat_time,
    )


def _lookup(config: Optional[SimpleNamespace]):
    def _inner(_firm_name: str) -> Optional[SimpleNamespace]:
        return config

    return _inner


def test_is_rth_only_matches_existing_safe_baseline() -> None:
    assert is_rth_only(None) is True
    assert is_rth_only("RTH") is True
    assert is_rth_only("rth") is True
    assert is_rth_only("GLOBEX") is False
    assert is_rth_only("ASIA") is False


def test_legality_rth_and_none_are_baseline_allowed() -> None:
    for best_session in (None, "RTH", "rth"):
        result = evaluate_legality(
            "unknown",
            best_session,
            firm_config_lookup=_lookup(None),
        )
        assert result.ok is True
        assert result.reason == "rth_baseline"


def test_globex_blocks_when_overnight_prohibited() -> None:
    result = evaluate_legality(
        "firm",
        "GLOBEX",
        firm_config_lookup=_lookup(_cfg(overnight_holds_allowed=False)),
    )
    assert result.ok is False
    assert result.reason == "globex_overnight_prohibited"


def test_globex_blocks_when_overnight_allowed_but_flat_time_unverified() -> None:
    # #599 review (silent-failure-hunter HIGH): GLOBEX (24/5, never flattens) must
    # NOT skip the flat-time gate. overnight permitted + unverified flat time ->
    # fail-closed, never "allowed".
    result = evaluate_legality(
        "firm",
        "GLOBEX",
        firm_config_lookup=_lookup(
            _cfg(overnight_holds_allowed=True, mandatory_flat_time=None)
        ),
    )
    assert result.ok is False
    assert result.reason == "firm_flat_time_unknown"


def test_globex_blocks_when_flat_deadline_set() -> None:
    # A 24/5 session crosses ANY mandatory flat deadline every day -> blocked.
    result = evaluate_legality(
        "firm",
        "GLOBEX",
        firm_config_lookup=_lookup(
            _cfg(overnight_holds_allowed=True, mandatory_flat_time="16:00")
        ),
    )
    assert result.ok is False
    assert result.reason == "window_crosses_flat_deadline"


def test_asia_wrap_blocks_when_overnight_prohibited() -> None:
    result = evaluate_legality(
        "firm",
        "ASIA",
        firm_config_lookup=_lookup(_cfg(overnight_holds_allowed=False)),
    )
    assert result.ok is False
    assert result.reason == "overnight_hold_prohibited"


def test_asia_wrap_blocks_when_overnight_allowed_but_crosses_flat_deadline() -> None:
    # pr-test-analyzer MED: cover the wrap + overnight-allowed + flat-time-set
    # branch — a wrapping window always crosses a same-day flat deadline.
    result = evaluate_legality(
        "firm",
        "ASIA",
        firm_config_lookup=_lookup(
            _cfg(overnight_holds_allowed=True, mandatory_flat_time="16:00")
        ),
    )
    assert result.ok is False
    assert result.reason == "window_crosses_flat_deadline"


def test_nonwrap_window_past_flat_time_blocks() -> None:
    result = evaluate_legality(
        "firm",
        "NY_EXT",
        firm_config_lookup=_lookup(_cfg(mandatory_flat_time="15:00")),
    )
    assert result.ok is False
    assert result.reason == "window_crosses_flat_deadline"


def test_nonwrap_window_before_flat_time_is_legal() -> None:
    result = evaluate_legality(
        "firm",
        "OVERLAP",
        firm_config_lookup=_lookup(_cfg(mandatory_flat_time="16:00")),
    )
    assert result.ok is True
    assert result.reason == "legal"


def test_unknown_firm_blocks_before_session_validation() -> None:
    result = evaluate_legality(
        "missing",
        "NO_SUCH_SESSION",
        firm_config_lookup=_lookup(None),
    )
    assert result.ok is False
    assert result.reason == "unknown_firm:missing"


def test_missing_flat_time_blocks_nonrth_window() -> None:
    result = evaluate_legality(
        "firm",
        "OVERLAP",
        firm_config_lookup=_lookup(_cfg(mandatory_flat_time=None)),
    )
    assert result.ok is False
    assert result.reason == "firm_flat_time_unknown"


def test_malformed_flat_time_blocks_nonrth_window() -> None:
    result = evaluate_legality(
        "firm",
        "OVERLAP",
        firm_config_lookup=_lookup(_cfg(mandatory_flat_time="bad")),
    )
    assert result.ok is False
    assert result.reason == "firm_flat_time_unknown"


def test_unknown_session_blocks_with_specific_reason() -> None:
    result = evaluate_legality(
        "firm",
        "NO_SUCH_SESSION",
        firm_config_lookup=_lookup(_cfg(mandatory_flat_time="16:00")),
    )
    assert result.ok is False
    assert result.reason == "unknown_session:NO_SUCH_SESSION"


def test_nonrth_deploy_gate_rth_allowed() -> None:
    result = evaluate_nonrth_deploy_gate(
        "RTH",
        "firm",
        session_edge_validated=False,
        slippage_record=None,
        firm_config_lookup=_lookup(None),
    )
    assert result.allowed is True
    assert result.reason == "rth_only"


def test_nonrth_deploy_gate_blocks_missing_session_edge_validation() -> None:
    result = evaluate_nonrth_deploy_gate(
        "OVERLAP",
        "firm",
        session_edge_validated=False,
        slippage_record=SimpleNamespace(passing=True),
        firm_config_lookup=_lookup(_cfg(mandatory_flat_time="16:00")),
    )
    assert result.allowed is False
    assert result.reason == "no_session_edge_validated"


def test_nonrth_deploy_gate_blocks_missing_slippage_record() -> None:
    result = evaluate_nonrth_deploy_gate(
        "OVERLAP",
        "firm",
        session_edge_validated=True,
        slippage_record=None,
        firm_config_lookup=_lookup(_cfg(mandatory_flat_time="16:00")),
    )
    assert result.allowed is False
    assert result.reason == "no_session_slippage_record"


def test_nonrth_deploy_gate_blocks_failing_slippage_record() -> None:
    result = evaluate_nonrth_deploy_gate(
        "OVERLAP",
        "firm",
        session_edge_validated=True,
        slippage_record=SimpleNamespace(passing=False),
        firm_config_lookup=_lookup(_cfg(mandatory_flat_time="16:00")),
    )
    assert result.allowed is False
    assert result.reason == "no_session_slippage_record"


def test_nonrth_deploy_gate_allows_when_all_gates_pass() -> None:
    result = evaluate_nonrth_deploy_gate(
        "OVERLAP",
        "firm",
        session_edge_validated=True,
        slippage_record=SimpleNamespace(passing=True),
        firm_config_lookup=_lookup(_cfg(mandatory_flat_time="16:00")),
    )
    assert result.allowed is True
    assert result.reason == "all_gates_pass"


# --- Gate C (#635) type-design carry-overs -------------------------------------

def test_slippage_record_protocol_is_runtime_checkable() -> None:
    # The Gate-C producer's record (any object exposing `.passing`) structurally
    # satisfies the published Protocol; an object lacking it does not.
    assert isinstance(SimpleNamespace(passing=True), SlippageRecord)
    assert isinstance(SimpleNamespace(passing=False), SlippageRecord)
    assert not isinstance(SimpleNamespace(verdict="PASS"), SlippageRecord)


def test_validate_mandatory_flat_time_accepts_none_and_wellformed() -> None:
    from datetime import time as _t
    assert validate_mandatory_flat_time(None) is None
    assert validate_mandatory_flat_time("16:00") == _t(16, 0)
    assert validate_mandatory_flat_time("09:30") == _t(9, 30)


def test_validate_mandatory_flat_time_raises_on_malformed() -> None:
    # Construction-time validation: a bad literal raises loudly instead of silently
    # degrading to a fail-closed block at deploy time.
    for bad in ("bad", "25:00", "16:61", "1600", "16:00:00"):
        try:
            validate_mandatory_flat_time(bad)
            assert False, f"{bad!r} should have raised"
        except ValueError:
            pass


def test_firmconfig_post_init_validates_flat_time() -> None:
    # The validator is wired into FirmConfig.__post_init__: a typo'd per-firm value raises
    # at construction. Skips on the depless Mac venv (firm_configs pulls heavy deps);
    # exercised on dora's real engine venv.
    import dataclasses

    import pytest

    firm_configs = pytest.importorskip("src.core.firm_configs")
    # FirmConfig has many required fields; clone a real config (replace re-runs
    # __init__ + __post_init__) rather than constructing one from scratch.
    base = next(iter(next(iter(firm_configs.ALL_FIRM_CONFIGS.values())).values()))
    dataclasses.replace(base, mandatory_flat_time="16:00")  # well-formed -> ok
    dataclasses.replace(base, mandatory_flat_time=None)      # None -> ok
    with pytest.raises(ValueError):
        dataclasses.replace(base, mandatory_flat_time="25:00")  # malformed -> raises
