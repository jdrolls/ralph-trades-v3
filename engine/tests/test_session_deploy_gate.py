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
evaluate_tight_stop_floor = GATE.evaluate_tight_stop_floor
evaluate_gap_kill_test = GATE.evaluate_gap_kill_test
is_rth_only = GATE.is_rth_only
is_overnight_window = GATE.is_overnight_window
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
    # `all_gates_pass` now also requires Gate D inputs: a stop comfortably above the
    # tight-stop floor (K=2, p95=2, spread=1 -> floor=6; sl_ticks=20 clears it).
    result = evaluate_nonrth_deploy_gate(
        "OVERLAP",
        "firm",
        session_edge_validated=True,
        slippage_record=SimpleNamespace(passing=True, p95_ticks=2.0),
        sl_ticks=20.0,
        firm_config_lookup=_lookup(_cfg(mandatory_flat_time="16:00")),
    )
    assert result.allowed is True
    assert result.reason == "all_gates_pass"


# --- Gate D (#636) — window-scoped tight-stop floor ----------------------------

def test_nonrth_deploy_gate_blocks_tight_stop_in_thin_window() -> None:
    # A 4-tick stop in a thin window whose P95 entry slip is 3 ticks: floor =
    # 2 * (3 + 1 spread) = 8; sl_ticks=4 <= 8 -> rejected, even though every prior
    # gate (legality + passing slippage record) is satisfied.
    result = evaluate_nonrth_deploy_gate(
        "OVERLAP",
        "firm",
        session_edge_validated=True,
        slippage_record=SimpleNamespace(passing=True, p95_ticks=3.0),
        sl_ticks=4.0,
        firm_config_lookup=_lookup(_cfg(mandatory_flat_time="16:00")),
    )
    assert result.allowed is False
    assert result.reason == "tight_stop_below_floor"


def test_nonrth_deploy_gate_allows_stop_comfortably_above_floor() -> None:
    # Same thin window (P95=3, spread=1, floor=8) but a 30-tick stop clears it.
    result = evaluate_nonrth_deploy_gate(
        "OVERLAP",
        "firm",
        session_edge_validated=True,
        slippage_record=SimpleNamespace(passing=True, p95_ticks=3.0),
        sl_ticks=30.0,
        firm_config_lookup=_lookup(_cfg(mandatory_flat_time="16:00")),
    )
    assert result.allowed is True
    assert result.reason == "all_gates_pass"


def test_nonrth_deploy_gate_failcloses_when_sl_ticks_missing() -> None:
    # No stop width supplied -> cannot floor-check -> fail-closed at Gate D.
    result = evaluate_nonrth_deploy_gate(
        "OVERLAP",
        "firm",
        session_edge_validated=True,
        slippage_record=SimpleNamespace(passing=True, p95_ticks=3.0),
        sl_ticks=None,
        firm_config_lookup=_lookup(_cfg(mandatory_flat_time="16:00")),
    )
    assert result.allowed is False
    assert result.reason == "no_tight_stop_stats"


def test_nonrth_deploy_gate_failcloses_when_p95_slip_missing() -> None:
    # A passing record with no in-window P95 slip stat -> fail-closed at Gate D
    # (a passing Gate C record always carries p95, but the gate must not assume it).
    result = evaluate_nonrth_deploy_gate(
        "OVERLAP",
        "firm",
        session_edge_validated=True,
        slippage_record=SimpleNamespace(passing=True),  # no p95_ticks
        sl_ticks=20.0,
        firm_config_lookup=_lookup(_cfg(mandatory_flat_time="16:00")),
    )
    assert result.allowed is False
    assert result.reason == "no_tight_stop_stats"


def test_tight_stop_floor_clamps_k_to_at_least_two() -> None:
    # A misconfigured K<2 must NOT weaken the floor below the K=2 safety floor.
    # p95=3, spread=1 -> the K>=2 floor is 8; a 7-tick stop must still be rejected
    # even though caller passed K=1 (which would give floor=4, a false pass).
    result = evaluate_tight_stop_floor(
        SimpleNamespace(passing=True, p95_ticks=3.0),
        7.0,
        tight_stop_k=1.0,
    )
    assert result.allowed is False
    assert result.reason == "tight_stop_below_floor"


def test_tight_stop_floor_reads_measured_spread_when_present() -> None:
    # If a future Gate C publishes spread_ticks, the gate uses it instead of the
    # 1-tick default. p95=3, spread=5, K=2 -> floor=16; a 12-tick stop is rejected.
    result = evaluate_tight_stop_floor(
        SimpleNamespace(passing=True, p95_ticks=3.0, spread_ticks=5.0),
        12.0,
    )
    assert result.allowed is False
    assert result.reason == "tight_stop_below_floor"
    # Same stop passes under the default 1-tick spread (floor=8).
    passes = evaluate_tight_stop_floor(
        SimpleNamespace(passing=True, p95_ticks=3.0),
        12.0,
    )
    assert passes.allowed is True
    assert passes.reason == "tight_stop_ok"


def test_tight_stop_floor_boundary_is_inclusive_reject() -> None:
    # sl_ticks exactly equal to the floor is rejected (issue: reject when sl <= K*...).
    # p95=2, spread=1, K=2 -> floor=6; sl_ticks=6 -> rejected.
    result = evaluate_tight_stop_floor(
        SimpleNamespace(passing=True, p95_ticks=2.0),
        6.0,
    )
    assert result.allowed is False
    assert result.reason == "tight_stop_below_floor"


def test_tight_stop_floor_just_above_floor_passes() -> None:
    # The adjacent pass side of the '<=' boundary: p95=2, spread=1, K=2 -> floor=6;
    # sl_ticks=6.5 (just above) must PASS, pinning '<=' (not '<').
    result = evaluate_tight_stop_floor(
        SimpleNamespace(passing=True, p95_ticks=2.0),
        6.5,
    )
    assert result.allowed is True
    assert result.reason == "tight_stop_ok"


# --- Gate D fail-closed hardening (silent-failure-hunter + Forge HIGH/MED) ------

def test_tight_stop_floor_failcloses_on_nonpositive_p95() -> None:
    # A measured P95 slip of 0 or negative is not a positive adverse signal; it must NOT
    # collapse/negate the floor and let an arbitrarily tight stop through.
    zero = evaluate_tight_stop_floor(SimpleNamespace(passing=True, p95_ticks=0.0), 3.0)
    assert zero.allowed is False
    assert zero.reason == "no_tight_stop_stats"
    neg = evaluate_tight_stop_floor(SimpleNamespace(passing=True, p95_ticks=-100.0), 4.0)
    assert neg.allowed is False
    assert neg.reason == "no_tight_stop_stats"


def test_tight_stop_floor_failcloses_on_nonfinite_inputs() -> None:
    # NaN/inf must fail-closed, never slip past the `<=` comparison (nan <= x is False).
    nan = float("nan")
    inf = float("inf")
    assert evaluate_tight_stop_floor(
        SimpleNamespace(passing=True, p95_ticks=nan), 4.0).reason == "no_tight_stop_stats"
    assert evaluate_tight_stop_floor(
        SimpleNamespace(passing=True, p95_ticks=3.0), nan).reason == "no_tight_stop_stats"
    assert evaluate_tight_stop_floor(
        SimpleNamespace(passing=True, p95_ticks=inf), 4.0).reason == "no_tight_stop_stats"
    # A non-finite MEASURED spread is ignored (falls back to the structural minimum), so
    # the floor still evaluates: p95=3, spread->1, K=2 -> floor=8; sl=4 rejected.
    bad_spread = evaluate_tight_stop_floor(
        SimpleNamespace(passing=True, p95_ticks=3.0, spread_ticks=nan), 4.0)
    assert bad_spread.allowed is False
    assert bad_spread.reason == "tight_stop_below_floor"


def test_tight_stop_floor_negative_measured_spread_cannot_shrink_floor() -> None:
    # A bad/negative published spread must not shrink the floor below K*(p95 + 1-tick min).
    # p95=3, spread clamps to 1, K=2 -> floor=8; sl=4 still rejected, NOT allowed.
    result = evaluate_tight_stop_floor(
        SimpleNamespace(passing=True, p95_ticks=3.0, spread_ticks=-100.0),
        4.0,
    )
    assert result.allowed is False
    assert result.reason == "tight_stop_below_floor"


def test_tight_stop_floor_caller_cannot_weaken_spread_or_k() -> None:
    # A caller passing default_spread_ticks=0 and K=1 cannot weaken the gate below the
    # structural floor: spread clamps to 1, K clamps to 2 -> floor = 2*(3+1) = 8.
    result = evaluate_tight_stop_floor(
        SimpleNamespace(passing=True, p95_ticks=3.0),
        7.0,
        tight_stop_k=1.0,
        default_spread_ticks=0.0,
    )
    assert result.allowed is False
    assert result.reason == "tight_stop_below_floor"


def test_tight_stop_floor_honors_legitimate_k_above_two() -> None:
    # A legitimate K>2 is honored (clamp is UP-only). p95=3, spread=1, K=3 -> floor=12;
    # a 10-tick stop that would PASS at K=2 (floor=8) is rejected at K=3.
    result = evaluate_tight_stop_floor(
        SimpleNamespace(passing=True, p95_ticks=3.0),
        10.0,
        tight_stop_k=3.0,
    )
    assert result.allowed is False
    assert result.reason == "tight_stop_below_floor"


def test_nonrth_deploy_gate_threads_tight_stop_kwargs() -> None:
    # Integration: tight_stop_k / default_spread_ticks pass through evaluate_nonrth_deploy_gate
    # into the inner floor. K=3, spread=2 -> floor = 3*(3+2) = 15; sl=12 rejected here even
    # though it would pass under the K=2/spread=1 default (floor=8).
    result = evaluate_nonrth_deploy_gate(
        "OVERLAP",
        "firm",
        session_edge_validated=True,
        slippage_record=SimpleNamespace(passing=True, p95_ticks=3.0),
        sl_ticks=12.0,
        tight_stop_k=3.0,
        default_spread_ticks=2.0,
        firm_config_lookup=_lookup(_cfg(mandatory_flat_time="16:00")),
    )
    assert result.allowed is False
    assert result.reason == "tight_stop_below_floor"


# --- Gate E (#637) — max-adverse-gap kill-test for held/overnight windows -------

def test_is_overnight_window_classification() -> None:
    # RTH / NULL are the safe baseline -> never overnight.
    assert is_overnight_window(None) is False
    assert is_overnight_window("RTH") is False
    assert is_overnight_window("rth") is False
    # GLOBEX (24/5, None window) + ASIA (19:00->04:00 wrap) HOLD overnight.
    assert is_overnight_window("GLOBEX") is True
    assert is_overnight_window("ASIA") is True
    assert is_overnight_window("asia") is True
    # Bounded same-day non-RTH windows flatten within the session -> not overnight.
    assert is_overnight_window("OVERLAP") is False
    assert is_overnight_window("NY_EXT") is False
    assert is_overnight_window("LONDON") is False
    # Unknown session -> fail-closed leaning (run the gap test, which then fail-closes).
    assert is_overnight_window("NO_SUCH_SESSION") is True


def test_gap_kill_test_rejects_breach() -> None:
    # A 50-tick worst adverse gap against a 40-tick drawdown floor -> a single gap blows
    # the account. K=1 (default): 1 * 50 >= 40 -> rejected.
    result = evaluate_gap_kill_test(50.0, 40.0)
    assert result.allowed is False
    assert result.reason == "gap_breaches_floor"


def test_gap_kill_test_allows_adequate_headroom() -> None:
    # A 10-tick worst adverse gap against a 100-tick floor -> ample headroom -> passes.
    result = evaluate_gap_kill_test(10.0, 100.0)
    assert result.allowed is True
    assert result.reason == "gap_within_floor"


def test_gap_kill_test_boundary_is_inclusive_reject() -> None:
    # gap exactly equal to the floor is rejected (reject when K*gap >= floor).
    result = evaluate_gap_kill_test(40.0, 40.0)
    assert result.allowed is False
    assert result.reason == "gap_breaches_floor"
    # The adjacent pass side of '>=': a hair under the floor passes (pins '>=' not '>').
    passes = evaluate_gap_kill_test(39.99, 40.0)
    assert passes.allowed is True
    assert passes.reason == "gap_within_floor"


def test_gap_kill_test_zero_gap_with_history_passes() -> None:
    # A measured gap of exactly 0 (history exists, reopened flat) against any positive
    # floor is legitimately safe. (No-history is None, not 0 — see fail-closed test.)
    result = evaluate_gap_kill_test(0.0, 1.0)
    assert result.allowed is True
    assert result.reason == "gap_within_floor"


def test_gap_kill_test_failcloses_on_missing_inputs() -> None:
    # No gap history (None) or uncomputable floor (None) -> fail-closed.
    assert evaluate_gap_kill_test(None, 40.0).reason == "no_gap_history"
    assert evaluate_gap_kill_test(50.0, None).reason == "no_gap_history"
    assert evaluate_gap_kill_test(None, None).reason == "no_gap_history"
    for bad in (evaluate_gap_kill_test(None, 40.0), evaluate_gap_kill_test(50.0, None)):
        assert bad.allowed is False


def test_gap_kill_test_failcloses_on_nonfinite_inputs() -> None:
    # NaN/inf must fail-closed, never slip past the `>=` comparison (nan >= x is False,
    # which would silently ALLOW a malformed gap).
    nan = float("nan")
    inf = float("inf")
    assert evaluate_gap_kill_test(nan, 40.0).reason == "no_gap_history"
    assert evaluate_gap_kill_test(50.0, nan).reason == "no_gap_history"
    assert evaluate_gap_kill_test(inf, 40.0).reason == "no_gap_history"
    assert evaluate_gap_kill_test(50.0, inf).reason == "no_gap_history"


def test_gap_kill_test_failcloses_on_negative_gap_or_nonpositive_floor() -> None:
    # A negative adverse-gap magnitude is malformed -> fail-closed (NOT a free pass).
    neg_gap = evaluate_gap_kill_test(-100.0, 40.0)
    assert neg_gap.allowed is False
    assert neg_gap.reason == "no_gap_history"
    # A zero/negative drawdown floor means no measured room (or malformed) -> fail-closed,
    # never let a gap "pass" against a 0/negative floor.
    zero_floor = evaluate_gap_kill_test(1.0, 0.0)
    assert zero_floor.allowed is False
    assert zero_floor.reason == "no_gap_history"
    neg_floor = evaluate_gap_kill_test(1.0, -40.0)
    assert neg_floor.allowed is False
    assert neg_floor.reason == "no_gap_history"


def test_gap_kill_test_clamps_k_to_at_least_one() -> None:
    # A misconfigured K<1 (or NaN) cannot weaken the kill-test below break-even. gap=40,
    # floor=40: at the honest K=1 this is a breach; a caller passing K=0.5 (which would give
    # 20 < 40, a false pass) is clamped UP to 1 -> still rejected.
    result = evaluate_gap_kill_test(40.0, 40.0, gap_safety_k=0.5)
    assert result.allowed is False
    assert result.reason == "gap_breaches_floor"
    nan_k = evaluate_gap_kill_test(40.0, 40.0, gap_safety_k=float("nan"))
    assert nan_k.allowed is False
    assert nan_k.reason == "gap_breaches_floor"


def test_gap_kill_test_honors_legitimate_k_above_one() -> None:
    # A legitimate K>1 demands explicit overnight headroom (clamp is UP-only). gap=30,
    # floor=40: passes at K=1 (30<40) but rejected at K=1.5 (45>=40).
    assert evaluate_gap_kill_test(30.0, 40.0).allowed is True
    strict = evaluate_gap_kill_test(30.0, 40.0, gap_safety_k=1.5)
    assert strict.allowed is False
    assert strict.reason == "gap_breaches_floor"


def test_deploy_gate_skips_gap_test_for_nonovernight_window() -> None:
    # OVERLAP is bounded same-day -> NOT overnight -> the gap test does NOT fire, so a deploy
    # passes on Gates A/C/D alone even with NO gap inputs supplied (regression guard: the gap
    # gate must not block non-held windows).
    result = evaluate_nonrth_deploy_gate(
        "OVERLAP",
        "firm",
        session_edge_validated=True,
        slippage_record=SimpleNamespace(passing=True, p95_ticks=2.0),
        sl_ticks=20.0,
        # no max_adverse_gap_ticks / drawdown_floor_ticks
        firm_config_lookup=_lookup(_cfg(mandatory_flat_time="16:00")),
    )
    assert result.allowed is True
    assert result.reason == "all_gates_pass"


def _stub_legality_ok():
    """Force evaluate_legality to PASS so the integration test can reach Gate E.

    Today EVERY overnight window (GLOBEX/ASIA) fail-closes at Gate A under the 2-field firm
    model, so the gap gate is unreachable via real legality. This stub proves the gap gate is
    WIRED and REACHED in its target case (a held/overnight window that has passed legality) —
    the state the P3 cutover (#600) creates. Returns a context-manager-free swap/restore.
    """
    return GATE.LegalityResult(True, "legal")


def test_deploy_gate_reaches_gap_test_for_overnight_window_breach() -> None:
    # Integration / reachability proof: with legality stubbed to PASS, an OVERNIGHT (ASIA)
    # window whose worst adverse gap (50t) breaches the drawdown floor (40t) is REJECTED at
    # Gate E -> proves the gap test is wired AND reached (not dead code behind legality).
    original = GATE.evaluate_legality
    GATE.evaluate_legality = lambda *a, **k: _stub_legality_ok()
    try:
        result = evaluate_nonrth_deploy_gate(
            "ASIA",
            "firm",
            session_edge_validated=True,
            slippage_record=SimpleNamespace(passing=True, p95_ticks=2.0),
            sl_ticks=20.0,
            max_adverse_gap_ticks=50.0,
            drawdown_floor_ticks=40.0,
            firm_config_lookup=_lookup(_cfg(overnight_holds_allowed=True, mandatory_flat_time="16:00")),
        )
    finally:
        GATE.evaluate_legality = original
    assert result.allowed is False
    assert result.reason == "gap_breaches_floor"


def test_deploy_gate_overnight_window_passes_with_gap_headroom() -> None:
    # Same stubbed-legality ASIA window but adequate gap headroom (10t vs 100t floor) and a
    # stop clearing the tight-stop floor -> all_gates_pass (every gate including E satisfied).
    original = GATE.evaluate_legality
    GATE.evaluate_legality = lambda *a, **k: _stub_legality_ok()
    try:
        result = evaluate_nonrth_deploy_gate(
            "ASIA",
            "firm",
            session_edge_validated=True,
            slippage_record=SimpleNamespace(passing=True, p95_ticks=2.0),
            sl_ticks=20.0,
            max_adverse_gap_ticks=10.0,
            drawdown_floor_ticks=100.0,
            firm_config_lookup=_lookup(_cfg(overnight_holds_allowed=True, mandatory_flat_time="16:00")),
        )
    finally:
        GATE.evaluate_legality = original
    assert result.allowed is True
    assert result.reason == "all_gates_pass"


def test_deploy_gate_overnight_window_failcloses_without_gap_inputs() -> None:
    # The fail-closed posture: an OVERNIGHT window that passed legality but supplies NO gap
    # inputs is blocked at Gate E (no_gap_history) — missing data = blocked, never assumed safe.
    original = GATE.evaluate_legality
    GATE.evaluate_legality = lambda *a, **k: _stub_legality_ok()
    try:
        result = evaluate_nonrth_deploy_gate(
            "GLOBEX",
            "firm",
            session_edge_validated=True,
            slippage_record=SimpleNamespace(passing=True, p95_ticks=2.0),
            sl_ticks=20.0,
            # no max_adverse_gap_ticks / drawdown_floor_ticks
            firm_config_lookup=_lookup(_cfg(overnight_holds_allowed=True, mandatory_flat_time="16:00")),
        )
    finally:
        GATE.evaluate_legality = original
    assert result.allowed is False
    assert result.reason == "no_gap_history"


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
