"""Static-content tests for engine/ralph-live.service (V4.1.35 / issue #203).

systemd unit content is a configuration file — the runtime-behaviour test
in test_watchdog_exit_code.py verifies the executor exits non-zero on
watchdog kill, but the systemd side (Restart= directive, StartLimit, etc.)
is configuration that must match the runtime contract. These tests assert
the unit file carries the directives V4.1.35 added/relies on.

These match the canonical-anti-pattern advice in the FixIssue skill:
when an issue specifies a value to be present in a config file, grep for
it directly. No tests is no proof.
"""
from __future__ import annotations

import re
from pathlib import Path

UNIT_FILE = (
    Path(__file__).resolve().parent.parent / "ralph-live.service"
)


def _read_unit() -> str:
    assert UNIT_FILE.exists(), f"unit file missing: {UNIT_FILE}"
    return UNIT_FILE.read_text()


def test_restart_on_failure_present() -> None:
    """ISC-2: Restart=on-failure required for watchdog non-zero exit to fire."""
    text = _read_unit()
    assert re.search(r"^\s*Restart\s*=\s*on-failure\s*$", text, re.MULTILINE), (
        "Restart=on-failure missing — watchdog non-zero exit will not auto-restart"
    )


def test_restart_sec_present() -> None:
    """ISC-1: RestartSec is documented and reasonable (>=10s, <=60s)."""
    text = _read_unit()
    m = re.search(r"^\s*RestartSec\s*=\s*(\d+)\s*$", text, re.MULTILINE)
    assert m is not None, "RestartSec= directive missing"
    sec = int(m.group(1))
    assert 10 <= sec <= 60, (
        f"RestartSec={sec}s outside sane range — too fast risks rapid-fire "
        "trading on transient errors; too slow extends zombie window."
    )


def test_start_limit_interval_present() -> None:
    """ISC-1 / V4.1.35: StartLimitIntervalSec sized to allow recovery from a burst.

    Pre-V4.1.35 the unit had no explicit StartLimit*; default
    DefaultStartLimitIntervalSec=10s + DefaultStartLimitBurst=5 means
    5 restarts in 10s tripped the burst counter and systemd refused to
    restart further. Combined with the watchdog-clean-exit bug, this
    compounded the zombie window. Set explicit larger window.
    """
    text = _read_unit()
    m = re.search(
        r"^\s*StartLimitIntervalSec\s*=\s*(\d+)\s*$", text, re.MULTILINE
    )
    assert m is not None, "StartLimitIntervalSec= missing — uses unsafe default"
    interval = int(m.group(1))
    assert interval >= 300, (
        f"StartLimitIntervalSec={interval}s too short for a burst-and-recover pattern"
    )


def test_start_limit_burst_present() -> None:
    """ISC-1 / V4.1.35: StartLimitBurst large enough for repeated stalls within a window."""
    text = _read_unit()
    m = re.search(r"^\s*StartLimitBurst\s*=\s*(\d+)\s*$", text, re.MULTILINE)
    assert m is not None, "StartLimitBurst= missing — uses unsafe default"
    burst = int(m.group(1))
    assert burst >= 5, (
        f"StartLimitBurst={burst} too small — pre-V4.1.35 default of 5 contributed "
        "to compounding the 10h zombie window"
    )


def test_kill_mode_documented() -> None:
    """ISC-1: KillMode is documented (relates to graceful-shutdown contract)."""
    text = _read_unit()
    assert re.search(r"^\s*KillMode\s*=", text, re.MULTILINE), (
        "KillMode= missing"
    )


def test_timeout_stop_sec_documented() -> None:
    """ISC-1: TimeoutStopSec is documented (the SIGKILL fallback boundary)."""
    text = _read_unit()
    assert re.search(r"^\s*TimeoutStopSec\s*=", text, re.MULTILINE), (
        "TimeoutStopSec= missing"
    )


def test_issue_203_traceability_comment() -> None:
    """The unit file must reference issue #203 so future operators see WHY.

    This is a doctrine guard from the SKILL.md gotchas: when the issue is
    'eliminate anti-pattern X', leave a breadcrumb so the next person doesn't
    'simplify' the directive set back into the bug.
    """
    text = _read_unit()
    assert "issue #203" in text or "#203" in text, (
        "ralph-live.service must reference issue #203 in a comment so the "
        "non-zero-exit contract isn't accidentally reverted by a future "
        "'simplification' pass"
    )
