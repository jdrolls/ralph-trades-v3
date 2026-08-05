"""Shared pytest fixtures for the scripts test suite.

Exists for one reason: keep the Buzz alert sink inert during tests.

`notify()` invokes `scripts/buzz_alert.sh` as a real subprocess. On any machine
that has the production config installed (`~/.config/ralph/buzz-alerts.env` —
which the Mac has, because it fires the deploy-parity alerts), a test that calls
`notify()` without stubbing the sink publishes a real message to the live
`#ralph-alerts` channel. That buries genuine alerts under test noise.

Pointing the sink's config at /dev/null makes it exit 0 without touching the
relay: /dev/null is a character device, so the sink's `[ -f "$ENV_FILE" ]` guard
fails and it returns before reading stdin. The shell harnesses in this directory
export the same variable for the same reason.
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _keep_buzz_alert_sink_inert(monkeypatch):
    monkeypatch.setenv("RALPH_BUZZ_ALERT_ENV", "/dev/null")
