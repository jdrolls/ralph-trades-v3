"""#1160/#1410 — the L3 unmonitorable-fleet message must (a) NOT fire a SYSTEMIC alarm on benign
evidence-starvation when the scored fleet still meets the SLA (the 2026-07-20 false alarm), and
(b) STILL fire on a genuine fleet breach. An absent fleet rate splits on deferred signal: real
signal with no verdict is an alarm; zero opportunity is a benign note. The wrapper greps
'ALARM: l3_monitor' to telegram, so a suppressed case must emit no such token.

Run under the engine venv (execution_verify imports src.*):
    engine/.venv/bin/python -m pytest scripts/__tests__/test_l3_unmonitorable_alarm.py -q
"""
import importlib.util
import os
import sys

import pytest

# Sibling contract tests live in engine/tests/test_l3_monitor_logic.py — update both together.
_HERE = os.path.dirname(__file__)
_SCRIPTS = os.path.abspath(os.path.join(_HERE, ".."))
sys.path.insert(0, _SCRIPTS)
sys.path.insert(0, os.path.abspath(os.path.join(_SCRIPTS, "..", "engine")))

_spec = importlib.util.spec_from_file_location(
    "ev", os.path.join(_SCRIPTS, "execution_verify.py")
)
ev = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ev)

ALARM_TOKEN = "ALARM: l3_monitor"  # what l3-monitor-wrapper.sh greps to fire the SYSTEMIC telegram


def test_0720_false_alarm_is_suppressed():
    # The exact incident: 3/5 unmonitorable (>50%), fleet 0.721 >= 0.50 SLA -> NOTE, no alarm.
    line = ev.l3_unmonitorable_alarm_line(3, 5, 0.721, 0.50, 0)
    assert line is not None
    assert ALARM_TOKEN not in line
    assert line.startswith("NOTE: l3_monitor")


def test_real_fleet_breach_still_alarms():
    # >50% unmonitorable AND fleet below SLA -> genuine systemic alarm.
    line = ev.l3_unmonitorable_alarm_line(2, 3, 0.40, 0.50, 0)
    assert line is not None and line.startswith(ALARM_TOKEN)


def test_no_coverage_with_deferred_signal_escalates_to_alarm():
    # Seats signalled, nothing was verifiable -> real blackout, matching the sla_breach audit row
    # the callsite writes (#1376/#1410).
    line = ev.l3_unmonitorable_alarm_line(4, 5, None, 0.50, 4)
    assert line is not None and line.startswith(ALARM_TOKEN)
    assert "UNMEASURABLE" in line


def test_no_coverage_without_any_signal_is_benign_note():
    # Zero-opportunity night: the callsite audits no breach, so the page must stay silent too (#1410).
    line = ev.l3_unmonitorable_alarm_line(4, 5, None, 0.50, 0)
    assert line is not None
    assert ALARM_TOKEN not in line
    assert line.startswith("NOTE: l3_monitor")
    assert "n/a" in line


def test_deferred_signal_arg_is_required():
    # #1410 guard: required-without-default makes an un-updated consumer fail loud.
    with pytest.raises(TypeError):
        ev.l3_unmonitorable_alarm_line(4, 5, None, 0.50)


def test_below_threshold_returns_none():
    # <=50% unmonitorable -> no line at all (regardless of fleet rate).
    assert ev.l3_unmonitorable_alarm_line(1, 5, 0.10, 0.50, 0) is None  # low rate, but <=50% unmon
    assert ev.l3_unmonitorable_alarm_line(2, 4, 0.10, 0.50, 0) is None  # exactly 50%, not > 50%


def test_zero_total_returns_none():
    assert ev.l3_unmonitorable_alarm_line(0, 0, None, 0.50, 0) is None


def test_at_sla_boundary_is_note_not_alarm():
    # fleet_match_rate == SLA is NOT a breach (breach is strictly below) -> NOTE.
    line = ev.l3_unmonitorable_alarm_line(3, 5, 0.50, 0.50, 0)
    assert ALARM_TOKEN not in line and line.startswith("NOTE: l3_monitor")
